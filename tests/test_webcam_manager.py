import unittest
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, MagicMock

from mobileraker.client.moonraker_client import MoonrakerClient
from mobileraker.data.dtos.moonraker.printer_objects import ServerInfo
from mobileraker.service.webcam_manager import WebcamManager
from mobileraker.util.functions import parse_moonraker_version

API_CALL = "server.webcams.get_item"
DB_CALL = "server.database.get_item"


def _cam(name: str) -> Dict[str, Any]:
    return {"name": name, "snapshot_url": f"/{name}/?action=snapshot", "rotation": 90}


class TestWebcamManager(unittest.IsolatedAsyncioTestCase):

    async def _get_client(self, version: Optional[str], key: str, api_cam: Optional[dict] = None,
                          db_cams: Optional[dict] = None):
        """Returns the client and the (method, params) calls made to Moonraker."""
        calls = []

        async def respond(method: str, params: Optional[dict] = None, timeout: float = 10.0):
            calls.append((method, params))
            if method == API_CALL and api_cam is not None:
                return {"result": {"webcam": api_cam}}, None
            if method == DB_CALL and db_cams is not None:
                return {"result": {"value": db_cams}}, None
            return {}, "not found"

        jrpc = AsyncMock(spec=MoonrakerClient)
        jrpc.moonraker_uri = "ws://127.0.0.1:7125/websocket"
        jrpc.send_and_receive_method.side_effect = respond
        data_sync = MagicMock(server_info=ServerInfo().updateWith({"moonraker_version": version}))
        return await WebcamManager(jrpc, data_sync).get_webcam_client(key), calls

    async def test_uses_uid_if_supported_or_version_unknown(self):
        for version in ("v0.8.0-143-ga232260", "v0.9.3-0-g1234567", "0.9.3", None):
            with self.subTest(version=version):
                client, calls = await self._get_client(version, "u1", api_cam=_cam("Front"))
                self.assertEqual("Front", client.name)
                self.assertEqual([(API_CALL, {"uid": "u1"})], calls)

    async def test_uses_name_without_uid_support(self):
        for version in ("v0.8.0-80-g1234567", "v0.8.0-142-g1234567"):
            with self.subTest(version=version):
                client, calls = await self._get_client(version, "Front", api_cam=_cam("Front"))
                self.assertEqual("Front", client.name)
                self.assertEqual([(API_CALL, {"name": "Front"})], calls)

    async def test_uses_app_db_on_legacy_versions(self):
        cams = {"a": _cam("A"), "b": _cam("Default3")}
        for version in ("v0.8.0-23-g18f5ff4-dirty", "v0.8.0-79-g1234567", "v0.7.1-900-g1234567"):
            for key in ("b", "Default3"):
                with self.subTest(version=version, key=key):
                    client, calls = await self._get_client(version, key, db_cams=cams)
                    self.assertEqual("http://127.0.0.1/Default3/?action=snapshot", client.uri)
                    self.assertEqual(90, client.rotation)
                    self.assertEqual([DB_CALL], [method for method, _ in calls])

    async def test_failed_lookup_does_not_try_another_method(self):
        for version in ("v0.8.0-23-g18f5ff4", "v0.8.0-100-g1234567", "v0.9.3-0-g1234567"):
            with self.subTest(version=version):
                client, calls = await self._get_client(version, "x")
                self.assertIsNone(client)
                self.assertEqual(1, len(calls))

    async def test_unknown_webcam_in_app_db(self):
        client, _ = await self._get_client("v0.8.0-23-g18f5ff4", "x", db_cams={"a": _cam("A")})
        self.assertIsNone(client)


class TestParseMoonrakerVersion(unittest.TestCase):

    def test_formats(self):
        for raw, expected in {
            "v0.8.0-23-g18f5ff4-dirty": (0, 8, 0, 23),
            "v0.10.0-1-g1234567": (0, 10, 0, 1),
            "0.9.3": (0, 9, 3, 0),
            "?": (0, 0, 0, 0),
        }.items():
            with self.subTest(raw=raw):
                self.assertEqual(expected, parse_moonraker_version(raw))


if __name__ == "__main__":
    unittest.main()
