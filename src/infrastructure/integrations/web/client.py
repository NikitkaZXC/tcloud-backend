import asyncio
import ipaddress
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from src.infrastructure.integrations.web.exception import (
    DownloadFailedError,
    DownloadSizeMismatchError,
    DownloadTooLargeError,
    UnsafeUrlError,
)

CHUNK = 1024 * 1024
MAX_REDIRECTS = 5
HTTP_TIMEOUT = httpx.Timeout(30.0, read=60.0)
EMBEDDED_V4 = tuple(
    ipaddress.ip_network(net) for net in ("::/96", "64:ff9b::/96", "64:ff9b:1::/48")
)


def ip_allowed(ip: str) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    elif address.version == 6 and any(address in net for net in EMBEDDED_V4):
        address = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return (
        address.is_global
        and not address.is_multicast
        and not getattr(address, "is_site_local", False)
    )


def check_scheme(url: str) -> httpx.URL:
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        raise UnsafeUrlError("invalid url") from None
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise UnsafeUrlError("only http(s) urls are allowed")
    if parsed.port is not None and parsed.port not in (80, 443) and parsed.port < 1024:
        raise UnsafeUrlError("only ports 80, 443 and 1024 and above are allowed")
    return parsed


def check_webhook(url: str) -> None:
    host = check_scheme(url).host
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return
    if not ip_allowed(host):
        raise UnsafeUrlError("url points to a private or reserved address")


async def resolve(host: str, port: int) -> str:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
    except socket.gaierror, UnicodeError:
        raise UnsafeUrlError(f"cannot resolve {host}") from None
    ips = [info[4][0] for info in infos]
    if not ips or not all(ip_allowed(ip) for ip in ips):
        raise UnsafeUrlError("url points to a private or reserved address")
    return ips[0]


@asynccontextmanager
async def open_url(
    url: str,
    method: str = "GET",
    headers: dict | None = None,
    content: bytes | None = None,
) -> AsyncIterator[httpx.Response]:
    async with httpx.AsyncClient(
        timeout=HTTP_TIMEOUT, follow_redirects=False, trust_env=False
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            parsed = check_scheme(url)
            host = parsed.raw_host.decode("ascii")
            ip = await resolve(
                host, parsed.port or (443 if parsed.scheme == "https" else 80)
            )
            request = client.build_request(
                method,
                parsed.copy_with(host=ip),
                content=content,
                headers={**(headers or {}), "Host": parsed.netloc.decode("ascii")},
                extensions={"sni_hostname": host},
            )
            response = await client.send(request, stream=True)
            if not response.has_redirect_location:
                break
            await response.aclose()
            url = str(parsed.join(response.headers["location"]))
        else:
            raise UnsafeUrlError("too many redirects")
        try:
            yield response
        finally:
            await response.aclose()


async def download(
    url: str,
    target: Path,
    limit: int,
    progress: Callable[[int, int | None], None],
    expected: int | None = None,
) -> None:
    try:
        async with open_url(url, headers={"Accept-Encoding": "identity"}) as response:
            if response.status_code != 200:
                raise DownloadFailedError(
                    f"remote server answered {response.status_code}"
                )
            encoding = response.headers.get("content-encoding", "").strip().lower()
            if encoding not in ("", "identity"):
                raise DownloadFailedError(
                    f"remote server sent a compressed body ({encoding}), only identity is accepted"
                )
            try:
                total = int(response.headers.get("content-length", "")) or None
            except ValueError:
                total = None
            if expected and total and total != expected:
                raise DownloadSizeMismatchError(
                    f"declared {expected} bytes, remote file is {total}"
                )
            if expected:
                limit = min(limit, expected)
            if total and total > limit:
                raise DownloadTooLargeError(
                    f"file is {total} bytes, limit is {limit}", limit=limit
                )
            done = 0
            with open(target, "wb") as file:
                async for chunk in response.aiter_bytes(CHUNK):
                    done += len(chunk)
                    if done > limit:
                        raise DownloadTooLargeError(
                            f"file is larger than {limit} bytes", limit=limit
                        )
                    file.write(chunk)
                    progress(done, total)
            if expected and done != expected:
                raise DownloadSizeMismatchError(
                    f"declared {expected} bytes, received {done}"
                )
    except (httpx.HTTPError, httpx.InvalidURL) as error:
        raise DownloadFailedError(
            f"request to the remote server failed ({type(error).__name__})"
        ) from None
