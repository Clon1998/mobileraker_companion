from typing import Any, List, Optional


class CompanionResponseDto:
    """
    Response of the mobileraker backend to a /companion/v2/update request.

    Only the fields the companion acts on are parsed. `unregistered_tokens` lists FCM tokens Firebase reported as
    permanently undeliverable (UNREGISTERED or SENDER_ID_MISMATCH); older backends do not send it.
    """

    def __init__(self,
                 success_count: Optional[int] = None,
                 failure_count: Optional[int] = None,
                 unregistered_tokens: Optional[List[str]] = None,
                 ):
        self.success_count: Optional[int] = success_count
        self.failure_count: Optional[int] = failure_count
        self.unregistered_tokens: List[str] = unregistered_tokens or []

    @staticmethod
    def fromJSON(json: Any) -> 'CompanionResponseDto':
        """Parses the backend's JSON body. Anything unexpected yields an empty response instead of raising."""
        if not isinstance(json, dict):
            return CompanionResponseDto()

        raw_tokens = json.get('unregisteredTokens')
        tokens = [t for t in raw_tokens if isinstance(t, str) and t] if isinstance(raw_tokens, list) else []

        success_count = json.get('successCount')
        failure_count = json.get('failureCount')
        return CompanionResponseDto(
            success_count=success_count if isinstance(success_count, int) else None,
            failure_count=failure_count if isinstance(failure_count, int) else None,
            unregistered_tokens=tokens,
        )

    def __str__(self):
        return '%s(success_count=%s, failure_count=%s, unregistered_tokens=%i)' % (
            type(self).__name__, self.success_count, self.failure_count, len(self.unregistered_tokens))
