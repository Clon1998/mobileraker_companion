import asyncio
from datetime import datetime, timedelta, timezone
import unittest
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, MagicMock

import requests

from mobileraker.client.mobileraker_fcm_client import MobilerakerFcmClient
from mobileraker.client.moonraker_client import MoonrakerClient
from mobileraker.client.webcam_snapshot_client import WebcamSnapshotClient
from mobileraker.data.dtos.mobileraker.companion_request_dto import DeviceRequestDto, NotificationContentDto
from mobileraker.data.dtos.mobileraker.companion_response_dto import CompanionResponseDto
from mobileraker.mobileraker_companion import UNREGISTERED_MARKER_FIELD as MARKER, MobilerakerCompanion
from mobileraker.service.data_sync_service import DataSyncService
from mobileraker.util.configs import CompanionLocalConfig

ALIVE_ID = "11111111-1111-1111-1111-111111111111"
DEAD_ID = "22222222-2222-2222-2222-222222222222"
DEAD_TWIN_ID = "33333333-3333-3333-3333-333333333333"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


class FakeMoonrakerDb:
    """Minimal stand-in for the moonraker DB calls the companion makes on the mobileraker namespace."""

    def __init__(self, entries: Dict[str, Dict[str, Any]]):
        self.entries = entries
        self.posted = []
        self.deleted = []
        self.on_read = None  # optional hook, runs after a field read (simulates the app syncing concurrently)

    async def send_and_receive_method(self, method: str, params: Optional[dict] = None, timeout: float = 10.0):
        key = params["key"]
        if method == "server.database.get_item" and key == "fcm":
            return {"result": {"value": self.entries}}, None
        parts = key.split(".")
        machine_id = parts[1]
        if len(parts) == 2:
            if method != "server.database.delete_item" or machine_id not in self.entries:
                raise AssertionError(f"unexpected call {method} {params}")
            self.deleted.append(machine_id)
            return {"result": {"value": self.entries.pop(machine_id)}}, None
        field = parts[2]
        if method == "server.database.delete_item":
            if field not in self.entries.get(machine_id, {}):
                return None, "Key not found"
            self.deleted.append(f"{machine_id}.{field}")
            return {"result": {"value": self.entries[machine_id].pop(field)}}, None
        if method == "server.database.get_item":
            if machine_id not in self.entries or field not in self.entries[machine_id]:
                return None, "Key not found"
            value = self.entries[machine_id][field]
            if self.on_read:
                self.on_read()
            return {"result": {"value": value}}, None
        if method == "server.database.post_item":
            self.posted.append((machine_id, field, params["value"]))
            self.entries.setdefault(machine_id, {})[field] = params["value"]
            return {"result": {"value": params["value"]}}, None
        raise AssertionError(f"unexpected call {method} {params}")


def backend_response(body: Any) -> MagicMock:
    response = MagicMock(spec=requests.Response)
    if isinstance(body, Exception):
        response.json.side_effect = body
    else:
        response.json.return_value = body
    return response


def device(machine_id: str, token: str) -> DeviceRequestDto:
    return DeviceRequestDto(2, machine_id, token, [NotificationContentDto(1, f"{machine_id}-statusUpdates", "t", "b")])


def entry(token: str) -> Dict[str, Any]:
    """A complete device entry as the app writes it, parseable by DeviceNotificationEntry.fromJSON."""
    return {
        "created": "2026-01-01T00:00:00", "lastModified": "2026-01-01T00:00:00",
        "fcmToken": token, "machineName": "Voron", "language": "en",
        "settings": {"created": "2026-01-01T00:00:00", "lastModified": "2026-01-01T00:00:00",
                     "progress": 0.25, "states": ["printing", "complete"]},
    }


class TestUnregisteredDeviceCleanup(unittest.IsolatedAsyncioTestCase):

    def _companion(self, db: FakeMoonrakerDb, response: Optional[MagicMock] = None) -> MobilerakerCompanion:
        jrpc = AsyncMock(spec=MoonrakerClient)
        jrpc.send_and_receive_method.side_effect = db.send_and_receive_method
        fcm_client = MagicMock(spec=MobilerakerFcmClient)
        fcm_client.push.return_value = response
        return MobilerakerCompanion(
            jrpc=jrpc,
            data_sync_service=AsyncMock(spec=DataSyncService),
            fcm_client=fcm_client,
            webcam_snapshot_client=MagicMock(spec=WebcamSnapshotClient),
            printer_name="test_printer",
            loop=asyncio.get_running_loop(),
            companion_config=MagicMock(spec=CompanionLocalConfig),
            exclude_sensors=[],
        )

    async def test_marks_unregistered_entries_and_empties_their_token(self):
        db = FakeMoonrakerDb({ALIVE_ID: entry("alive"), DEAD_ID: entry("dead"), DEAD_TWIN_ID: entry("dead")})
        companion = self._companion(db, backend_response({"successCount": 1, "failureCount": 2, "unregisteredTokens": ["dead"]}))

        before = datetime.now(timezone.utc)
        await companion._push_and_clear_faulty([device(ALIVE_ID, "alive"), device(DEAD_ID, "dead"), device(DEAD_TWIN_ID, "dead")])

        for machine_id in (DEAD_ID, DEAD_TWIN_ID):
            fields = [(f, v) for m, f, v in db.posted if m == machine_id]
            self.assertEqual([f for f, _ in fields], [MARKER, "fcmToken"])  # marker first
            self.assertEqual(db.entries[machine_id]["fcmToken"], "")
            self.assertGreaterEqual(datetime.fromisoformat(db.entries[machine_id][MARKER]), before)
        self.assertEqual(db.entries[DEAD_ID]["settings"]["progress"], 0.25)  # settings and the rest stay untouched
        self.assertEqual(db.entries[ALIVE_ID], entry("alive"))

    async def test_keeps_token_the_app_synced_in_the_meantime(self):
        db = FakeMoonrakerDb({DEAD_ID: entry("fresh")})
        companion = self._companion(db, backend_response({"unregisteredTokens": ["dead"]}))

        await companion._push_and_clear_faulty([device(DEAD_ID, "dead")])

        self.assertEqual(db.posted, [])
        self.assertEqual(db.entries[DEAD_ID]["fcmToken"], "fresh")

    async def test_old_backend_without_field_clears_nothing(self):
        db = FakeMoonrakerDb({DEAD_ID: entry("dead")})
        companion = self._companion(db, backend_response({"successCount": 0, "failureCount": 1, "responses": []}))

        await companion._push_and_clear_faulty([device(DEAD_ID, "dead")])

        self.assertEqual(db.posted, [])

    async def test_unparsable_response_clears_nothing(self):
        db = FakeMoonrakerDb({DEAD_ID: entry("dead")})
        companion = self._companion(db, backend_response(ValueError("not json")))

        await companion._push_and_clear_faulty([device(DEAD_ID, "dead")])

        self.assertEqual(db.posted, [])

    async def test_failed_push_clears_nothing(self):
        db = FakeMoonrakerDb({DEAD_ID: entry("dead")})
        companion = self._companion(db, backend_response({"unregisteredTokens": ["dead"]}))
        companion._fcm_client.push.side_effect = requests.exceptions.ConnectionError("down")

        await companion._push_and_clear_faulty([device(DEAD_ID, "dead")])

        self.assertEqual(db.posted, [])

    async def test_entry_removed_meanwhile_is_not_recreated(self):
        db = FakeMoonrakerDb({})  # e.g. the printer was deleted in the app
        companion = self._companion(db, backend_response({"unregisteredTokens": ["dead"]}))

        await companion._push_and_clear_faulty([device(DEAD_ID, "dead")])

        self.assertEqual(db.posted, [])
        self.assertNotIn(DEAD_ID, db.entries)

    async def test_fetch_skips_incomplete_entry_but_keeps_the_others(self):
        db = FakeMoonrakerDb({ALIVE_ID: entry("alive"), DEAD_ID: {"fcmToken": "only-token-synced"}})
        companion = self._companion(db)

        cfgs = await companion._fetch_app_cfgs()

        self.assertEqual([c.machine_id for c in cfgs], [ALIVE_ID])

    async def test_cleared_device_is_skipped_until_the_app_syncs_a_new_token(self):
        db = FakeMoonrakerDb({DEAD_ID: entry("")})
        companion = self._companion(db)
        companion._fulfills_evaluation_threshold = MagicMock(return_value=True)
        companion._update_app_snapshot = AsyncMock()
        companion._clean_up_apns = AsyncMock()
        companion._notification_evaluator = MagicMock()
        companion._notification_evaluator.evaluate_all_notifications_for_device.return_value = MagicMock(
            notifications=[], has_live_activity=False)

        await companion._evaluate(MagicMock())
        companion._notification_evaluator.evaluate_all_notifications_for_device.assert_not_called()

        db.entries[DEAD_ID]["fcmToken"] = "fresh"  # the app synced a new token
        await companion._evaluate(MagicMock())
        companion._notification_evaluator.evaluate_all_notifications_for_device.assert_called_once()


def marked(token: str, days_ago: float) -> Dict[str, Any]:
    data = entry(token)
    data[MARKER] = (NOW - timedelta(days=days_ago)).isoformat()
    return data


class TestDailyCleanup(unittest.IsolatedAsyncioTestCase):

    async def _run(self, db: FakeMoonrakerDb) -> None:
        jrpc = AsyncMock(spec=MoonrakerClient)
        jrpc.send_and_receive_method.side_effect = db.send_and_receive_method
        companion = MobilerakerCompanion(
            jrpc=jrpc, data_sync_service=AsyncMock(spec=DataSyncService), fcm_client=MagicMock(spec=MobilerakerFcmClient),
            webcam_snapshot_client=MagicMock(spec=WebcamSnapshotClient), printer_name="test_printer",
            loop=asyncio.get_running_loop(), companion_config=MagicMock(spec=CompanionLocalConfig), exclude_sensors=[])
        await companion._cleanup_unregistered_devices(now=NOW)

    async def test_deletes_entry_unregistered_for_longer_than_30_days(self):
        db = FakeMoonrakerDb({DEAD_ID: marked("", days_ago=31), ALIVE_ID: entry("alive")})
        await self._run(db)
        self.assertEqual(db.deleted, [DEAD_ID])
        self.assertIn(ALIVE_ID, db.entries)

    async def test_keeps_recently_marked_entry(self):
        db = FakeMoonrakerDb({DEAD_ID: marked("", days_ago=29)})
        await self._run(db)
        self.assertEqual(db.deleted, [])

    async def test_removes_only_the_marker_once_the_app_synced_a_new_token(self):
        db = FakeMoonrakerDb({DEAD_ID: marked("fresh", days_ago=45)})
        await self._run(db)
        self.assertEqual(db.deleted, [f"{DEAD_ID}.{MARKER}"])
        self.assertEqual(db.entries[DEAD_ID], entry("fresh"))

    async def test_resets_unparsable_marker_so_the_entry_still_expires(self):
        broken = entry("")
        broken[MARKER] = "yesterday-ish"
        db = FakeMoonrakerDb({DEAD_ID: broken})
        await self._run(db)
        self.assertEqual(db.deleted, [])
        self.assertEqual(db.entries[DEAD_ID][MARKER], NOW.isoformat())

    async def test_leaves_unmarked_entries_alone_even_without_token(self):
        db = FakeMoonrakerDb({DEAD_ID: entry("")})
        await self._run(db)
        self.assertEqual((db.deleted, db.posted), ([], []))


class TestCleanupScheduling(unittest.IsolatedAsyncioTestCase):

    async def test_starts_one_cleanup_task_on_first_connection(self):
        jrpc = AsyncMock(spec=MoonrakerClient)
        jrpc.send_and_receive_method.return_value = ({"result": {"value": {}}}, None)
        companion = MobilerakerCompanion(
            jrpc=jrpc, data_sync_service=AsyncMock(spec=DataSyncService), fcm_client=MagicMock(spec=MobilerakerFcmClient),
            webcam_snapshot_client=MagicMock(spec=WebcamSnapshotClient), printer_name="test_printer",
            loop=asyncio.get_running_loop(), companion_config=MagicMock(spec=CompanionLocalConfig), exclude_sensors=[])
        companion._cleanup_unregistered_devices = AsyncMock()

        companion._on_connection_changed(False)
        self.assertIsNone(companion._unregistered_cleanup_task)
        companion._on_connection_changed(True)
        task = companion._unregistered_cleanup_task
        companion._on_connection_changed(True)  # reconnect
        self.assertIs(companion._unregistered_cleanup_task, task)

        await asyncio.sleep(0)  # let the task run its first clean-up
        companion._cleanup_unregistered_devices.assert_awaited_once()
        task.cancel()


class TestCompanionResponseDto(unittest.TestCase):

    def test_parses_fields(self):
        dto = CompanionResponseDto.fromJSON({"successCount": 3, "failureCount": 1, "unregisteredTokens": ["a", "b"]})
        self.assertEqual((dto.success_count, dto.failure_count, dto.unregistered_tokens), (3, 1, ["a", "b"]))

    def test_tolerates_missing_and_malformed_fields(self):
        self.assertEqual(CompanionResponseDto.fromJSON({}).unregistered_tokens, [])
        self.assertEqual(CompanionResponseDto.fromJSON({"unregisteredTokens": "a"}).unregistered_tokens, [])
        self.assertEqual(CompanionResponseDto.fromJSON({"unregisteredTokens": ["a", 5, "", None]}).unregistered_tokens, ["a"])
        self.assertEqual(CompanionResponseDto.fromJSON(None).unregistered_tokens, [])


if __name__ == "__main__":
    unittest.main()
