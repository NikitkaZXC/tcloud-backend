from src.api.schemas.base import RequestBody
from src.application.schemas import GuardConfigServiceUpdate, GuardServiceRead


class TelegramGuardResponse(GuardServiceRead):
    pass


class TelegramGuardConfigUpdate(GuardConfigServiceUpdate, RequestBody):
    pass
