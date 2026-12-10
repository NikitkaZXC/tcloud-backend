from starlette.types import ASGIApp, Receive, Scope, Send

from src.infrastructure.integrations import Origin, origin

PREFIXES = (
    ("/api/public/", Origin.SHARE),
    ("/dav/", Origin.WEBDAV),
    ("/api/", Origin.API),
)


def path_origin(path: str) -> Origin:
    return next(
        (value for prefix, value in PREFIXES if path.startswith(prefix)), Origin.OTHER
    )


class TelegramOriginMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with origin(path_origin(scope["path"])):
            await self.app(scope, receive, send)
