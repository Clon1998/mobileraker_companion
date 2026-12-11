
from ctypes import cast
from datetime import datetime
from typing import Any, Dict, Optional


# "client": {
#     "lastSeen": "2023-05-15T20:19:33.631285",
#     "version": "v0.3.0-3-g00502b8",
#     "companionId": "0b6f1c9e-4c1e-4a43-9a1f-2f7f6f0f7a52",
#     "features": ["liveActivityRemoteStart"]
# },

# What the app can rely on. The version does not tell: it is a git description, or unknown if installed without git
FEATURES = ['liveActivityRemoteStart']


class CompanionMetaDataDto:
    def __init__(self,
                 last_seen: datetime = datetime.now(),
                 version: str = '',
                 companion_id: Optional[str] = None,
                 ):
        self.last_seen: datetime = last_seen
        self.version: str = version
        # Random, generated once per printer; lets the backend count distinct printers. Not linked to any person.
        self.companion_id: Optional[str] = companion_id

    @staticmethod
    def fromJSON(json: Dict[str, Any]) -> 'CompanionMetaDataDto':
        metaData = CompanionMetaDataDto()

        metaData.last_seen = json['lastSeen'] if 'lastSeen' in json else datetime.now(
        )
        metaData.version = json['version'] if 'version' in json else ''
        metaData.companion_id = json.get('companionId')

        return metaData

    def toJSON(self) -> Dict[str, Any]:
        json: Dict[str, Any] = {
            "lastSeen": self.last_seen.isoformat(),
            "version": self.version,
            "features": FEATURES,
        }
        if self.companion_id is not None:
            json["companionId"] = self.companion_id
        return json

    def __str__(self):
        return '%s(%s)' % (
            type(self).__name__,
            ', '.join('%s=%s' % item for item in vars(self).items())
        )
