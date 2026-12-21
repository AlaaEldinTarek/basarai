from dataclasses import dataclass


@dataclass
class ProviderResult:
    image_bytes: bytes
    request_id: str | None


class ProviderError(Exception):
    def __init__(self, code: str, user_message: str, request_id: str | None = None):
        super().__init__(user_message)
        self.code = code
        self.request_id = request_id
        self.user_message = user_message
