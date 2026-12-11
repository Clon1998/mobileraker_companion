from asyncio import AbstractEventLoop
import asyncio
import base64
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Coroutine, Dict, List, Optional, Set, Union
import time
import uuid


import requests
from mobileraker.client.mobileraker_fcm_client import MobilerakerFcmClient
from mobileraker.client.moonraker_client import MoonrakerClient
from mobileraker.client.webcam_snapshot_client import WebcamSnapshotClient
from mobileraker.data.dtos.mobileraker.companion_meta_dto import CompanionMetaDataDto
from mobileraker.data.dtos.mobileraker.companion_response_dto import CompanionResponseDto
from mobileraker.data.dtos.mobileraker.companion_request_dto import ContentDto, DeviceRequestDto, FcmRequestDto, LiveActivityContentDto, NotificationContentDto, ProgressNotificationContentDto
from mobileraker.data.dtos.mobileraker.notification_config_dto import DeviceNotificationEntry
from mobileraker.data.dtos.moonraker.printer_snapshot import PrinterSnapshot
from mobileraker.service.data_sync_service import DataSyncService
from mobileraker.service.notification_evaluator import NotificationEvaluator
from mobileraker.service.webcam_manager import WebcamManager
from mobileraker.util.configs import CompanionLocalConfig, CompanionRemoteConfig

from mobileraker.util.functions import compare_version, generate_notifcation_id_from_uuid, get_software_version, is_valid_uuid, normalized_progress_interval_reached
from mobileraker.util.i18n import translate_implicit, translate_replace_placeholders
from mobileraker.util.notification_placeholders import replace_placeholders


# Device entries whose FCM token the backend reported as unregistered get this marker (UTC ISO timestamp) and an empty
# fcmToken. If the app does not sync a new token within the retention period, the whole fcm.<uuid> entry is deleted.
UNREGISTERED_MARKER_FIELD = 'fcmTokenUnregisteredAt'
UNREGISTERED_ENTRY_RETENTION = timedelta(days=30)
UNREGISTERED_CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60

# The app might start the live activity on its own if it is open, so give it a chance to do so first
LIVE_ACTIVITY_START_DELAY_SECONDS = 20
# iOS ends live activities after 8 hours, so longer prints need a new one before that
LIVE_ACTIVITY_MAX_AGE = timedelta(hours=7, minutes=30)
# How often to ask the backend for the update token of a just started activity. Regular updates also ask for it.
LIVE_ACTIVITY_TOKEN_POLL_SECONDS = 60
LIVE_ACTIVITY_TOKEN_POLL_ATTEMPTS = 30
# Waiting times before each attempt to end live activities again if the backend was not reachable
LIVE_ACTIVITY_END_RETRY_SECONDS = (60, 5 * 60, 15 * 60)


class MobilerakerCompanion:
    '''
        The companion class is the main coordinator between all logic in this project.
        It takes care of handling data updates, issuing new notifications, and updating any snapshot info
    '''

    DEFAULT_WEBCAM_KEY = '_webcamMR'

    def __init__(
            self,
            jrpc: MoonrakerClient,
            data_sync_service: DataSyncService,
            fcm_client: MobilerakerFcmClient,
            webcam_snapshot_client: WebcamSnapshotClient,
            printer_name: str,
            loop: AbstractEventLoop,
            companion_config: CompanionLocalConfig,
            exclude_sensors: List[str] = [],
            pre_notification_gcode: Optional[str] = None,
            post_notification_gcode: Optional[str] = None,
    ) -> None:
        super().__init__()
        self._jrpc: MoonrakerClient = jrpc
        self._data_sync_service: DataSyncService = data_sync_service
        self._fcm_client: MobilerakerFcmClient = fcm_client
        self._default_snapshot_client: WebcamSnapshotClient = webcam_snapshot_client
        self._webcam_manager = WebcamManager(jrpc)
        self.printer_name: str = printer_name
        self.loop: AbstractEventLoop = loop
        self.companion_config: CompanionLocalConfig = companion_config
        self.exclude_sensors: List[str] = exclude_sensors
        self.last_request: Optional[DeviceRequestDto] = None
        # TODO: Fetch this from a remote server for easier configuration :)
        self.remote_config = CompanionRemoteConfig()
        self._logger = logging.getLogger(
            f'mobileraker.{printer_name.replace(".","_")}')
        self._last_snapshot: Optional[PrinterSnapshot] = None
        self._last_apns_message: Optional[int] = None
        self._pending_snapshot: Optional[PrinterSnapshot] = None
        self._evaluation_running: bool = False
        self._error_debounce_seconds: float = 5.0
        self._notification_evaluator = NotificationEvaluator(companion_config, self.remote_config)
        self._pre_notification_gcode: Optional[str] = pre_notification_gcode
        self._post_notification_gcode: Optional[str] = post_notification_gcode
        self._unregistered_cleanup_task: Optional[asyncio.Task] = None
        # Random id of this printer's companion, kept in moonraker's DB (fcm.client.companionId). Loaded on connect.
        self._companion_id: Optional[str] = None
        # Machine ids with a scheduled remote start of a live activity
        self._live_activity_starts: Dict[str, asyncio.Task] = {}
        # Machine id -> state of the live activity this companion started, see LiveActivityConfig
        self._live_activity_states: Dict[str, Dict[str, Any]] = {}
        self._background_tasks: Set[asyncio.Task] = set()

        self._logger.info('MobilerakerCompanion client created for %s, it will ignore the following sensors: %s',
                          printer_name, exclude_sensors)

        self._jrpc.register_connection_listener(self._on_connection_changed)
        self._data_sync_service.register_snapshot_listener(
            self._create_eval_task)

    async def start(self) -> None:
        await self._jrpc.connect()

    def _on_connection_changed(self, connected: bool) -> None:
        if not connected:
            return
        self.loop.create_task(self._update_meta_data())
        # Started once on the first connection; it then runs daily, independent of printer activity
        if self._unregistered_cleanup_task is None:
            self._unregistered_cleanup_task = self.loop.create_task(self._run_unregistered_device_cleanup())

    def _create_eval_task(self, snapshot: PrinterSnapshot) -> None:
        self._pending_snapshot = snapshot
        if not self._evaluation_running:
            # Set True here (synchronously, before create_task) so that any subsequent
            # _create_eval_task calls in the same or next event loop tick see it as True
            # and don't spawn a second evaluation loop.
            self._evaluation_running = True
            self.loop.create_task(self._run_evaluations())

    async def _run_evaluations(self) -> None:
        """
        Process pending snapshots one at a time using a latest-wins approach.

        Only the most recent snapshot is evaluated when a new one arrives while an evaluation is
        in progress. Error state snapshots are debounced by a short delay to suppress spurious
        notifications caused by transient WebSocket reconnects or brief Klippy restarts.
        """
        try:
            while self._pending_snapshot is not None:
                snapshot = self._pending_snapshot
                self._pending_snapshot = None

                # Debounce error states: brief Klippy unavailability during reconnects causes
                # print_state="error" even when the print is running fine. Wait a few seconds to
                # see if a recovery snapshot arrives before evaluating.
                if snapshot.print_state == 'error':
                    await asyncio.sleep(self._error_debounce_seconds)
                    if self._pending_snapshot is not None:
                        snapshot = self._pending_snapshot
                        self._pending_snapshot = None

                try:
                    await asyncio.wait_for(self._evaluate(snapshot), timeout=60)
                except asyncio.TimeoutError:
                    self._logger.warning('Evaluation task execution timed out after 60 seconds!')
                except Exception:
                    self._logger.exception('Evaluation task raised an unhandled exception')
        finally:
            self._evaluation_running = False


    async def _evaluate(self, snapshot: PrinterSnapshot) -> None:
        # Limit evaluation to state changes and 5% increments(Later m117 can also trigger notifications, but might use other stuff)
        if not self._fulfills_evaluation_threshold(snapshot):
            return
        self._logger.info(
            'Snapshot passed threshold. LastSnap: %s, NewSnap: %s', self._last_snapshot, snapshot)
        self._last_snapshot = snapshot

        app_cfgs = await self._fetch_app_cfgs()
        ended_live_activities: List[str] = []
        outdated_live_activities: List[DeviceNotificationEntry] = []

        device_requests: List[DeviceRequestDto] = []

        # Cache for webcam images to avoid multiple requests for the same image
        webcam_snapshots: Dict[str, str] = {}

        for cfg in app_cfgs:
            if not cfg.fcm_token:
                continue
            self._logger.info(
                'Evaluate for machineID %s, cfg.version: %s , cfg.snap: %s, cfg.settings: %s', cfg.machine_id, cfg.version, cfg.snap, cfg.settings)

            self._sync_live_activity_state(cfg, snapshot)

            # Use device-specific exclude_filament_sensors if available
            exclude_sensors = cfg.settings.exclude_filament_sensors if hasattr(cfg.settings, 'exclude_filament_sensors') else self.exclude_sensors
            
            # Evaluate all notifications for this device
            result = self._notification_evaluator.evaluate_all_notifications_for_device(
                cfg, snapshot, self._last_snapshot, exclude_sensors
            )

            # Handle live activity side effect
            if result.has_live_activity:
                self._last_apns_message = time.monotonic_ns()

            # Log notifications using isinstance() for clean type checking
            self._logger.info('%i notifications generated for machineID: %s', len(result.notifications), cfg.machine_id)
            
            # Debug logging with proper type checking
            if result.notifications:
                notification_types = []
                for notification in result.notifications:
                    if isinstance(notification, LiveActivityContentDto):
                        notification_types.append('liveActivity')
                        self._logger.info('LiveActivity notification: progress=%s, eta=%s', 
                                         notification.progress, notification.eta)
                    elif isinstance(notification, ProgressNotificationContentDto):
                        notification_types.append('progressBar')
                        self._logger.info('ProgressBar notification: %s - %s (progress: %s%%)', 
                                         notification.title, notification.body, notification.progress)
                    elif isinstance(notification, NotificationContentDto):
                        # Determine type from channel for logging
                        noti_type = notification.channel.split('-')[-1] if '-' in notification.channel else 'unknown'
                        notification_types.append(noti_type)
                        self._logger.info('%s notification: %s - %s', noti_type, 
                                         notification.title, notification.body)
                
                self._logger.info('Notification types: %s', ', '.join(notification_types))
            
            if result.notifications:
                # Take a webcam image specific to this device's preferences
                ascii_img = await self._take_webcam_image_for_device(webcam_snapshots, cfg)
                if ascii_img:
                    # Set the webcam image to all notification DTOs
                    for notification in result.notifications:
                        if isinstance(notification, NotificationContentDto):
                            notification.image = ascii_img
                
                # Create device request
                dto = DeviceRequestDto(
                    # Version 2 is used to indicate that we want to use flattened structure of awesome notifications. This is only available in 2.6.10 and later
                    version= 2 if cfg.version is not None and compare_version(cfg.version, "2.6.10") >= 0 else 1,
                    printer_id=cfg.machine_id,
                    token=cfg.fcm_token,
                    notifcations=result.notifications
                )
                device_requests.append(dto)
            
            await self._update_app_snapshot(cfg, snapshot, result.has_progress_notification, result.has_progressbar_notification, result.has_live_activity)
            await self._clean_up_apns(cfg, snapshot)

            if snapshot.print_state not in ['printing', 'paused']:
                if cfg.live_activity.is_running:
                    ended_live_activities.append(cfg.machine_id)
            elif self._can_start_live_activity(cfg, snapshot):
                self._schedule_live_activity_start(cfg.machine_id)
            elif self._must_replace_live_activity(cfg, snapshot):
                outdated_live_activities.append(cfg)

        if device_requests:
            await self._push_and_clear_faulty(device_requests)

        for machine_id in ended_live_activities:
            await self._write_live_activity_state(machine_id, None)
        for cfg in outdated_live_activities:
            await self._push_live_activity_start(cfg, snapshot)
        
        self._logger.info('---- Completed Evaluations Task! ----')

    async def _update_meta_data(self) -> None:
        if self._companion_id is None:
            self._companion_id = await self._load_or_create_companion_id()
            if self._companion_id is None:
                # Writing fcm.client now would drop a companion id we just failed to read
                return
        client_info = CompanionMetaDataDto(version=get_software_version(), companion_id=self._companion_id)
        try:
            _, k_err = await self._jrpc.send_and_receive_method("server.database.post_item",
                                                                {"namespace": "mobileraker", "key": "fcm.client", "value": client_info.toJSON()})
            if k_err:
                self._logger.warning(
                    "Could not write companion meta into moonraker database, moonraker returned error %s", k_err)
            else:
                self._logger.info(
                    "Updated companion meta data in moonraker database")
        except (ConnectionError, asyncio.TimeoutError) as err:
            self._logger.warning(
                "Could not write companion meta into moonraker database, %s: %s", type(err), err)

    async def _load_or_create_companion_id(self) -> Optional[str]:
        """
        Returns the companion id stored in fcm.client, or a new random one if there is none yet. The id is a random
        UUID that only tells the backend which printer a push request comes from, so it can count distinct printers.
        It lives in moonraker's DB, so it survives restarts and reinstalls of the companion. Returns None if moonraker
        could not be reached.
        """
        try:
            response, k_err = await self._jrpc.send_and_receive_method("server.database.get_item",
                                                                       {"namespace": "mobileraker", "key": "fcm.client"})
        except (ConnectionError, asyncio.TimeoutError) as err:
            self._logger.warning(
                "Could not read companion meta from moonraker database, %s: %s", type(err), err)
            return None

        # An error here means fcm.client does not exist yet (first start)
        stored = response["result"]["value"] if not k_err and response else None
        companion_id = stored.get("companionId") if isinstance(stored, dict) else None
        if is_valid_uuid(companion_id):
            return str(companion_id)

        companion_id = str(uuid.uuid4())
        self._logger.info("Generated new companion id %s", companion_id)
        return companion_id

    def _fulfills_evaluation_threshold(self, snapshot: PrinterSnapshot) -> bool:
        if self._last_snapshot is None:
            self._logger.info('No last snapshot available. Evaluating!')
            return True

        if self._last_snapshot.print_state != snapshot.print_state and not snapshot.is_timelapse_pause:
            self._logger.info('State changed. Evaluating!')
            return True

        if self._last_snapshot.m117_hash != snapshot.m117_hash and snapshot.m117 is not None and snapshot.m117.startswith('$MR$:'):
            self._logger.info('M117 changed. Evaluating!')
            return True

        if self._last_snapshot.gcode_response_hash != snapshot.gcode_response_hash and snapshot.gcode_response is not None and snapshot.gcode_response.startswith('MR_NOTIFY:'):
            self._logger.info('GcodeResponse changed. Evaluating!')
            return True


        if not self._last_snapshot.eta_available and snapshot.eta_available:
            self._logger.info('ETA is available. Evaluating!')
            return True

        # TODO: This is not yet working as intended. The eta does not trigger an evaluation with the current code!
        # Check if eta changed by more than 10 minutes and the last live activity update was more than 30 seconds ago
        # if (self._last_apns_message is not None and 
        #     (time.monotonic_ns() - self._last_apns_message) / 1e9 > 30 and
        #     self._last_snapshot.eta is not None and snapshot.eta is not None and 
        #     abs((self._last_snapshot.eta - snapshot.eta).seconds) > 600):
        #     self._logger.info('ETA changed by more than 10 minutes after 30 sec. Evaluating!')
        #     return True

        # Progress evaluation
        last_progress = self._last_snapshot.progress
        cur_progress = snapshot.progress
        if last_progress != cur_progress:
            if last_progress is None or cur_progress is None:
                self._logger.info('Progress is None. Evaluating!')
                return True

            if normalized_progress_interval_reached(last_progress, cur_progress, self.remote_config.increments):
                self._logger.info('Progress reached minimum interval. Evaluating!')
                return True
        
        # Filament sensor evaluation 
        
        last_sensors = self._last_snapshot.filament_sensors
        cur_sensors = snapshot.filament_sensors

        # check if any of the new sensors is enabled and 
        for key, sensor in cur_sensors.items():
            # Skip sensors the user wants to ignore
            if key in self.exclude_sensors:
                continue

            # do not skip disabled sensors, as they might have been enabled in the meantime
            last_sensor = last_sensors.get(key)
            if last_sensor is None:
                self._logger.info('Initial filament sensor "%s" detected. Evaluating!', key)
                return True
            if last_sensor.filament_detected != sensor.filament_detected:
                self._logger.info('Filament sensor "%s" triggered. Evaluating!', key)
                return True
            if last_sensor.enabled != sensor.enabled:
                self._logger.info('Filament sensor "%s" enabled/disabled. Evaluating!', key)
                return True

        # Time evaluation
        if (datetime.now() - self._last_snapshot.timestamp).seconds >= (self.remote_config.interval+5): # add 5 seconds to ensure other values are also updated
            self._logger.info('Time-Interval reached. Evaluating!')
            return True


        # Yes I know I can return on the last if, but I want to log the reason why it triggered an evaluation
        return False

    async def _fetch_app_cfgs(self) -> List[DeviceNotificationEntry]:
        try:
            response, k_error = await self._jrpc.send_and_receive_method("server.database.get_item",
                                                                         {"namespace": "mobileraker", "key": "fcm"})
            if k_error:
                self._logger.warning(
                    "Could not fetch app cfgs from moonraker, moonraker returned error %s", k_error)
                return []
            cfgs = []
            raw_cfgs = response["result"]["value"]
            for entry_id in raw_cfgs:
                if not is_valid_uuid(entry_id):
                    continue

                device_json = raw_cfgs[entry_id]
                if ('fcmToken' not in device_json):
                    await self._remove_old_fcm_cfg(entry_id)
                    continue
                try:
                    cfg = DeviceNotificationEntry.fromJSON(
                        entry_id, device_json)
                except (KeyError, TypeError, ValueError, AttributeError) as err:
                    # An incomplete entry (e.g. only fcmToken synced so far) must not break the other devices
                    self._logger.warning(
                        'Skipping incomplete device entry %s, %s: %s', entry_id, type(err).__name__, err)
                    continue
                cfgs.append(cfg)

            self._logger.info('Fetched %i app Cfgs!', len(cfgs))
            return cfgs
        except (ConnectionError, asyncio.TimeoutError) as err:
            self._logger.warning(
                "Could not fetch app cfgs from moonraker, %s: %s", type(err), err)
            return []

    def _sync_live_activity_state(self, cfg: DeviceNotificationEntry, snapshot: PrinterSnapshot) -> None:
        """Adjusts the state of the remotely started live activity in the entry to what the companion knows."""
        if not cfg.live_activity.is_running:
            # The app rewrites the whole entry on some changes, which must not start a second activity
            cfg.live_activity.state = self._live_activity_states.get(cfg.machine_id)
        file = cfg.live_activity.file
        if snapshot.print_state in ['printing', 'paused'] and file and snapshot.filename and file != snapshot.filename:
            # Left over from another print, e.g. it ended while the companion was not running
            cfg.live_activity.state = None
            self._live_activity_states.pop(cfg.machine_id, None)

    def _can_start_live_activity(self, cfg: DeviceNotificationEntry, snapshot: PrinterSnapshot) -> bool:
        return (snapshot.print_state == 'printing'
                and cfg.live_activity.can_start
                and not cfg.live_activity.is_running
                # Already started by the app
                and not (cfg.apns is not None and cfg.apns.liveActivity))

    def _must_replace_live_activity(self, cfg: DeviceNotificationEntry, snapshot: PrinterSnapshot) -> bool:
        started_at = cfg.live_activity.started_at
        return (snapshot.print_state in ['printing', 'paused']
                and cfg.live_activity.can_start
                and started_at is not None
                and datetime.now(timezone.utc) - started_at >= LIVE_ACTIVITY_MAX_AGE
                # Without a token the old one can not be ended, and the new one would most likely not be updated either
                and bool(self._live_activity_token(cfg)))

    @staticmethod
    def _live_activity_token(cfg: DeviceNotificationEntry) -> str:
        return (cfg.apns.liveActivity if cfg.apns is not None else '') or cfg.live_activity.token

    def _schedule_live_activity_start(self, machine_id: str) -> None:
        if machine_id in self._live_activity_starts:
            return
        self._logger.info('Starting live activity for %s in %is', machine_id, LIVE_ACTIVITY_START_DELAY_SECONDS)
        task = self.loop.create_task(self._start_live_activity(machine_id))
        self._live_activity_starts[machine_id] = task
        task.add_done_callback(lambda _: self._live_activity_starts.pop(machine_id, None))

    async def _start_live_activity(self, machine_id: str) -> None:
        try:
            await asyncio.sleep(LIVE_ACTIVITY_START_DELAY_SECONDS)

            snapshot = self._last_snapshot
            cfg = await self._fetch_app_cfg(machine_id)
            if snapshot is None or cfg is None or not cfg.fcm_token:
                return
            self._sync_live_activity_state(cfg, snapshot)
            if not self._can_start_live_activity(cfg, snapshot):
                self._logger.info('Live activity for %s does not need to be started anymore', machine_id)
                return
            await self._push_live_activity_start(cfg, snapshot)
        except Exception:
            self._logger.exception('Unexpected error while starting live activity for %s', machine_id)

    async def _push_live_activity_start(self, cfg: DeviceNotificationEntry, snapshot: PrinterSnapshot) -> None:
        """Starts a live activity via push. If one is already running, it is replaced."""
        machine_id = cfg.machine_id
        old_state = cfg.live_activity.state
        notifications: List[ContentDto] = []
        if old_state is not None:
            notifications.append(self._live_activity_content(cfg, snapshot, 'end', self._live_activity_token(cfg), dismiss=True))
        notifications.append(self._live_activity_content(
            cfg, snapshot, 'start', cfg.live_activity.push_to_start,
            attributes=cfg.live_activity.attributes,
            alert_title=translate_replace_placeholders('state_title', cfg, snapshot, self.companion_config),
            alert_body=translate_replace_placeholders('state_printing_body', cfg, snapshot, self.companion_config),
        ))

        # Written first: without it the next evaluation would start another activity
        state = {"startedAt": datetime.now(timezone.utc).isoformat(), "file": snapshot.filename, "token": ""}
        if not await self._write_live_activity_state(machine_id, state):
            return
        try:
            response = await self._push_live_activity(cfg, notifications)
            failed = response is not None and machine_id in self._parse_response(response).failed_live_activity_starts
        except requests.exceptions.RequestException as err:
            self._logger.error("Could not start live activity for %s, %s: %s", machine_id, type(err), err)
            failed = True
        if failed:
            self._logger.warning('Live activity for %s was not started, the next evaluation tries again', machine_id)
            await self._write_live_activity_state(machine_id, old_state)
            return
        self._logger.info('Requested %s of live activity for %s', 'start' if old_state is None else 'replacement', machine_id)
        if old_state is not None and cfg.apns is not None:
            # Belongs to the replaced activity
            await self._db_call("server.database.delete_item", f"fcm.{machine_id}.apns")
        self._create_background_task(self._poll_live_activity_token(machine_id, state))

    async def _poll_live_activity_token(self, machine_id: str, state: Dict[str, Any]) -> None:
        """Asks the backend for the update token of a just started activity, so updates do not have to wait for it."""
        for _ in range(LIVE_ACTIVITY_TOKEN_POLL_ATTEMPTS):
            await asyncio.sleep(LIVE_ACTIVITY_TOKEN_POLL_SECONDS)
            # Ended or replaced
            if self._live_activity_states.get(machine_id) is not state:
                return
            snapshot = self._last_snapshot
            cfg = await self._fetch_app_cfg(machine_id)
            if snapshot is None or cfg is None or not cfg.fcm_token:
                continue
            if state['token'] or self._live_activity_token(cfg):
                return
            try:
                await self._push_live_activity(cfg, [self._live_activity_content(cfg, snapshot, 'update', '')])
            except requests.exceptions.RequestException as err:
                self._logger.warning("Could not ask for live activity token of %s, %s: %s", machine_id, type(err), err)

    async def _retry_live_activity_end(self, dtos: List[DeviceRequestDto]) -> None:
        for delay in LIVE_ACTIVITY_END_RETRY_SECONDS:
            await asyncio.sleep(delay)
            if self._last_snapshot is None or self._last_snapshot.print_state in ['printing', 'paused']:
                # Would end the activity of the new print
                return
            try:
                await self._push_in_background(dtos)
                self._logger.info('Ended live activities of %i device(s) after a failed attempt', len(dtos))
                return
            except requests.exceptions.RequestException as err:
                self._logger.warning("Could not end live activities, %s: %s", type(err), err)

    def _live_activity_content(self, cfg: DeviceNotificationEntry, snapshot: PrinterSnapshot, event: str, token: str,
                               **kwargs: Any) -> LiveActivityContentDto:
        return LiveActivityContentDto(
            event,
            token,
            snapshot.progress or 0,
            snapshot.calc_eta_seconds_utc(cfg.settings.eta_sources),
            snapshot.print_state,
            snapshot.filename,
            **kwargs,
        )

    async def _push_live_activity(self, cfg: DeviceNotificationEntry, notifications: List[ContentDto]) -> Optional[requests.Response]:
        dtos = [DeviceRequestDto(version=2, printer_id=cfg.machine_id, token=cfg.fcm_token, notifcations=notifications)]
        response = await self._push_in_background(dtos)
        if response is not None:
            await self._save_live_activity_tokens(dtos, response)
        return response

    @staticmethod
    def _parse_response(response: requests.Response) -> CompanionResponseDto:
        try:
            return CompanionResponseDto.fromJSON(response.json())
        except ValueError:
            return CompanionResponseDto()

    async def _push_in_background(self, dtos: List[DeviceRequestDto]) -> Optional[requests.Response]:
        request = FcmRequestDto(dtos, companion_id=self._companion_id)
        return await self.loop.run_in_executor(None, self._fcm_client.push, request)

    async def _write_live_activity_state(self, machine_id: str, state: Optional[Dict[str, Any]]) -> bool:
        key = f"fcm.{machine_id}.liveActivity.state"
        if state is None:
            self._live_activity_states.pop(machine_id, None)
            return await self._db_call("server.database.delete_item", key)
        if not await self._db_call("server.database.post_item", key, state):
            return False
        self._live_activity_states[machine_id] = state
        return True

    async def _save_live_activity_tokens(self, dtos: List[DeviceRequestDto], response: requests.Response) -> None:
        """Keeps the update tokens the app uploaded to the backend, so they survive a restart of the backend."""
        tokens = self._parse_response(response).live_activity_tokens
        for dto in dtos:
            token = tokens.get(dto.printer_id)
            if not token:
                continue
            if any(isinstance(n, LiveActivityContentDto) and n.token != token for n in dto.notifcations):
                self._logger.info('Received new live activity token for %s', dto.printer_id)
                if dto.printer_id in self._live_activity_states:
                    self._live_activity_states[dto.printer_id]['token'] = token
                await self._db_call("server.database.post_item", f"fcm.{dto.printer_id}.liveActivity.state.token", token)

    async def _fetch_app_cfg(self, machine_id: str) -> Optional[DeviceNotificationEntry]:
        return next((c for c in await self._fetch_app_cfgs() if c.machine_id == machine_id), None)

    def _create_background_task(self, coro: Coroutine[Any, Any, None]) -> None:
        async def run() -> None:
            try:
                await coro
            except Exception:
                self._logger.exception('Background task failed')

        # The loop only keeps weak references
        task = self.loop.create_task(run())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _remove_old_fcm_cfg(self, machine_id: str) -> None:
        try:
            await self._jrpc.send_method(
                method="server.database.delete_item",
                params={"namespace": "mobileraker",
                        "key": f"fcm.{machine_id}"},
            )
        except (ConnectionError, asyncio.TimeoutError)as err:
            self._logger.warning(
                "Could not remove old fcm cfg for %s, %s", machine_id, err)


    async def _push_and_clear_faulty(self, dtos: List[DeviceRequestDto]):
        if self._pre_notification_gcode:
            await self._send_gcode(self._pre_notification_gcode)
        response: Optional[requests.Response] = None
        try:
            if dtos:
                request = FcmRequestDto(dtos, companion_id=self._companion_id)
                response = self._fcm_client.push(request)
        except requests.exceptions.RequestException as err:
            self._logger.error(
                "Could not push notifications to mobileraker backend, %s: %s", type(err), err)
            ends: List[DeviceRequestDto] = []
            for dto in dtos:
                end = [n for n in dto.notifcations if isinstance(n, LiveActivityContentDto) and n.live_activity_event == 'end']
                if end:
                    ends.append(DeviceRequestDto(version=dto.version, printer_id=dto.printer_id, token=dto.token, notifcations=list(end)))
            if ends:
                self._create_background_task(self._retry_live_activity_end(ends))
        if self._post_notification_gcode:
            await self._send_gcode(self._post_notification_gcode)
        if response is not None:
            await self._remove_unregistered_devices(dtos, response)
            await self._save_live_activity_tokens(dtos, response)

    async def _remove_unregistered_devices(self, dtos: List[DeviceRequestDto], response: requests.Response) -> None:
        """
        Marks the device entries whose FCM token the backend reported as unregistered (app uninstalled or token rotated)
        and pauses pushes to them. The entry is kept for now: the app only syncs single fields, so deleting it right
        away would lose the settings of a device that just has not synced its new token yet.
        """
        try:
            body = CompanionResponseDto.fromJSON(response.json())
        except ValueError:
            self._logger.warning(
                "Could not parse the mobileraker backend response, skipping clean-up of unregistered devices")
            return

        stale_tokens = set(body.unregistered_tokens)
        if not stale_tokens:
            return

        stale_devices = sorted({(dto.printer_id, dto.token) for dto in dtos if dto.token in stale_tokens})
        self._logger.info(
            "Backend reported %i unregistered FCM token(s), affecting %i device entries", len(stale_tokens), len(stale_devices))
        for machine_id, token in stale_devices:
            await self._mark_device_unregistered(machine_id, token)

    async def _mark_device_unregistered(self, machine_id: str, stale_token: str) -> None:
        """
        Marks fcm.<machine_id> with the current time and empties its fcmToken, but only if the entry still holds the
        stale token: the app may have synced a fresh token since the notifications were sent. Entries with an empty
        fcmToken are skipped by the evaluation; the app overwrites the field when it syncs a new token, and the daily
        clean-up then drops the marker (or deletes the entry once it stayed unregistered for the retention period).

        The marker is written first, so a failure in between never leaves an empty token without a marker.
        """
        prefix = f"fcm.{machine_id}"
        try:
            response, k_error = await self._jrpc.send_and_receive_method(
                "server.database.get_item", {"namespace": "mobileraker", "key": f"{prefix}.fcmToken"})
            if k_error:
                self._logger.warning(
                    "Could not read FCM token of device entry %s, moonraker returned error %s", machine_id, k_error)
                return
            if response["result"]["value"] != stale_token:
                self._logger.info(
                    "Device entry %s got a new FCM token in the meantime, keeping it", machine_id)
                return

            marked_at = datetime.now(timezone.utc).isoformat()
            for field, value in ((UNREGISTERED_MARKER_FIELD, marked_at), ("fcmToken", "")):
                _, k_error = await self._jrpc.send_and_receive_method(
                    "server.database.post_item", {"namespace": "mobileraker", "key": f"{prefix}.{field}", "value": value})
                if k_error:
                    self._logger.warning(
                        "Could not write %s of device entry %s, moonraker returned error %s", field, machine_id, k_error)
                    return
            self._logger.info(
                "Device entry %s: FCM token %s... is no longer registered. Pushes are paused until the app syncs a new "
                "token; the entry is deleted if that does not happen within %i days",
                machine_id, stale_token[:8], UNREGISTERED_ENTRY_RETENTION.days)
        except (ConnectionError, asyncio.TimeoutError, KeyError, TypeError) as err:
            self._logger.warning(
                "Could not mark device entry %s as unregistered, %s: %s", machine_id, type(err), err)

    async def _run_unregistered_device_cleanup(self) -> None:
        while True:
            try:
                await self._cleanup_unregistered_devices()
            except Exception:
                self._logger.exception("Clean-up of unregistered device entries failed")
            await asyncio.sleep(UNREGISTERED_CLEANUP_INTERVAL_SECONDS)

    async def _cleanup_unregistered_devices(self, now: Optional[datetime] = None) -> None:
        """
        Handles every device entry carrying the unregistered marker:
        - fcmToken set again: the app synced a new token, so only the marker is removed.
        - fcmToken empty and marked longer than the retention period: the whole fcm.<uuid> entry is deleted.
        - otherwise it is left alone. A marker that cannot be parsed is reset to now, so the entry still expires.
        """
        now = now or datetime.now(timezone.utc)
        try:
            response, k_error = await self._jrpc.send_and_receive_method(
                "server.database.get_item", {"namespace": "mobileraker", "key": "fcm"})
            if k_error:
                self._logger.warning(
                    "Could not fetch device entries for clean-up, moonraker returned error %s", k_error)
                return
            raw_cfgs = response["result"]["value"]
        except (ConnectionError, asyncio.TimeoutError, KeyError, TypeError) as err:
            self._logger.warning("Could not fetch device entries for clean-up, %s: %s", type(err), err)
            return
        if not isinstance(raw_cfgs, dict):
            return

        for machine_id, entry in list(raw_cfgs.items()):
            if not is_valid_uuid(machine_id) or not isinstance(entry, dict) or UNREGISTERED_MARKER_FIELD not in entry:
                continue
            prefix = f"fcm.{machine_id}"
            if entry.get("fcmToken"):
                if await self._db_call("server.database.delete_item", f"{prefix}.{UNREGISTERED_MARKER_FIELD}"):
                    self._logger.info("Device entry %s synced a new FCM token, removed its unregistered marker", machine_id)
                continue

            marked_at = self._parse_marker(entry[UNREGISTERED_MARKER_FIELD])
            if marked_at is None:
                await self._db_call("server.database.post_item", f"{prefix}.{UNREGISTERED_MARKER_FIELD}", now.isoformat())
                continue
            if now - marked_at >= UNREGISTERED_ENTRY_RETENTION:
                if await self._db_call("server.database.delete_item", prefix):
                    self._logger.info(
                        "Deleted device entry %s (%s): its FCM token stayed unregistered since %s",
                        machine_id, entry.get("machineName"), marked_at.date())

    @staticmethod
    def _parse_marker(value: Any) -> Optional[datetime]:
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    async def _db_call(self, method: str, key: str, value: Any = None) -> bool:
        """Runs one moonraker DB call on the mobileraker namespace; returns False (and logs) on any error."""
        params: Dict[str, Any] = {"namespace": "mobileraker", "key": key}
        if value is not None:
            params["value"] = value
        try:
            _, k_error = await self._jrpc.send_and_receive_method(method, params)
        except (ConnectionError, asyncio.TimeoutError) as err:
            self._logger.warning("%s %s failed, %s: %s", method, key, type(err), err)
            return False
        if k_error:
            self._logger.warning("%s %s failed, moonraker returned error %s", method, key, k_error)
            return False
        return True

    async def _send_gcode(self, gcode: str) -> None:
        try:
            _, k_err = await self._jrpc.send_and_receive_method(
                "printer.gcode.script", {"script": gcode}
            )
            if k_err:
                self._logger.warning("Gcode script returned error: %s", k_err)
            else:
                self._logger.info("Sent gcode script: %s", gcode)
        except (ConnectionError, asyncio.TimeoutError) as err:
            self._logger.warning("Could not send gcode script, %s: %s", type(err), err)

    async def _update_app_snapshot(self, cfg: DeviceNotificationEntry, printer_snap: PrinterSnapshot, had_progress: bool, had_progressbar: bool, had_progress_liveactivity: bool) -> None:
        try:
            last = cfg.snap

            progress_update = None
            if printer_snap.print_state not in ['printing', 'paused']:
                progress_update = 0
            elif had_progress:
                progress_update = printer_snap.progress

            progress_live_activity_update = None
            if printer_snap.print_state not in ['printing', 'paused']:
                progress_live_activity_update = 0
            elif had_progress_liveactivity:
                progress_live_activity_update = printer_snap.progress

            progressbar_update = None
            if printer_snap.print_state not in ['printing', 'paused']:
                progressbar_update = 0
            elif had_progressbar:
                progressbar_update = printer_snap.progress

            # get list of all filament that have no filament detected (Enabled and Disabled, if we only use enabled once, this might trigger a notification if the user enables a sensor and it detects no filament)
            filament_sensors = [key for key, sensor in printer_snap.filament_sensors.items() if not sensor.filament_detected and not key in self.exclude_sensors]
            now = datetime.now()
            
            updated = last.copy_with(
                state=printer_snap.print_state if last.state != printer_snap.print_state and not printer_snap.is_timelapse_pause else None,
                progress=progress_update,
                progress_live_activity=progress_live_activity_update,
                progress_progressbar=progressbar_update,
                m117=printer_snap.m117_hash if last.m117 != printer_snap.m117_hash else None,
                gcode_response=printer_snap.gcode_response_hash if last.gcode_response != printer_snap.gcode_response_hash else None,
                filament_sensors=filament_sensors if last.filament_sensors != filament_sensors else None,
                last_progress=now if had_progress else last.last_progress,
                last_progress_live_activity=now if had_progress_liveactivity else last.last_progress_live_activity,
                last_progress_progressbar=now if had_progressbar else last.last_progress_progressbar
            )

            if updated == last:
                self._logger.info(
                    "No snap update necessary for %s", cfg.machine_id)
                return

            self._logger.info('Updating snap in FCM Cfg for %s: %s',
                              cfg.machine_id, updated)
            response, k_err = await self._jrpc.send_and_receive_method("server.database.post_item",
                                                                       {"namespace": "mobileraker", "key": f"fcm.{cfg.machine_id}.snap", "value": updated.toJSON()})
            if k_err:
                self._logger.warning(
                    "Could not update snap in FCM Cfg for %s, moonraker returned error %s", cfg.machine_id, k_err)
            else:
                self._logger.info(
                    'Updated snap in FCM Cfg for %s: %s', cfg.machine_id, response)

        except (ConnectionError, asyncio.TimeoutError) as err:
            self._logger.warning(
                "Could not update snap in FCM Cfg for %s, %s: %s", cfg.machine_id, type(err), err)

    async def _clean_up_apns(self, cfg: DeviceNotificationEntry, printer_snap: PrinterSnapshot) -> None:
        if (cfg.apns is None):
            return
        if (printer_snap.print_state in ['printing', 'paused']):
            return
        machine_id = cfg.machine_id

        try:
            self._logger.info('Deleting APNS for %s', machine_id)
            _, k_err = await self._jrpc.send_and_receive_method(
                method="server.database.delete_item",
                params={"namespace": "mobileraker",
                        "key": f"fcm.{machine_id}.apns"},
            )
            if k_err:
                self._logger.warning(
                    "Could not remove apns for %s, moonraker returned error %s", machine_id, k_err)
            else:
                self._logger.info(
                    "Removed apns for %s", machine_id)
        except (ConnectionError, asyncio.TimeoutError)as err:
            self._logger.warning(
                "Could not remove apns for %s, %s", machine_id, err)
    
    async def _take_webcam_image_for_device(self, cache: Dict[str, str], cfg: DeviceNotificationEntry) -> Optional[str]:
        """
        Takes a webcam snapshot for a specific device based on its webcam preferences.
        
        Args:
            cfg (DeviceNotificationEntry): The device configuration
            
        Returns:
            Optional[bytes]: The snapshot image as bytes if successful, or None on failure
        """
        
        # Legacy support for snapshot_webcam in conf file
        if not hasattr(cfg.settings, 'snapshot_webcam') and not self.companion_config.include_snapshot:
            self._logger.info('Legacy config detected and disables including of webcam snapshots.')
            return None
        
        #new device specific snapshot_webcam
        if hasattr(cfg.settings, 'snapshot_webcam') and not cfg.settings.snapshot_webcam:
            self._logger.info('Device specific snapshot_webcam is set to false. Skipping webcam snapshot.')
            return None
        
        webcam_key = cfg.settings.snapshot_webcam if hasattr(cfg.settings, 'snapshot_webcam') else self.DEFAULT_WEBCAM_KEY
        
        if webcam_key in cache :
            return cache[webcam_key]
                
        try:
            # Get the appropriate snapshot client for this device
            snapshot_client = await self._get_snapshot_client_for_device(webcam_key) # type: ignore
            
            if snapshot_client is None:
                self._logger.warning("No snapshot client found for webcam: %s", webcam_key)
                return None
            # Take a snapshot
            img_bytes = snapshot_client.capture_snapshot()
            
            if img_bytes:
                img = base64.b64encode(img_bytes).decode("ascii")
                cache[webcam_key] = img # type: ignore -> we are sure that the key is a str ant not a none
                return img
            return None
        except Exception as e:
            self._logger.error("Error taking webcam image: %s", str(e))
            return None
        
    async def _get_snapshot_client_for_device(self, webcam: str) -> Optional[WebcamSnapshotClient]:
        """
        Get an appropriate SnapshotClient for a device based on its webcam preference.
        
        Args:
            cfg (DeviceNotificationEntry): The device configuration
            
        Returns:
            SnapshotClient: A snapshot client configured for the device
        """

        # Legacy support for snapshot_webcam in conf file
        if webcam == self.DEFAULT_WEBCAM_KEY:
            return self._default_snapshot_client

        # Create a new client for this webcam
        try:
            # Fetch webcam data from Moonraker
            return await self._webcam_manager.get_webcam_client(webcam)

        except Exception as e:
            self._logger.error("Error creating snapshot client: %s", str(e))