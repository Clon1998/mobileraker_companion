from typing import Any, Dict, List, Optional


class ContentDto:
    def __init__(self):
        pass

    def toJSON(self) -> Dict[str, Any]:
        raise NotImplementedError("Subclasses must implement toJSON method")


class NotificationContentDto(ContentDto):
    def __init__(self,
                 id: int,
                 channel: str,
                 title: str,
                 body: str,
                 image: Optional[str] = None,
                 ):
        super().__init__()
        self.id: int = id
        self.channel: str = channel
        self.title: str = title
        self.body: str = body
        self.image: Optional[str] = image

    def toJSON(self) -> Dict[str, Any]:
        json = {
            "id": self.id,
            "channel": self.channel,
            "title": self.title,
            "body": self.body,
        }

        if self.image is not None:
            json['image'] = self.image

        return json
    
    def __str__(self):
        return '%s(%s)' % (
            type(self).__name__,
            ', '.join('%s=%s' % item for item in vars(self).items())
        )


class ProgressNotificationContentDto(ContentDto):
    def __init__(self,
                 progress: int, # (0 - 100)
                 id: int,
                 channel: str,
                 title: str,
                 body: str,
                 ):
        super().__init__()
        self.id: int = id
        self.channel: str = channel
        self.title: str = title
        self.body: str = body
        self.progress: int = progress

    def toJSON(self) -> Dict[str, Any]:
        json = {
            "progress": self.progress,
            "id": self.id,
            "channel": self.channel,
            "title": self.title,
            "body": self.body,
        }

        return json
    
    def __str__(self):
        return '%s(%s)' % (
            type(self).__name__,
            ', '.join('%s=%s' % item for item in vars(self).items())
        )

class LiveActivityContentDto(ContentDto):
    def __init__(self,
                 live_activity_event: Optional[str],  # start, update or end
                 token: str,
                 progress: float,  # (0.0 - 1.0)
                 eta: Optional[int],  # seconds since unix epoch
                 print_state: str,
                 file: Optional[str] = None,
                 attributes: Optional[Dict[str, Any]] = None,  # start only
                 alert_title: Optional[str] = None,  # start only
                 alert_body: Optional[str] = None,  # start only
                 dismiss: bool = False,  # end only: remove the activity instead of leaving it on the lock screen
                 ):
        super().__init__()
        self.live_activity_event: Optional[str] = live_activity_event
        self.token: str = token
        self.progress: float = progress
        self.eta: Optional[int] = eta
        self.print_state: str = print_state
        self.file: Optional[str] = file
        self.attributes: Optional[Dict[str, Any]] = attributes
        self.alert_title: Optional[str] = alert_title
        self.alert_body: Optional[str] = alert_body
        self.dismiss: bool = dismiss

    def toJSON(self) -> Dict[str, Any]:
        json = {
            "type": "update" if self.live_activity_event is None else self.live_activity_event,
            "token": self.token,
            "progress": self.progress,
            "printState": self.print_state,
        }
        if self.eta is not None:
            json['eta'] = self.eta
        if self.file is not None:
            json['file'] = self.file
        if self.attributes is not None:
            json['attributes'] = self.attributes
        if self.alert_title is not None:
            json['alertTitle'] = self.alert_title
        if self.alert_body is not None:
            json['alertBody'] = self.alert_body
        if self.dismiss:
            json['dismiss'] = True
        return json

    def __str__(self):
        return '%s(%s)' % (
            type(self).__name__,
            ', '.join('%s=%s' % item for item in vars(self).items())
        )

class DeviceRequestDto:
    def __init__(self,
                 version: int,
                 printer_id: str,
                 token: str,
                 notifcations: List[ContentDto],
                 ):
        self.version: int = version
        self.printer_id: str = printer_id
        self.token: str = token
        self.notifcations:  List[ContentDto] = notifcations

    def toJSON(self) -> Dict[str, Any]:
        notifications = []
        for n in self.notifcations:
            notifications.append(n.toJSON())

        return {
            "version": self.version,
            "printerIdentifier": self.printer_id,
            "token": self.token,
            "notifications": notifications,
        }

    def __str__(self):
        return '%s(%s)' % (
            type(self).__name__,
            ', '.join('%s=%s' % item for item in vars(self).items())
        )


class FcmRequestDto:
    def __init__(self,
                 device_requests: List[DeviceRequestDto],
                 companion_id: Optional[str] = None,
                 ):
        self.device_requests: List[DeviceRequestDto] = device_requests
        # Identifies the printer (this companion instance) so the backend can count distinct printers
        self.companion_id: Optional[str] = companion_id

    def toJSON(self) -> Dict[str, Any]:
        dtos = []
        for n in self.device_requests:
            dtos.append(n.toJSON())

        json: Dict[str, Any] = {
            "version": 1,
            "deviceRequests": dtos,
        }
        if self.companion_id is not None:
            json["companionId"] = self.companion_id
        return json
    
    def __str__(self):
        return '%s(%s)' % (
            type(self).__name__,
            ', '.join('%s=%s' % item for item in vars(self).items())
        )