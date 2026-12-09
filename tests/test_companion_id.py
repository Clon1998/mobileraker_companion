import asyncio
import unittest
import uuid
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock

from mobileraker.client.mobileraker_fcm_client import MobilerakerFcmClient
from mobileraker.client.moonraker_client import MoonrakerClient
from mobileraker.client.webcam_snapshot_client import WebcamSnapshotClient
from mobileraker.data.dtos.mobileraker.companion_meta_dto import CompanionMetaDataDto
from mobileraker.data.dtos.mobileraker.companion_request_dto import DeviceRequestDto, FcmRequestDto, NotificationContentDto
from mobileraker.mobileraker_companion import MobilerakerCompanion
from mobileraker.service.data_sync_service import DataSyncService
from mobileraker.util.configs import CompanionLocalConfig

STORED_ID = "0b6f1c9e-4c1e-4a43-9a1f-2f7f6f0f7a52"


class FakeClientEntry:
    """Moonraker DB holding only mobileraker/fcm.client; `value` None means the key does not exist."""

    def __init__(self, value: Any = None, unreachable: bool = False):
        self.value = value
        self.unreachable = unreachable
        self.writes = []

    async def send_and_receive_method(self, method: str, params: Optional[dict] = None, timeout: float = 10.0):
        if self.unreachable:
            raise ConnectionError("moonraker down")
        assert params["key"] == "fcm.client", params
        if method == "server.database.get_item":
            if self.value is None:
                return None, "Key 'fcm.client' in namespace 'mobileraker' not found"
            return {"result": {"value": self.value}}, None
        if method == "server.database.post_item":
            self.writes.append(params["value"])
            self.value = params["value"]
            return {"result": {"value": params["value"]}}, None
        raise AssertionError(f"unexpected call {method} {params}")


class TestCompanionId(unittest.IsolatedAsyncioTestCase):

    def _companion(self, db: FakeClientEntry) -> MobilerakerCompanion:
        jrpc = AsyncMock(spec=MoonrakerClient)
        jrpc.send_and_receive_method.side_effect = db.send_and_receive_method
        return MobilerakerCompanion(
            jrpc=jrpc, data_sync_service=AsyncMock(spec=DataSyncService), fcm_client=MagicMock(spec=MobilerakerFcmClient),
            webcam_snapshot_client=MagicMock(spec=WebcamSnapshotClient), printer_name="test_printer",
            loop=asyncio.get_running_loop(), companion_config=MagicMock(spec=CompanionLocalConfig), exclude_sensors=[])

    async def test_generates_and_stores_an_id_on_first_start(self):
        db = FakeClientEntry()
        companion = self._companion(db)

        await companion._update_meta_data()

        stored = db.writes[-1]["companionId"]
        self.assertEqual(str(uuid.UUID(stored)), stored)
        self.assertEqual(companion._companion_id, stored)

    async def test_keeps_the_stored_id(self):
        db = FakeClientEntry({"lastSeen": "2026-01-01T00:00:00", "version": "v0.5.0", "companionId": STORED_ID})
        companion = self._companion(db)

        await companion._update_meta_data()

        self.assertEqual(companion._companion_id, STORED_ID)
        self.assertEqual(db.writes[-1]["companionId"], STORED_ID)

    async def test_meta_written_by_an_older_companion_gets_an_id(self):
        db = FakeClientEntry({"lastSeen": "2026-01-01T00:00:00", "version": "v0.4.0"})
        companion = self._companion(db)

        await companion._update_meta_data()

        self.assertIsNotNone(companion._companion_id)
        self.assertEqual(db.writes[-1]["companionId"], companion._companion_id)

    async def test_replaces_an_invalid_stored_id(self):
        db = FakeClientEntry({"companionId": "not-a-uuid"})
        companion = self._companion(db)

        await companion._update_meta_data()

        self.assertNotEqual(companion._companion_id, "not-a-uuid")
        self.assertEqual(db.writes[-1]["companionId"], companion._companion_id)

    async def test_reuses_the_id_on_reconnect_even_if_the_entry_was_removed(self):
        db = FakeClientEntry({"companionId": STORED_ID})
        companion = self._companion(db)
        await companion._update_meta_data()

        db.value = None  # e.g. the DB entry was removed while the companion kept running
        await companion._update_meta_data()

        self.assertEqual(db.writes[-1]["companionId"], STORED_ID)

    async def test_writes_nothing_while_moonraker_is_unreachable(self):
        db = FakeClientEntry({"companionId": STORED_ID}, unreachable=True)
        companion = self._companion(db)

        await companion._update_meta_data()

        self.assertIsNone(companion._companion_id)
        self.assertEqual(db.writes, [])

    async def test_push_request_carries_the_companion_id(self):
        companion = self._companion(FakeClientEntry({"companionId": STORED_ID}))
        await companion._update_meta_data()
        device = DeviceRequestDto(2, "11111111-1111-1111-1111-111111111111", "token",
                                  [NotificationContentDto(1, "c", "t", "b")])

        await companion._push_and_clear_faulty([device])

        request: FcmRequestDto = companion._fcm_client.push.call_args.args[0]
        self.assertEqual(request.toJSON()["companionId"], STORED_ID)


class TestDtos(unittest.TestCase):

    def test_request_without_id_omits_the_field(self):
        self.assertNotIn("companionId", FcmRequestDto([]).toJSON())

    def test_request_with_id(self):
        self.assertEqual(FcmRequestDto([], companion_id=STORED_ID).toJSON()["companionId"], STORED_ID)

    def test_meta_round_trip(self):
        meta = CompanionMetaDataDto(version="v1", companion_id=STORED_ID)
        self.assertEqual(CompanionMetaDataDto.fromJSON(meta.toJSON()).companion_id, STORED_ID)
        self.assertNotIn("companionId", CompanionMetaDataDto(version="v1").toJSON())


if __name__ == "__main__":
    unittest.main()
