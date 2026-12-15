import logging
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit
import time

from mobileraker.client.moonraker_client import MoonrakerClient
from mobileraker.client.webcam_snapshot_client import WebcamSnapshotClient
from mobileraker.data.dtos.moonraker.webcam_data import WebcamData
from mobileraker.service.data_sync_service import DataSyncService
from mobileraker.util.functions import parse_moonraker_version

class WebcamManager:
    """
    Manages webcam configurations and snapshot clients with caching.
    """

    # The app stores webcams in its own DB namespace for older versions. Must match the app's webcamInfoRepository!
    _WEBCAM_API_VERSION = (0, 8, 0, 80)
    # First version that supports looking up webcams by uid, older ones require the name.
    _WEBCAM_UID_VERSION = (0, 8, 0, 143)
    
    def __init__(self, jrpc: MoonrakerClient, data_sync_service: DataSyncService):
        self._jrpc = jrpc
        self._data_sync_service = data_sync_service
        self._logger = logging.getLogger('mobileraker.webcam')
        # Cache stores tuple of (WebcamSnapshotClient, timestamp)
        self._client_cache: Dict[str, Tuple[WebcamSnapshotClient, float]] = {}
        # Cache time-to-live in seconds (1 minute)
        self._CACHE_TTL = 60
        
        # Register for webcam configuration changes
        self._jrpc.register_method_listener('notify_webcams_changed', self.clear_cache)
    
    async def get_webcam_client(self, webcam_uid: str) -> Optional['WebcamSnapshotClient']:
        """
        Get or create a WebcamSnapshotClient for the specified webcam UID.
        Uses cache if available and not expired.
        
        Args:
            webcam_uid (str): The UID of the webcam to fetch.
            
        Returns:
            Optional[WebcamSnapshotClient]: The webcam client if found, None otherwise.
        """
        # Check if we have this client in cache and it's not expired
        if webcam_uid in self._client_cache:
            client, ts = self._client_cache[webcam_uid]
            if time.time() - ts < self._CACHE_TTL:
                return client
            else:
                # expired
                del self._client_cache[webcam_uid]
                self._logger.debug("Cached webcam client for %s expired and was removed", webcam_uid)

        try:
            raw_webcam = await self._fetch_webcam(webcam_uid)
            if raw_webcam is None:
                return None

            webcam_data = WebcamData(raw_webcam)
            
            split_url = urlsplit(self._jrpc.moonraker_uri)
            base_url = f"http://{split_url.hostname}"
            
            # Create client from the data
            client = WebcamSnapshotClient(webcam_data, base_url=base_url)
            
            # Cache this client with current timestamp
            self._client_cache[webcam_uid] = (client, time.time())
            self._logger.info("Successfully fetched and cached webcam client for: %s", webcam_data.name)
            return client
            
        except Exception as e:
            self._logger.error("Error fetching webcam data: %s", str(e))
            return None
    
    async def _fetch_webcam(self, webcam_uid: str) -> Optional[Dict[str, Any]]:
        """
        Fetches the raw webcam data using the method supported by the printer's Moonraker version.

        Args:
            webcam_uid (str): The UID of the webcam as stored by the app.

        Returns:
            Optional[Dict[str, Any]]: The raw webcam data if found, None otherwise.
        """
        raw_version = self._data_sync_service.server_info.moonraker_version
        self._logger.info("Fetching webcam data for UID: %s (Moonraker %s)", webcam_uid, raw_version)

        # The version is only missing if server.info was not synced yet. Assume a current Moonraker in that case.
        version = parse_moonraker_version(raw_version) if raw_version else None
        if version is not None and version < self._WEBCAM_API_VERSION:
            return await self._fetch_from_app_db(webcam_uid)
        if version is not None and version < self._WEBCAM_UID_VERSION:
            # These versions do not return a uid, the app uses the name instead.
            return await self._fetch_from_api({"name": webcam_uid})
        return await self._fetch_from_api({"uid": webcam_uid})

    async def _fetch_from_api(self, params: Dict[str, str]) -> Optional[Dict[str, Any]]:
        """
        Fetches a webcam from Moonraker's webcam API.
        """
        response, k_err = await self._jrpc.send_and_receive_method("server.webcams.get_item", params)
        if k_err:
            self._logger.warning("Failed to fetch webcam data: %s", k_err)
            return None

        if "result" not in response or "webcam" not in response["result"]:
            self._logger.warning("Invalid response format from webcam API")
            return None
        return response["result"]["webcam"]

    async def _fetch_from_app_db(self, webcam_uid: str) -> Optional[Dict[str, Any]]:
        """
        Fetches a webcam from the app's own DB namespace.
        """
        response, k_err = await self._jrpc.send_and_receive_method(
            "server.database.get_item",
            {"namespace": "mobileraker", "key": "webcams"}
        )
        if k_err:
            self._logger.warning("Failed to fetch webcams of the app: %s", k_err)
            return None

        webcams = response["result"]["value"] or {}
        if webcam_uid in webcams:
            return webcams[webcam_uid]

        # App versions up to 2.9.17 stored the name instead of the DB key in the notification settings
        for webcam in webcams.values():
            if webcam.get("name") == webcam_uid:
                return webcam
        self._logger.warning("Webcam %s not found in the webcams of the app", webcam_uid)
        return None

    def clear_cache(self):
        """
        Clears the webcam client cache.
        """
        self._client_cache.clear()
        self._logger.info("Webcam client cache cleared")