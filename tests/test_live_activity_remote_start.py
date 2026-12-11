import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import requests

from mobileraker import mobileraker_companion
from mobileraker.data.dtos.mobileraker.notification_config_dto import APNs, DeviceNotificationEntry, LiveActivityConfig, NotificationSnap
from tests import test_mobileraker_companion_integration as integration

ATTRIBUTES = {"machineName": "V2"}


def ago(**kwargs):
    return (datetime.now(timezone.utc) - timedelta(**kwargs)).isoformat()


class TestLiveActivityRemoteStart(unittest.TestCase):
    def setUp(self):
        integration.TestMobilerakerCompanionIntegration.setUp(self)
        self.cfg = integration.TestMobilerakerCompanionIntegration._create_test_device_config(self)
        self.cfg.version = "2.9.0-ios"
        self.cfg.apns = None
        self.cfg.snap = NotificationSnap(state="printing")
        self.cfg.live_activity = LiveActivityConfig("start-token", ATTRIBUTES)
        self.machine_id = self.cfg.machine_id
        self.state_key = f"fcm.{self.machine_id}.liveActivity.state"
        self.calls = []
        self.companion._fetch_app_cfgs = AsyncMock(return_value=[self.cfg])
        self.companion._take_webcam_image_for_device = AsyncMock(return_value=None)
        self.companion._update_app_snapshot = AsyncMock()
        self.companion._clean_up_apns = AsyncMock()
        self.companion._db_call = AsyncMock(side_effect=lambda *a: self.calls.append(a) or True)
        self.response = {}
        self.mock_fcm_client.push.side_effect = lambda _: MagicMock(json=lambda: self.response)
        for name, value in (('TOKEN_POLL_SECONDS', 0), ('TOKEN_POLL_ATTEMPTS', 0), ('END_RETRY_SECONDS', (0, 0))):
            self._patch(name, value)

    def tearDown(self):
        self.loop.close()

    def _patch(self, name, value):
        patcher = patch.object(mobileraker_companion, f'LIVE_ACTIVITY_{name}', value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _running(self, token="t", file="test_file.gcode", **age):
        self.cfg.live_activity.state = {"file": file, "token": token, "startedAt": ago(**age)}

    def _snapshot(self, state, progress):
        return integration.TestMobilerakerCompanionIntegration._create_test_snapshot(self, print_state=state, progress=progress)

    def _evaluate(self, state="printing", progress=50):
        self._evaluate_snapshot(self._snapshot(state, progress))

    def _evaluate_snapshot(self, snapshot):
        async def run():
            await self.companion._evaluate(snapshot)
            while tasks := [*self.companion._background_tasks]:
                await asyncio.gather(*tasks)
                await asyncio.sleep(0)

        self.loop.run_until_complete(asyncio.wait_for(run(), 10))

    def _live_activities(self):
        pushed = [c.args[0].toJSON() for c in self.mock_fcm_client.push.call_args_list]
        return [n for r in pushed for d in r["deviceRequests"] for n in d["notifications"] if "token" in n]

    def _types(self):
        return [n["type"] for n in self._live_activities()]

    # Start

    def test_starts_activity_of_new_print(self):
        self._evaluate()
        [start] = self._live_activities()
        self.assertEqual(("start", "start-token", ATTRIBUTES), (start["type"], start["token"], start["attributes"]))
        self.assertEqual(("server.database.post_item", self.state_key), self.calls[0][:2])

    def test_does_not_start_if_app_already_did(self):
        self.cfg.apns = APNs("app-token")
        self._evaluate()
        self.assertNotIn("start", self._types())

    def test_does_not_start_without_data_of_the_app(self):
        self.cfg.live_activity = LiveActivityConfig()
        self._evaluate()
        self.assertEqual([], self._types())

    def test_state_of_other_print_is_replaced(self):
        self._running(file="other.gcode")
        self._evaluate()
        self.assertEqual(["start"], self._types())

    def test_does_not_start_again_if_app_dropped_the_state(self):
        self._evaluate()
        self.cfg.live_activity = LiveActivityConfig("start-token", ATTRIBUTES)
        self._evaluate(progress=60)
        self.assertEqual(["start", "update"], self._types())

    def test_push_failure_allows_retry(self):
        self.mock_fcm_client.push.side_effect = requests.exceptions.ConnectionError()
        self._evaluate()
        self.assertEqual(("server.database.delete_item", self.state_key), self.calls[-1])
        self.assertEqual({}, self.companion._live_activity_states)

    def test_start_apple_did_not_get_allows_retry(self):
        self.response = {"failedLiveActivityStarts": [self.machine_id]}
        self._evaluate()
        self.assertEqual(("server.database.delete_item", self.state_key), self.calls[-1])
        self.response = {}
        self._evaluate(progress=60)
        self.assertEqual(["start", "start"], self._types())

    def test_failed_start_of_other_device_is_ignored(self):
        self.response = {"failedLiveActivityStarts": ["other"]}
        self._evaluate()
        self.assertIn(self.machine_id, self.companion._live_activity_states)

    def test_updates_once_the_eta_is_available(self):
        self.cfg.snap.progress_live_activity = 50
        self.cfg.snap.last_progress_live_activity = datetime.now()
        no_eta, eta = self._snapshot("printing", 50), self._snapshot("printing", 50)
        no_eta.print_stats.print_duration = no_eta.print_stats.filament_used = 0
        no_eta.current_file.estimated_time = None
        for snapshot in (no_eta, eta):
            self._evaluate_snapshot(snapshot)
        self.assertEqual(["start", "update"], self._types())

    # Token

    def test_updates_without_token_and_saves_the_returned_one(self):
        self._running(token="")
        self.response = {"liveActivityTokens": {self.machine_id: "new-token"}}
        self._evaluate()
        [update] = self._live_activities()
        self.assertEqual(("update", ""), (update["type"], update["token"]))
        self.assertEqual([("server.database.post_item", f"{self.state_key}.token", "new-token")], self.calls)

    def test_polls_until_the_token_arrived(self):
        self._patch('TOKEN_POLL_ATTEMPTS', 30)

        def push(_):
            # start, poll without token, poll with token
            arrived = len(self._types()) >= 3
            return MagicMock(json=lambda: {"liveActivityTokens": {self.machine_id: "new-token"}} if arrived else {})

        self.mock_fcm_client.push.side_effect = push
        self._evaluate()
        self.assertEqual(["start", "update", "update"], self._types())
        self.assertIn(("server.database.post_item", f"{self.state_key}.token", "new-token"), self.calls)

    def test_gives_up_polling(self):
        self._patch('TOKEN_POLL_ATTEMPTS', 4)
        self._evaluate()
        self.assertEqual(["start"] + ["update"] * 4, self._types())

    def test_stops_polling_when_the_print_ended(self):
        self._patch('TOKEN_POLL_ATTEMPTS', 30)

        original = self.companion._fetch_app_cfg
        fetches = []

        async def fetch(machine_id):
            fetches.append(machine_id)
            if len(fetches) == 1:
                await self.companion._write_live_activity_state(machine_id, None)
            return await original(machine_id)

        self.companion._fetch_app_cfg = fetch
        self._evaluate()
        # The poll in progress may still go out, but no further one
        self.assertLessEqual(self._types().count("update"), 1)

    # End

    def test_ends_activity_and_clears_state(self):
        self._running()
        self._evaluate("complete")
        [end] = self._live_activities()
        self.assertEqual(("end", "t"), (end["type"], end["token"]))
        self.assertNotIn("dismiss", end)
        self.assertIn(("server.database.delete_item", self.state_key), self.calls)

    def test_ends_activity_of_cancelled_print_without_progress(self):
        self._running()
        self.cfg.snap.progress_live_activity = 10
        self._evaluate("cancelled", progress=None)
        [end] = self._live_activities()
        self.assertEqual(("end", "t", 10, "cancelled"), (end["type"], end["token"], end["progress"], end["printState"]))

    def test_retries_to_end_the_activity(self):
        self._running()
        ok = MagicMock(json=lambda: {})
        self.mock_fcm_client.push.side_effect = [requests.exceptions.ConnectionError(), requests.exceptions.ConnectionError(), ok]
        self._evaluate("complete")
        self.assertEqual(["end"] * 3, self._types())

    def test_retry_does_not_repeat_other_notifications(self):
        self._running()
        self.mock_fcm_client.push.side_effect = [requests.exceptions.ConnectionError(), MagicMock(json=lambda: {})]
        self._evaluate("complete")
        retry = self.mock_fcm_client.push.call_args_list[1].args[0].toJSON()
        self.assertEqual(["end"], [n.get("type") for d in retry["deviceRequests"] for n in d["notifications"]])

    def test_retry_does_not_end_the_activity_of_a_new_print(self):
        self._running()

        def fail(_):
            self.companion._last_snapshot = self._snapshot("printing", 0)
            raise requests.exceptions.ConnectionError()

        self.mock_fcm_client.push.side_effect = fail
        self._evaluate("complete")
        self.assertEqual(["end"], self._types())

    # Replacement

    def test_replaces_old_activity(self):
        self._running(hours=7, minutes=31)
        self._evaluate()
        [end, start] = self._live_activities()[-2:]
        self.assertEqual(("end", "t", True), (end["type"], end["token"], end["dismiss"]))
        self.assertEqual(("start", "start-token"), (start["type"], start["token"]))
        _, key, state = self.calls[0]
        self.assertEqual((self.state_key, ""), (key, state["token"]))

    def test_replaces_old_activity_only_once(self):
        self._running(hours=7, minutes=31)
        self._evaluate()
        self.cfg.live_activity.state = dict(self.calls[0][2])
        self._evaluate(progress=60)
        self.assertEqual(1, self._types().count("start"))

    def test_replacing_drops_the_token_the_app_stored(self):
        self._running(token="", hours=8)
        self.cfg.apns = APNs("app-token")
        self._evaluate()
        self.assertEqual("app-token", self._live_activities()[-2]["token"])
        self.assertIn(("server.database.delete_item", f"fcm.{self.machine_id}.apns"), self.calls)

    def test_keeps_younger_activity(self):
        self._running(hours=7, minutes=29)
        self._evaluate()
        self.assertEqual(["update"], self._types())

    def test_keeps_activity_without_token(self):
        self._running(token="", hours=8)
        self._evaluate()
        self.assertEqual(["update"], self._types())

    def test_replacement_apple_did_not_get_keeps_the_old_state(self):
        self._running(hours=8)
        self.cfg.apns = APNs("app-token")
        old = self.cfg.live_activity.state
        self.response = {"failedLiveActivityStarts": [self.machine_id]}
        self._evaluate()
        self.assertEqual(("server.database.post_item", self.state_key, old), self.calls[-1])
        self.assertNotIn(("server.database.delete_item", f"fcm.{self.machine_id}.apns"), self.calls)

    def test_failed_replacement_keeps_the_old_state(self):
        self._running(hours=8)
        old = self.cfg.live_activity.state
        self.mock_fcm_client.push.side_effect = requests.exceptions.ConnectionError()
        self._evaluate()
        self.assertEqual(("server.database.post_item", self.state_key, old), self.calls[-1])


class TestLiveActivityConfig(unittest.TestCase):
    def test_malformed_data_is_ignored(self):
        for json in (None, "x", [], {}, {"device": "x", "state": 1}, {"device": {"pushToStart": 1, "attributes": []}}):
            with self.subTest(json=json):
                config = LiveActivityConfig.fromJSON(json)
                self.assertFalse(config.can_start)
                self.assertFalse(config.is_running)

    def test_invalid_start_date(self):
        for started_at in (None, 5, "yesterday"):
            with self.subTest(started_at=started_at):
                self.assertIsNone(LiveActivityConfig(state={"startedAt": started_at}).started_at)

    def test_is_read_from_the_device_entry(self):
        entry = DeviceNotificationEntry.fromJSON("id", {
            "created": "", "lastModified": "", "fcmToken": "f", "machineName": "V2", "language": "en",
            "settings": {"created": "", "lastModified": "", "progress": 0.25, "states": []},
            "liveActivity": {"device": {"pushToStart": "p", "attributes": ATTRIBUTES}, "state": {"file": "a.gcode", "token": "t"}},
        })
        self.assertTrue(entry.live_activity.can_start)
        self.assertEqual(("a.gcode", "t"), (entry.live_activity.file, entry.live_activity.token))
