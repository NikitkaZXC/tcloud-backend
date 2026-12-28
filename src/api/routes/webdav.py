import asyncio
import base64
import binascii
import hashlib
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID
from xml.etree import ElementTree as ET

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from loguru import logger

from src.api.dependencies import (
    RateLimiter,
    client_ip,
    get_actor,
    get_rate_limiter,
    rate_limit_by_user,
)
from src.api.exception.handlers import error_response
from src.api.routes.file import DOWNLOAD_CACHE, requested_range, stream_file
from src.api.schemas import DrivePasswordResponse, DriveResponse
from src.application.exception import (
    ForbiddenError,
    LengthRequiredError,
    StoredFileNotFoundError,
    WebdavAuthError,
    WebdavBadRequestError,
    WebdavDisabledError,
    WebdavOtherDriveError,
    WebdavPendingError,
)
from src.application.factory import get_runtime, get_service_file, get_service_webdav
from src.application.schemas import Actor
from src.application.services import FileService, WebdavService
from src.application.services.share import relative
from src.application.services.webdav import (
    DAV_PREFIX,
    LOCK_MAX,
    PENDING_RETRY,
    Drive,
    Entry,
    junk,
)
from src.config import settings
from src.infrastructure.background import AppRuntime
from src.utilities.parsers import parse_range

DAV = "DAV:"
METHODS = [
    "OPTIONS",
    "GET",
    "HEAD",
    "PUT",
    "DELETE",
    "PROPFIND",
    "PROPPATCH",
    "MKCOL",
    "MOVE",
    "COPY",
    "LOCK",
    "UNLOCK",
]
ALLOW = ", ".join(METHODS)
CHALLENGE = 'Basic realm="tcloud", charset="UTF-8"'
XML_TYPE = 'application/xml; charset="utf-8"'
READ_CHUNK = 256 * 1024
TOKEN = re.compile(r"<(opaquelocktoken:[^>]+)>")
SECONDS = re.compile(r"Second-(\d{1,10})", re.IGNORECASE)
UNSAFE_XML = ("<!doctype", "<!entity")
PROBES = {"GET", "HEAD", "PROPFIND", "PROPPATCH"}

ET.register_namespace("D", DAV)


async def webdav_enabled(
    service: WebdavService = Depends(get_service_webdav),
) -> None:
    await service.check_enabled()


async def dav_enabled(service: WebdavService = Depends(get_service_webdav)) -> None:
    try:
        await service.check_enabled()
    except WebdavDisabledError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND) from error


router = APIRouter(
    prefix="/webdav", tags=["WebDAV"], dependencies=[Depends(webdav_enabled)]
)
dav_router = APIRouter(
    prefix=DAV_PREFIX, include_in_schema=False, dependencies=[Depends(dav_enabled)]
)


def tag(name: str) -> str:
    return f"{{{DAV}}}{name}"


def parse_xml(body: bytes) -> ET.Element | None:
    if not body.strip():
        return None
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise WebdavBadRequestError("the XML body must be UTF-8") from error
    if "\0" in text:
        raise WebdavBadRequestError("the XML body must be UTF-8")
    if any(marker in text.lower() for marker in UNSAFE_XML):
        raise WebdavBadRequestError("DTDs and entities are not accepted")
    try:
        return ET.fromstring(text)
    except ET.ParseError as error:
        raise WebdavBadRequestError("the XML body is malformed") from error


def xml_response(root: ET.Element, code: int, headers: dict | None = None) -> Response:
    return Response(
        ET.tostring(root, encoding="utf-8", xml_declaration=True),
        status_code=code,
        media_type=XML_TYPE,
        headers=headers,
    )


def http_date(value: datetime) -> str:
    return format_datetime(value.astimezone(UTC), usegmt=True)


def href(name: str, path: str, folder: bool) -> str:
    tail = quote(path) + ("/" if folder and path else "")
    return f"{DAV_PREFIX}/{quote(name, safe='')}/{tail}"


def lock_entry() -> ET.Element:
    entry = ET.Element(tag("lockentry"))
    ET.SubElement(ET.SubElement(entry, tag("lockscope")), tag("exclusive"))
    ET.SubElement(ET.SubElement(entry, tag("locktype")), tag("write"))
    return entry


def properties(name: str, entry: Entry) -> dict[str, Callable[[ET.Element], None]]:
    def text(value: str) -> Callable[[ET.Element], None]:
        def fill(element: ET.Element) -> None:
            element.text = value

        return fill

    def resourcetype(element: ET.Element) -> None:
        if entry.folder:
            ET.SubElement(element, tag("collection"))

    values = {
        "displayname": text(entry.name or name),
        "resourcetype": resourcetype,
        "getlastmodified": text(http_date(entry.modified)),
        "creationdate": text(
            entry.created.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        ),
        "supportedlock": lambda element: element.append(lock_entry()),
        "lockdiscovery": lambda element: None,
    }
    if not entry.folder:
        values |= {
            "getcontentlength": text(str(entry.size)),
            "getcontenttype": text(entry.mime),
            "getetag": text(entry.etag),
        }
    return values


def propstat(parent: ET.Element, code: str) -> ET.Element:
    stat = ET.SubElement(parent, tag("propstat"))
    prop = ET.SubElement(stat, tag("prop"))
    ET.SubElement(stat, tag("status")).text = f"HTTP/1.1 {code}"
    return prop


def response_element(name: str, entry: Entry, wanted: list[str] | None) -> ET.Element:
    response = ET.Element(tag("response"))
    ET.SubElement(response, tag("href")).text = href(name, entry.path, entry.folder)
    values = properties(name, entry)
    names = wanted if wanted is not None else [tag(key) for key in values]
    found = [
        item for item in names if item.startswith(f"{{{DAV}}}") and item[6:] in values
    ]
    missing = [item for item in names if item not in found]
    if found or not missing:
        prop = propstat(response, "200 OK")
        for item in found:
            values[item[6:]](ET.SubElement(prop, item))
    if missing:
        prop = propstat(response, "404 Not Found")
        for item in missing:
            ET.SubElement(prop, item)
    return response


def requested(body: bytes) -> list[str] | None:
    root = parse_xml(body)
    if root is None:
        return None
    if root.tag != tag("propfind"):
        raise WebdavBadRequestError("expected a DAV:propfind body")
    prop = root.find(tag("prop"))
    return None if prop is None else [child.tag for child in prop]


def basic(header: str | None) -> tuple[str, str] | None:
    scheme, _, value = (header or "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode()
    except binascii.Error, UnicodeDecodeError:
        return "", ""
    login, separator, password = decoded.partition(":")
    return (login, password) if separator else ("", "")


def unauthorized() -> Response:
    response = error_response(
        401, {"code": "dav_unauthorized", "message": "sign in with the drive password"}
    )
    response.headers["WWW-Authenticate"] = CHALLENGE
    return response


def options() -> Response:
    return Response(
        status_code=status.HTTP_200_OK,
        headers={
            "DAV": "1, 2",
            "Allow": ALLOW,
            "MS-Author-Via": "DAV",
            "Content-Length": "0",
        },
    )


async def authorize(
    request: Request, name: str, service: WebdavService, limiter: RateLimiter
) -> Drive | Response:
    credentials = basic(request.headers.get("authorization"))
    if credentials is None:
        return unauthorized()
    login, password = credentials
    digest = hashlib.sha256(login.lower().encode()).hexdigest()
    by_ip, by_login = (
        f"dav_auth_fail:ip:{client_ip(request)}",
        f"dav_auth_fail:login:{digest}",
    )
    await limiter.wait(by_ip, by_login)
    try:
        return await service.authenticate(name, login, password)
    except WebdavAuthError:
        logger.warning("WebDAV sign in failed: login sha256:{}", digest[:12])
        await limiter.back_off(
            settings.rate_limit.DAV_AUTH_FREE,
            {
                by_ip: settings.rate_limit.DAV_AUTH_IP_MAX_DELAY,
                by_login: settings.rate_limit.DAV_AUTH_LOGIN_MAX_DELAY,
            },
        )
        return unauthorized()


@dataclass
class Call:
    request: Request
    name: str
    path: str
    drive: Drive
    service: WebdavService
    files: FileService
    runtime: AppRuntime

    @property
    def if_header(self) -> str | None:
        return self.request.headers.get("if")

    async def entry(self) -> Entry:
        entry = await self.service.resolve(self.drive, self.path)
        if entry is None:
            raise StoredFileNotFoundError("not found")
        return entry


async def propfind(call: Call) -> Response:
    wanted = requested(await call.request.body())
    entry = await call.entry()
    entries = [entry]
    if entry.folder and call.request.headers.get("depth", "infinity") != "0":
        entries += await call.service.children(call.drive, entry)
    root = ET.Element(tag("multistatus"))
    for item in entries:
        root.append(response_element(call.name, item, wanted))
    return xml_response(root, status.HTTP_207_MULTI_STATUS)


async def proppatch(call: Call) -> Response:
    body = parse_xml(await call.request.body())
    entry = await call.entry()
    if body is None or body.tag != tag("propertyupdate"):
        raise WebdavBadRequestError("expected a DAV:propertyupdate body")
    names = [
        item.tag
        for action in body
        for prop in action.findall(tag("prop"))
        for item in prop
    ]
    root = ET.Element(tag("multistatus"))
    response = ET.SubElement(root, tag("response"))
    ET.SubElement(response, tag("href")).text = href(
        call.name, entry.path, entry.folder
    )
    prop = propstat(response, "200 OK")
    for item in names:
        ET.SubElement(prop, item)
    return xml_response(root, status.HTTP_207_MULTI_STATUS)


def file_headers(entry: Entry) -> dict[str, str]:
    return {
        "Accept-Ranges": "bytes",
        "ETag": entry.etag,
        "Last-Modified": http_date(entry.modified),
        "Cache-Control": DOWNLOAD_CACHE,
        "Content-Security-Policy": "sandbox",
    }


async def local_body(handle: BinaryIO, start: int, end: int) -> AsyncIterator[bytes]:
    try:
        await asyncio.to_thread(handle.seek, start)
        left = end - start + 1
        while left > 0:
            chunk = await asyncio.to_thread(handle.read, min(READ_CHUNK, left))
            if not chunk:
                break
            left -= len(chunk)
            yield chunk
    finally:
        handle.close()


def open_local(source: Path) -> BinaryIO | None:
    try:
        return source.open("rb")
    except OSError:
        return None


async def local_file(
    call: Call, entry: Entry, handle: BinaryIO, head: bool
) -> Response:
    headers = file_headers(entry)
    size, ranged = entry.size, call.request.headers.get("range")
    start, end = parse_range(ranged, size) if ranged else (0, size - 1)
    headers["Content-Length"] = str(end - start + 1)
    if ranged:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    code = status.HTTP_206_PARTIAL_CONTENT if ranged else status.HTTP_200_OK
    if head:
        handle.close()
        return Response(status_code=code, headers=headers)
    return StreamingResponse(
        local_body(handle, start, end),
        status_code=code,
        media_type="application/octet-stream",
        headers=headers,
    )


async def get(call: Call, head: bool = False) -> Response:
    entry = await call.entry()
    if entry.folder:
        return Response(b"", media_type="text/plain")
    if entry.pending:
        source = await call.service.pending_body(call.drive, entry)
        handle = await asyncio.to_thread(open_local, source) if source else None
        if handle:
            return await local_file(call, entry, handle, head)
        if not entry.pending.get("task"):
            return Response(
                status_code=status.HTTP_200_OK,
                headers={**file_headers(entry), "Content-Length": "0"},
            )
        if entry.file is None:
            raise WebdavPendingError(
                "the file is still being uploaded to Telegram, retry later",
                retry_after=PENDING_RETRY,
            )
        entry = Entry(
            path=entry.path,
            folder=False,
            created=entry.created,
            modified=entry.file.updated_at,
            size=entry.file.size,
            file=entry.file,
        )
    file = entry.file
    if head:
        return Response(
            status_code=status.HTTP_200_OK,
            headers={**file_headers(entry), "Content-Length": str(file.size)},
            media_type="application/octet-stream",
        )
    headers = call.request.headers
    file, chat_id, media = await call.files.open_download(
        call.drive.actor, file.id, headers.get("if-none-match")
    )
    if media is None:
        return Response(
            status_code=status.HTTP_304_NOT_MODIFIED, headers=file_headers(entry)
        )
    start, end, ranged = requested_range(
        file, headers.get("range"), headers.get("if-range")
    )
    response = stream_file(
        call.files,
        call.runtime,
        file,
        chat_id,
        media,
        start,
        end,
        ranged,
        DOWNLOAD_CACHE,
    )
    response.headers["Last-Modified"] = http_date(file.updated_at)
    return response


async def head(call: Call) -> Response:
    return await get(call, head=True)


async def drain(request: Request) -> None:
    async for _ in request.stream():
        pass


async def put(call: Call) -> Response:
    request = call.request
    if junk(call.path):
        await drain(request)
        return Response(status_code=status.HTTP_201_CREATED)
    if request.headers.get("content-range"):
        raise WebdavBadRequestError("partial PUT with Content-Range is not supported")
    length = request.headers.get("content-length") or request.headers.get(
        "x-expected-entity-length"
    )
    if not (length and length.isascii() and length.isdigit()):
        raise LengthRequiredError(
            "Content-Length or X-Expected-Entity-Length is required"
        )
    await call.service.check_unlocked(call.drive, call.if_header, call.path)
    created = await call.service.put(
        call.drive, call.path, int(length), request.stream()
    )
    return Response(
        status_code=status.HTTP_201_CREATED if created else status.HTTP_204_NO_CONTENT
    )


async def mkcol(call: Call) -> Response:
    if await call.request.body():
        return Response(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE)
    if junk(call.path):
        return Response(status_code=status.HTTP_201_CREATED)
    await call.service.check_unlocked(call.drive, call.if_header, call.path)
    await call.service.mkcol(call.drive, call.path)
    return Response(status_code=status.HTTP_201_CREATED)


async def delete(call: Call) -> Response:
    if junk(call.path):
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    await call.service.check_unlocked(call.drive, call.if_header, call.path)
    await call.service.delete(call.drive, call.path)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def destination(call: Call) -> str:
    raw = call.request.headers.get("destination")
    if not raw:
        raise WebdavBadRequestError("the Destination header is required")
    prefix = f"{DAV_PREFIX}/{call.name}/"
    target = unquote(urlsplit(raw).path)
    if not (target + "/").startswith(prefix):
        raise WebdavOtherDriveError("the destination is on another drive")
    return relative(target[len(prefix) :].strip("/"))


async def move(call: Call) -> Response:
    target = destination(call)
    overwrite = call.request.headers.get("overwrite", "T").upper() != "F"
    await call.service.check_unlocked(call.drive, call.if_header, call.path, target)
    created = await call.service.move(call.drive, call.path, target, overwrite)
    return Response(
        status_code=status.HTTP_201_CREATED if created else status.HTTP_204_NO_CONTENT
    )


async def copy(call: Call) -> Response:
    return Response(status_code=status.HTTP_501_NOT_IMPLEMENTED)


def timeout_of(header: str | None) -> int:
    found = SECONDS.search(header or "")
    return max(1, int(found.group(1))) if found else LOCK_MAX


def discovery(call: Call, lock: dict) -> ET.Element:
    root = ET.Element(tag("prop"))
    active = ET.SubElement(ET.SubElement(root, tag("lockdiscovery")), tag("activelock"))
    ET.SubElement(ET.SubElement(active, tag("locktype")), tag("write"))
    ET.SubElement(ET.SubElement(active, tag("lockscope")), tag("exclusive"))
    ET.SubElement(active, tag("depth")).text = lock["depth"]
    if lock["owner"]:
        ET.SubElement(active, tag("owner")).text = lock["owner"]
    ET.SubElement(active, tag("timeout")).text = f"Second-{lock['timeout']}"
    token = ET.SubElement(active, tag("locktoken"))
    ET.SubElement(token, tag("href")).text = lock["token"]
    root_href = ET.SubElement(active, tag("lockroot"))
    ET.SubElement(root_href, tag("href")).text = href(call.name, call.path, False)
    return root


async def lock(call: Call) -> Response:
    headers = call.request.headers
    body = parse_xml(await call.request.body())
    timeout = timeout_of(headers.get("timeout"))
    if body is None:
        found = TOKEN.search(call.if_header or "")
        if not found:
            raise WebdavBadRequestError("a lock refresh needs the token in If")
        refreshed = await call.service.refresh_lock(
            call.drive, call.path, found.group(1), timeout
        )
        return xml_response(discovery(call, refreshed), status.HTTP_200_OK)
    if body.tag != tag("lockinfo"):
        raise WebdavBadRequestError("expected a DAV:lockinfo body")
    owner = body.find(tag("owner"))
    taken, created = await call.service.lock(
        call.drive,
        call.path,
        "".join(owner.itertext()).strip() if owner is not None else "",
        "0" if headers.get("depth") == "0" else "infinity",
        timeout,
    )
    return xml_response(
        discovery(call, taken),
        status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        {"Lock-Token": f"<{taken['token']}>"},
    )


async def unlock(call: Call) -> Response:
    token = call.request.headers.get("lock-token", "").strip().strip("<>")
    if not token:
        raise WebdavBadRequestError("the Lock-Token header is required")
    await call.service.unlock(call.drive, call.path, token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


HANDLERS: dict[str, Callable[[Call], Awaitable[Response]]] = {
    "PROPFIND": propfind,
    "PROPPATCH": proppatch,
    "GET": get,
    "HEAD": head,
    "PUT": put,
    "MKCOL": mkcol,
    "DELETE": delete,
    "MOVE": move,
    "COPY": copy,
    "LOCK": lock,
    "UNLOCK": unlock,
}


@dav_router.api_route("", methods=METHODS)
@dav_router.api_route("/", methods=METHODS)
async def dav_root(request: Request) -> Response:
    if request.method == "OPTIONS":
        return options()
    return Response(status_code=status.HTTP_404_NOT_FOUND)


@dav_router.api_route("/{name}", methods=METHODS)
@dav_router.api_route("/{name}/{path:path}", methods=METHODS)
async def dav(
    request: Request,
    name: str,
    path: str = "",
    service: WebdavService = Depends(get_service_webdav),
    files: FileService = Depends(get_service_file),
    limiter: RateLimiter = Depends(get_rate_limiter),
    runtime: AppRuntime = Depends(get_runtime),
) -> Response:
    if request.method == "OPTIONS":
        return options()
    if (
        settings.jwt.SECURE
        and settings.app.WEBDAV_REQUIRE_HTTPS
        and request.url.scheme != "https"
    ):
        raise ForbiddenError("WebDAV drives work only over HTTPS")
    drive = await authorize(request, name, service, limiter)
    if isinstance(drive, Response):
        return drive
    await limiter.hit(
        "dav", f"user:{drive.actor.user_id}", settings.rate_limit.DAV_USER
    )
    if request.method in PROBES and junk(path):
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    call = Call(
        request=request,
        name=name,
        path=relative(path.strip("/")),
        drive=drive,
        service=service,
        files=files,
        runtime=runtime,
    )
    return await HANDLERS[request.method](call)


password_limit = rate_limit_by_user(
    "dav_password", settings.rate_limit.DAV_PASSWORD_USER
)


@router.get(
    path="/drives",
    name="webdav:drives",
    summary="WebDAV drives of the storages you can open: URL, login and whether a password exists",
    status_code=status.HTTP_200_OK,
)
async def get_drives(
    actor: Actor = Depends(get_actor),
    service: WebdavService = Depends(get_service_webdav),
) -> list[DriveResponse]:
    return await service.drives(actor)


@router.get(
    path="/drives/{storage_id}/password",
    dependencies=[Depends(password_limit)],
    name="webdav:password",
    summary="Your WebDAV password for a storage (created on first request)",
    status_code=status.HTTP_200_OK,
)
async def get_drive_password(
    storage_id: UUID,
    actor: Actor = Depends(get_actor),
    service: WebdavService = Depends(get_service_webdav),
) -> DrivePasswordResponse:
    return await service.password(actor, storage_id)


@router.post(
    path="/drives/{storage_id}/password",
    dependencies=[Depends(password_limit)],
    name="webdav:regenerate",
    summary="Replace your WebDAV password for a storage; the old one stops working",
    status_code=status.HTTP_200_OK,
)
async def regenerate_drive_password(
    storage_id: UUID,
    actor: Actor = Depends(get_actor),
    service: WebdavService = Depends(get_service_webdav),
) -> DrivePasswordResponse:
    return await service.password(actor, storage_id, regenerate=True)
