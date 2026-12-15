"""Core async functions."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import hashlib
import importlib.util
import itertools
import json
import logging
import math
import os
import random
import re
import secrets
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import partial
from inspect import signature
from pathlib import Path
from threading import Event, Lock, Thread
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Protocol,
    TypeVar,
    cast,
    overload,
)

import aiofiles
import aiofiles.os
import aiofiles.ospath
from aiohttp import (
    ClientConnectionError,
    ClientError,
    ClientPayloadError,
    ClientResponseError,
    ClientSession,
    ClientSSLError,
    ClientTimeout,
    ServerFingerprintMismatch,
    TCPConnector,
)
from multidict import CIMultiDict, MultiDict
from yarl import URL

from tiny_retriever.exceptions import InputTypeError, InputValueError, ServiceError

HAS_MSGSPEC = importlib.util.find_spec("msgspec") is not None
_logger = logging.getLogger(__name__)


def _json_serialize(obj: Any) -> str:
    """Serialize an object to a JSON string, using msgspec when available.

    Whatever msgspec cannot encode, such as a ``str`` subclass or a ``None``
    key, goes to ``json.dumps``.
    """
    if HAS_MSGSPEC:
        import msgspec

        with contextlib.suppress(TypeError):
            return msgspec.json.encode(obj).decode()
    return json.dumps(obj)


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Generator
    from ssl import SSLContext

    from aiofiles.threadpool.binary import AsyncBufferedIOBase
    from aiohttp import ClientResponse
    from aiohttp.typedefs import StrOrURL

    ResponseT = TypeVar("ResponseT", str, bytes, dict[str, Any])
    ReturnType = Literal["text", "json", "binary"]
    RequestMethod = Literal["get", "post"]

__all__ = [
    "Response",
    "check_downloads",
    "download",
    "fetch",
    "fetch_response",
    "unique_filename",
]


@dataclass(frozen=True, slots=True)
class Response:
    """A parsed HTTP response with status, headers, and body exposed.

    Returned by :func:`fetch_response`. Unlike :func:`fetch`, this object
    carries the response **regardless of HTTP status** so the caller can
    distinguish 4xx, 429, and 5xx errors and inspect headers such as
    ``ETag``, ``Last-Modified``, or ``Retry-After``.

    Parameters
    ----------
    data : Any
        Parsed body (``str``, ``dict``, or ``bytes`` depending on the
        ``return_type`` argument). ``None`` when the body could not be
        parsed (typical for 204/304 responses or non-JSON 4xx pages).
    status : int
        HTTP status code from the final attempt.
    headers : multidict.CIMultiDict[str]
        Case-insensitive copy of the response headers.
    """

    data: Any
    status: int
    headers: CIMultiDict[str]


CHUNK_SIZE = 1024 * 1024  # Default chunk size (1 MB)
MAX_HOSTS = 4  # Maximum connections to a single host (rate-limited service)
TIMEOUT = 2 * 60  # Per-request timeout for in seconds (2 minutes)


def _env_setting(name: str, default: float, *, minimum: float, integer: bool = False) -> float:
    """Read a numeric setting from the environment, warning and using the default when unusable."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw) if integer else float(raw)
    except ValueError:
        value = math.nan
    # An int is finite however large, and math.isfinite would overflow converting it.
    if (isinstance(value, int) or math.isfinite(value)) and value >= minimum:
        return value
    kind = "an integer" if integer else "a finite number"
    _logger.warning(
        "Ignoring the %s environment variable (%r): expected %s >= %g; using %g.",
        name,
        raw,
        kind,
        minimum,
        default,
    )
    return default


# Attempts per request and the first backoff in seconds (doubling, capped at 30 s).
# The defaults retry for about 2 s, then report the transient failure so the
# caller can try again later.
MAX_RETRIES = int(_env_setting("MAX_RETRIES", 3, minimum=1, integer=True))
BACKOFF_FACTOR = _env_setting("BACKOFF_FACTOR", 0.5, minimum=0)
# Maximum number of concurrent requests in one call of fetch, download, or check_downloads
MAX_CONCURRENT_CALLS = int(_env_setting("MAX_CONCURRENT_CALLS", 10, minimum=1, integer=True))


# Errors of a request. Local file errors, marked by _local_file_ops, raise as they are.
_HANDLED_EXCEPTIONS = (ClientError, asyncio.TimeoutError, ValueError)


class _LocalFileError(Exception):
    """Carry an error of a local file operation past the request error handling."""

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.error = error


@contextlib.contextmanager
def _local_file_ops() -> Generator[None]:
    """Mark the errors raised inside as local, such as a TimeoutError of a network drive."""
    try:
        yield
    except Exception as ex:
        raise _LocalFileError(ex) from ex


def _is_transient(exc: Exception) -> bool:
    """Check if a failure is likely temporary, so trying again later may work."""
    if isinstance(exc, ClientResponseError):
        return exc.status == 429 or exc.status >= 500
    if isinstance(exc, (ClientSSLError, ServerFingerprintMismatch)):
        return False
    return isinstance(exc, (ClientConnectionError, ClientPayloadError, asyncio.TimeoutError))


def _is_retryable(exc: Exception, method: RequestMethod = "get") -> bool:
    """Check if a failure is worth retrying now.

    Timeouts are not, since each attempt already waited the full timeout. Nor is
    a POST's server error, since the server may have acted on the request.
    """
    if method == "post" and isinstance(exc, ClientResponseError) and exc.status >= 500:
        return False
    timed_out = isinstance(exc, asyncio.TimeoutError) or isinstance(
        exc.__cause__, asyncio.TimeoutError
    )
    return _is_transient(exc) and not timed_out


def _is_retryable_status(status: int, method: RequestMethod = "get") -> bool:
    """Status-code variant of :func:`_is_retryable` for use without an exception."""
    return status == 429 or (status >= 500 and method != "post")


def _retry_after_seconds(
    *,
    exc: Exception | None = None,
    headers: Mapping[str, str] | None = None,
) -> float | None:
    """Extract a ``Retry-After`` value (in seconds) from headers or an exception.

    The header may be either an integer number of seconds or an HTTP-date
    per RFC 7231. Returns ``None`` when neither source carries the header
    or the value cannot be parsed.
    """
    raw: str | None = None
    if headers is not None:
        raw = headers.get("Retry-After")
    if raw is None and exc is not None:
        exc_headers = getattr(exc, "headers", None)
        if exc_headers is not None:
            raw = exc_headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    return max((target - datetime.now(UTC)).total_seconds(), 0.0)


async def _backoff_sleep(
    attempt: int,
    factor: float = BACKOFF_FACTOR,
    maximum: float = 30.0,
    *,
    exc: Exception | None = None,
    headers: Mapping[str, str] | None = None,
) -> None:
    """Sleep before retrying.

    When the server provides a ``Retry-After`` header (via ``exc`` or
    ``headers``), honor it verbatim — no jitter, no cap. Otherwise, sleep
    with exponential backoff plus jitter, capped at ``maximum`` seconds.
    """
    retry_after = _retry_after_seconds(exc=exc, headers=headers)
    if retry_after is not None:
        await asyncio.sleep(retry_after)
        return
    timeout = min(factor * (2.0**attempt), maximum)
    timeout += random.uniform(0, timeout * 0.5)  # noqa: S311
    await asyncio.sleep(timeout)


def _service_error(error: Exception, url: StrOrURL, attempts: int, timeout: float) -> ServiceError:
    """Wrap a request's final error, saying so when the failure is transient."""
    if isinstance(error, asyncio.TimeoutError):
        msg = f"Timed out after {timeout:g} s" + (f" ({error})" if str(error) else "")
    else:
        msg = str(error)
    if _is_transient(error):
        failed = "1 attempt" if attempts == 1 else f"{attempts} attempts"
        msg += f"\nThe service has a temporary problem ({failed} failed); try again later."
    status = error.status if isinstance(error, ClientResponseError) else None
    return ServiceError(msg, str(url), status)


def _check_retries(retries: int) -> None:
    """Reject attempt counts below one, which would skip every request."""
    if retries < 1:
        msg = f"retries ({retries})"
        raise InputValueError(msg, ["an integer >= 1"])


# Uncompressed bodies, so Content-Length is the size of the file on disk.
_IDENTITY = {"Accept-Encoding": "identity"}
_EXCERPT_BYTES = 500


async def _check_status(response: ClientResponse) -> None:
    """Raise ``ClientResponseError`` for an HTTP error status, quoting the start of its body."""
    if response.ok:
        return
    message = response.reason or ""
    cause: Exception | None = None
    try:
        excerpt = (await response.content.read(_EXCERPT_BYTES)).decode(errors="replace").strip()
    except (TimeoutError, ClientError) as err:
        # The status is known, so a body that fails to arrive only loses the excerpt.
        excerpt, cause = "", err
    if excerpt:
        message += f": {excerpt}"
    raise ClientResponseError(
        response.request_info,
        response.history,
        status=response.status,
        message=message,
        headers=response.headers,
    ) from cause


async def _get_filesize_once(
    session: ClientSession,
    url: StrOrURL,
    timeout: ClientTimeout,
) -> int:
    """Single attempt to get remote file size from Content-Length header."""
    async with session.get(url, timeout=timeout, headers=_IDENTITY) as response:
        await _check_status(response)
        return int(response.headers.get("Content-Length", -1))


def _new_part(filepath: Path) -> Path:
    """Create an empty file next to ``filepath`` for one attempt to stream into."""
    while True:
        # Trimmed so the temporary name fits a 255-byte name limit.
        stem = filepath.name.encode()[:240].decode(errors="ignore")
        part = filepath.with_name(f"{stem}.{secrets.token_hex(4)}.part")
        try:
            # Mode 0o666 leaves the permissions of a new file to the umask, as open() does.
            os.close(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
        except FileExistsError:
            continue
        return part


async def _replace(part: Path, filepath: Path) -> None:
    """Move ``part`` over ``filepath``, retrying briefly while Windows holds the target."""
    for delay in (0.05, 0.1, 0.2, 0.4):
        try:
            await aiofiles.os.replace(part, filepath)
        except PermissionError:
            # Windows denies a replace while another replace or an open handle holds the target.
            if sys.platform != "win32":
                raise
            await asyncio.sleep(delay)
        else:
            return
    await aiofiles.os.replace(part, filepath)


async def _wait_out(task: asyncio.Future[Any]) -> bool:
    """Wait for ``task`` to finish even when cancelled meanwhile, and say whether it was."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError:
            cancelled = True
    return cancelled


async def _close_part(file: AsyncBufferedIOBase) -> None:
    """Close ``file``, finishing the close before a cancellation goes on."""
    closing = asyncio.ensure_future(file.close())
    if await _wait_out(closing):
        raise asyncio.CancelledError
    closing.result()


async def _open_part(part: Path) -> AsyncBufferedIOBase:
    """Open ``part`` to write in, finishing the open and closing it when cancelled.

    A handle left open would make removing ``part`` fail on Windows.
    """
    # No O_CREAT, so an open that outlives its cancellation cannot recreate the file.
    opening = asyncio.ensure_future(aiofiles.open(part, "r+b"))
    if await _wait_out(opening):
        if not opening.cancelled() and opening.exception() is None:
            await _close_part(opening.result())
        raise asyncio.CancelledError
    return opening.result()


async def _publish(part: Path, filepath: Path) -> None:
    """Move a complete ``part`` over ``filepath``."""
    # The replaced file's permissions carry over, so a private file stays private;
    # setuid, setgid, and sticky bits do not, since the new file has a new owner.
    with contextlib.suppress(FileNotFoundError):
        part.chmod((await aiofiles.os.stat(filepath)).st_mode & 0o777)  # noqa: ASYNC240
    await _replace(part, filepath)


async def _stream_file_once(
    session: ClientSession,
    url: StrOrURL,
    filepath: Path,
    chunk_size: int,
    timeout: ClientTimeout,
) -> None:
    """Single attempt to stream a response to a file.

    Validation strategy:
    - When ``Content-Length`` is provided by the server, the local file
      size is compared against it **both** before downloading (skip
      check) and after (integrity check).
    - Bytes written are tracked during streaming so the integrity check
      does not depend on filesystem flush timing.
    - When ``Content-Length`` is absent the download is accepted as-is
      because no server-side reference is available.
    - The body streams to a temporary file of this attempt alone, which
      replaces ``filepath`` only once complete, so a failed attempt leaves
      an existing file as it was and concurrent attempts never mix.
    """
    async with session.get(url, timeout=timeout, headers=_IDENTITY) as response:
        await _check_status(response)
        remote_size = int(response.headers.get("Content-Length", -1))
        with _local_file_ops():
            if remote_size > 0 and await aiofiles.ospath.exists(filepath):
                stat = await aiofiles.os.stat(filepath)
                if stat.st_size == remote_size:
                    return
            part = _new_part(filepath)

        try:
            written = 0
            with _local_file_ops():
                file = await _open_part(part)
            try:
                async for chunk in response.content.iter_chunked(chunk_size):
                    with _local_file_ops():
                        await file.write(chunk)
                    written += len(chunk)
            finally:
                with _local_file_ops():
                    await _close_part(file)
            if remote_size > 0 and written != remote_size:
                msg = f"Downloaded file size does not match expected size ({written} != {remote_size})"
                raise ValueError(msg)
            with _local_file_ops():
                await _publish(part, filepath)
        finally:
            # Synchronous, so a second cancellation cannot skip it.
            with _local_file_ops():
                part.unlink(missing_ok=True)


class _RangesRefused(Exception):
    """A server answered a range request with something other than that range."""


async def _probe_ranges_once(
    session: ClientSession,
    url: StrOrURL,
    timeout: ClientTimeout,
) -> tuple[int, str | None] | None:
    """Single attempt to get the first byte, returning the file size and its ETag.

    ``None`` means the file cannot be downloaded in ranges: the server
    ignored the range, gave no size, or encoded the body.
    """
    async with session.get(url, timeout=timeout, headers={**_IDENTITY, "Range": "bytes=0-0"}) as r:
        if r.status == 416:  # An empty file has no first byte.
            return None
        await _check_status(r)
        size = re.fullmatch(r"bytes 0-0/([0-9]+)", r.headers.get("Content-Range", ""))
        if (
            r.status != 206
            or size is None
            or r.headers.get("Content-Encoding", "identity") != "identity"
        ):
            return None
        return int(size[1]), r.headers.get("ETag")


async def _stream_range_once(
    session: ClientSession,
    url: StrOrURL,
    write_at: Callable[[int, bytes], Awaitable[None]],
    byte_range: tuple[int, int],
    *,
    size: int,
    etag: str | None,
    chunk_size: int,
    timeout: ClientTimeout,
) -> None:
    """Single attempt to write the inclusive ``byte_range`` of a file at its offset."""
    start, end = byte_range
    length = end - start + 1
    headers = {**_IDENTITY, "Range": f"bytes={start}-{end}"}
    if etag is not None and not etag.startswith("W/"):
        # A file that changed since the probe then comes back whole. If-Range takes only a strong ETag.
        headers["If-Range"] = etag
    async with session.get(url, timeout=timeout, headers=headers) as response:
        await _check_status(response)
        if (
            response.status != 206
            or response.headers.get("Content-Range") != f"bytes {start}-{end}/{size}"
            # A server that ignores If-Range, or a weak ETag, still names the version sent.
            or (etag is not None and response.headers.get("ETag") != etag)
        ):
            raise _RangesRefused
        written = 0
        async for chunk in response.content.iter_chunked(chunk_size):
            if written + len(chunk) > length:
                # Refused before the extra bytes reach the next range.
                msg = f"Downloaded range is longer than its {length} bytes"
                raise ValueError(msg)
            with _local_file_ops():
                await write_at(start + written, chunk)
            written += len(chunk)
    if written != length:
        msg = f"Downloaded range size does not match expected size ({written} != {length})"
        raise ValueError(msg)


class _ResponseHandler(Protocol):
    async def __call__(self, response: ClientResponse) -> ResponseT: ...


async def _make_request_once(
    session: ClientSession,
    method: RequestMethod,
    url: StrOrURL,
    response_handler: _ResponseHandler,
    timeout: float,
    **kwargs: Any,
) -> ResponseT:
    """Single attempt to make an HTTP request and process the response."""
    async with session.request(method, url, timeout=ClientTimeout(timeout), **kwargs) as response:
        await _check_status(response)
        return await response_handler(response)


class _AsyncLoopThread(Thread):
    _instance: _AsyncLoopThread | None = None
    _lock = Lock()
    _cleanup_registered = False

    def __init__(self) -> None:
        super().__init__(daemon=True)
        # A selector loop on Windows, made here so the process-wide policy stays as it is.
        self.loop = (
            asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        )
        self._running = Event()

    @classmethod
    def _cleanup(cls) -> None:
        """Safe cleanup method for atexit."""
        with cls._lock:
            instance = cls._instance
            if instance is not None:
                instance.stop()
                cls._instance = None

    @classmethod
    def get_instance(cls) -> _AsyncLoopThread:
        """Get or create the singleton instance of AsyncLoopThread."""
        if cls._instance is None or not cls._instance.is_alive():
            with cls._lock:
                # Check again in case another thread created instance
                if cls._instance is None or not cls._instance.is_alive():
                    instance = cls()
                    instance.start()
                    if not cls._cleanup_registered:
                        atexit.register(cls._cleanup)
                        cls._cleanup_registered = True
                    cls._instance = instance
        return cls._instance

    def run(self) -> None:
        """Run the event loop in this thread."""
        asyncio.set_event_loop(self.loop)
        self._running.set()
        try:
            self.loop.run_forever()
        finally:
            # Let whatever is still running clean up before the loop closes, as asyncio.run does.
            tasks = asyncio.all_tasks(self.loop)
            for task in tasks:
                task.cancel()
            if tasks:
                self.loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.close()
            self._running.clear()

    def stop(self) -> None:
        """Stop the event loop thread."""
        if self._running.is_set():
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.join()  # Wait for thread to finish


def _get_loop_handler() -> _AsyncLoopThread:
    """Get the global event loop thread handler, creating it if needed."""
    return _AsyncLoopThread.get_instance()


def _run_in_event_loop[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine in the dedicated asyncio event loop.

    If the caller is interrupted, such as by Ctrl-C, the coroutine is cancelled
    and gets up to 5 s to clean up, such as removing its temporary files.
    """
    finished = Event()

    async def run() -> tuple[T | None, Exception | None]:
        try:
            return await coro, None
        except Exception as ex:  # noqa: BLE001
            # Handed over as is: on Python 3.12 the future would raise a copy of a TimeoutError.
            return None, ex
        finally:
            finished.set()

    future = asyncio.run_coroutine_threadsafe(run(), _get_loop_handler().loop)
    try:
        result, error = future.result()
    except BaseException:
        future.cancel()
        finished.wait(5)
        raise
    if error is not None:
        raise error
    return cast("T", result)


async def _gather[T](aws: Iterable[Awaitable[T]]) -> list[T]:
    """Gather the results, cancelling and awaiting the rest once one fails.

    The rest then finish before their session closes.
    """
    tasks = [asyncio.ensure_future(aw) for aw in aws]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _host_slots(limit_per_host: int) -> defaultdict[str | None, asyncio.Semaphore]:
    """Create one semaphore per host, each allowing ``limit_per_host`` requests at a time.

    A limit of 0 means no per-host limit, as in aiohttp, so each host gets
    the session's total of ``MAX_CONCURRENT_CALLS``.
    """
    return defaultdict(partial(asyncio.Semaphore, limit_per_host or MAX_CONCURRENT_CALLS))


async def _with_retries[T](
    attempt: Callable[[], Awaitable[T]],
    url: StrOrURL,
    slots: defaultdict[str | None, asyncio.Semaphore],
    *,
    retries: int,
    timeout: float,
    raise_status: bool,
    method: RequestMethod = "get",
) -> T | None:
    """Run ``attempt`` up to ``retries`` times while it fails transiently.

    Each attempt waits for a free slot of its host first, so its timeout
    does not include the wait. The last failure raises ``ServiceError``,
    or is logged as a warning and returns ``None`` when ``raise_status``
    is False.
    """
    for n in range(retries):
        try:
            async with slots[URL(url).host]:
                return await attempt()
        except _LocalFileError as ex:
            raise ex.error from None
        except _HANDLED_EXCEPTIONS as ex:
            error = ex
        if n < retries - 1 and _is_retryable(error, method):
            await _backoff_sleep(n, exc=error)
            continue
        service_error = _service_error(error, url, n + 1, timeout)
        if raise_status:
            raise service_error from error
        _logger.warning("%s", service_error)
        return None
    return None


def _fallback_charset(_: ClientResponse, body: bytes) -> str:
    """Pick the charset of a text body that declares none: UTF-8 if it decodes, else latin1."""
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        return "latin1"
    return "utf-8"


def _client_session(limit_per_host: int, ssl: bool | SSLContext) -> ClientSession:
    """Create a session for one batch of requests."""
    connector = TCPConnector(limit_per_host=limit_per_host, limit=MAX_CONCURRENT_CALLS, ssl=ssl)
    session = ClientSession(
        connector=connector,
        loop=_get_loop_handler().loop,
        json_serialize=_json_serialize,
        trust_env=True,
        fallback_charset_resolver=_fallback_charset,
    )
    # aiohttp resends a GET whose connection drops before any response, doubling the
    # attempts counted here. aiohttp's own test client turns it off with this private switch.
    if hasattr(session, "_retry_connection"):
        session._retry_connection = False  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    return session


async def _filesize_session(
    urls: Sequence[StrOrURL],
    limit_per_host: int,
    timeout: float,
    ssl: bool | SSLContext,
    retries: int,
) -> list[int]:
    """Get remote file sizes concurrently, with -1 where the server gives no size."""
    client_timeout = ClientTimeout(
        total=timeout,  # total timeout
        connect=60,  # 60 seconds to establish connection
        sock_read=300,  # 5 minutes for socket read timeout
    )
    slots = _host_slots(limit_per_host)
    async with _client_session(limit_per_host, ssl) as session:
        sizes = await _gather(
            _with_retries(
                partial(_get_filesize_once, session, url, client_timeout),
                url,
                slots,
                retries=retries,
                timeout=timeout,
                raise_status=True,
            )
            for url in urls
        )
    return [-1 if size is None else size for size in sizes]


async def _download_ranges(
    session: ClientSession,
    url: StrOrURL,
    filepath: Path,
    *,
    parts: int,
    chunk_size: int,
    client_timeout: ClientTimeout,
    slots: defaultdict[str | None, asyncio.Semaphore],
    retries: int,
    timeout: float,
) -> bool:
    """Download a file as concurrent byte ranges into one temporary file, then publish it.

    Each range is retried on its own. Returns False, leaving nothing behind,
    when the server does not serve the file in ranges or the file is too
    small to split into ranges of at least ``chunk_size`` bytes.
    """
    probe = await _with_retries(
        partial(_probe_ranges_once, session, url, client_timeout),
        url,
        slots,
        retries=retries,
        timeout=timeout,
        raise_status=True,
    )
    if probe is None:
        return False
    size, etag = probe
    n = min(parts, size // chunk_size)
    if n < 2:
        return False
    if (
        await aiofiles.ospath.exists(filepath)
        and (await aiofiles.os.stat(filepath)).st_size == size
    ):
        return True
    part = _new_part(filepath)
    try:
        # One handle for all ranges, closed before the part file is checked or removed.
        file = await _open_part(part)
        lock = asyncio.Lock()

        async def write_at(offset: int, data: bytes) -> None:
            async with lock:
                await file.seek(offset)
                await file.write(data)

        bounds = [size * i // n for i in range(n + 1)]
        try:
            await _gather(
                _with_retries(
                    partial(
                        _stream_range_once,
                        session,
                        url,
                        write_at,
                        (start, stop - 1),
                        size=size,
                        etag=etag,
                        chunk_size=chunk_size,
                        timeout=client_timeout,
                    ),
                    url,
                    slots,
                    retries=retries,
                    timeout=timeout,
                    raise_status=True,
                )
                for start, stop in itertools.pairwise(bounds)
            )
        except _RangesRefused:
            return False
        finally:
            await _close_part(file)
        written = (await aiofiles.os.stat(part)).st_size
        if written != size:
            msg = f"Downloaded file size does not match expected size ({written} != {size})"
            raise ServiceError(msg, str(url))
        await _publish(part, filepath)
    finally:
        # Synchronous, so a second cancellation cannot skip it.
        part.unlink(missing_ok=True)
    return True


async def _download_file(
    session: ClientSession,
    url: StrOrURL,
    filepath: Path,
    *,
    parts: int,
    chunk_size: int,
    client_timeout: ClientTimeout,
    slots: defaultdict[str | None, asyncio.Semaphore],
    retries: int,
    timeout: float,
    raise_status: bool,
) -> None:
    """Download one file, in ``parts`` byte ranges when the server allows, else as one stream."""
    if parts > 1:
        try:
            if await _download_ranges(
                session,
                url,
                filepath,
                parts=parts,
                chunk_size=chunk_size,
                client_timeout=client_timeout,
                slots=slots,
                retries=retries,
                timeout=timeout,
            ):
                return
        except ServiceError as ex:
            if raise_status:
                raise
            _logger.warning("%s", ex)
            return
    await _with_retries(
        partial(_stream_file_once, session, url, filepath, chunk_size, client_timeout),
        url,
        slots,
        retries=retries,
        timeout=timeout,
        raise_status=raise_status,
    )


async def _download_session(
    urls: Sequence[StrOrURL],
    files: Sequence[Path],
    *,
    limit_per_host: int,
    timeout: float,
    ssl: bool | SSLContext,
    chunk_size: int,
    raise_status: bool,
    retries: int,
    parts: int,
) -> None:
    """Download files concurrently."""
    # No overall limit, so a large file that keeps arriving takes as long as it needs.
    client_timeout = ClientTimeout(connect=timeout, sock_read=timeout)
    slots = _host_slots(limit_per_host)
    async with _client_session(limit_per_host, ssl) as session:
        await _gather(
            _download_file(
                session,
                url,
                filepath,
                parts=parts,
                chunk_size=chunk_size,
                client_timeout=client_timeout,
                slots=slots,
                retries=retries,
                timeout=timeout,
                raise_status=raise_status,
            )
            for url, filepath in zip(urls, files, strict=True)
        )


def download(
    urls: StrOrURL | Sequence[StrOrURL],
    file_paths: Path | str | Sequence[Path | str],
    *,
    chunk_size: int = CHUNK_SIZE,
    limit_per_host: int = MAX_HOSTS,
    timeout: float = 600,
    ssl: bool | SSLContext = True,
    raise_status: bool = True,
    retries: int = MAX_RETRIES,
    parts: int = 1,
) -> None:
    """Download multiple files concurrently by streaming their content to disk.

    Each attempt streams to its own temporary ``<name>.<random>.part`` file
    next to the target, which replaces the target only once complete and
    keeps an existing target's permissions. A failed download leaves an
    existing file unchanged, and concurrent downloads to one path each
    publish a whole body, the last one to finish winning. With ``parts``
    above 1, the byte ranges of a file stream into one temporary file,
    which replaces the target once every range has arrived whole.

    Parameters
    ----------
    urls : list of str
        URLs to download.
    file_paths : list of pathlib.Path
        Paths to save the downloaded files.
    chunk_size : int, optional
        Size of the chunks to download, by default 1 MB.
    limit_per_host : int, optional
        Maximum number of concurrent connections per host, by default 4, or 0 for
        no per-host limit.
    timeout : float, optional
        Seconds to wait for a connection or for the next chunk of data, by
        default 10 minutes. A download that keeps receiving data has no
        overall time limit.
    ssl : bool or ssl.SSLContext, optional
        SSL configuration for the requests, by default True.
    raise_status : bool, optional
        Raise an exception if a request fails, by default True.
        Otherwise, the failure is logged as a warning and the function continues.
    retries : int, optional
        Number of attempts per request for transient errors, by default
        ``MAX_RETRIES`` (3, or the ``MAX_RETRIES`` environment variable).
        A timeout is not retried, since the attempt already waited ``timeout``.
    parts : int, optional
        Number of byte ranges to download each file in at once, by default 1.
        Above 1, a request for the first byte checks that the server answers
        range requests and gives the file size. A file is split into ranges
        of at least ``chunk_size`` bytes, each retried on its own. A file the
        server will not send in ranges, or one smaller than two chunks, is
        downloaded as a single stream. The ranges share the host's
        ``limit_per_host`` connections, and more ranges than connections let
        the fast connections take more of the file.

    Raises
    ------
    InputTypeError
        If urls and file_paths are not lists of the same size.
        If any of file_paths is an existing directory.
    InputValueError
        If ``retries`` or ``parts`` is less than 1.
    ServiceError
        If the request fails or response cannot be processed.
    OSError
        If a file cannot be written, such as on a full disk.
    """
    _check_retries(retries)
    if parts < 1:
        msg = f"parts ({parts})"
        raise InputValueError(msg, ["an integer >= 1"])
    file_paths = [file_paths] if isinstance(file_paths, (str, Path)) else list(file_paths)
    file_paths = [Path(filepath) for filepath in file_paths]
    urls = [urls] if isinstance(urls, (str, URL)) else list(urls)
    if len(urls) != len(file_paths):
        msg = "urls/files_paths"
        raise InputTypeError(msg, "lists of the same size")
    if dirs := [str(f) for f in file_paths if f.is_dir()]:
        msg = "file_paths"
        raise InputTypeError(msg, f"file paths; these are directories: {', '.join(dirs)}")

    for parent_dir in {f.parent for f in file_paths}:
        parent_dir.mkdir(parents=True, exist_ok=True)

    _run_in_event_loop(
        _download_session(
            urls,
            file_paths,
            limit_per_host=limit_per_host,
            timeout=timeout,
            ssl=ssl,
            chunk_size=chunk_size,
            raise_status=raise_status,
            retries=retries,
            parts=parts,
        )
    )


def check_downloads(
    urls: StrOrURL | Sequence[StrOrURL],
    file_paths: Path | str | Sequence[Path | str],
    *,
    limit_per_host: int = MAX_HOSTS,
    timeout: float = 600,
    ssl: bool | SSLContext = True,
    retries: int = MAX_RETRIES,
) -> dict[Path, int]:
    """Check whether existing downloaded files match the remote file size.

    Only files that already exist on disk are checked. Files that
    are missing or whose local size matches the remote ``Content-Length``
    are *not* included in the returned dictionary.

    .. note::

        Some servers do not provide a ``Content-Length`` header. In
        those cases the remote size cannot be determined and the
        corresponding file is silently skipped (treated as valid).

    Parameters
    ----------
    urls : str or list of str
        URLs corresponding to the downloaded files.
    file_paths : pathlib.Path, str, or list of those
        Local paths to the downloaded files.
    limit_per_host : int, optional
        Maximum number of concurrent connections per host, by default 4, or 0 for
        no per-host limit.
    timeout : float, optional
        Request timeout in seconds, counted once the request gets one of its
        host's ``limit_per_host`` slots, by default 10 minutes.
    ssl : bool or ssl.SSLContext, optional
        SSL configuration for the requests, by default True.
    retries : int, optional
        Number of attempts per request for transient errors, by default
        ``MAX_RETRIES`` (3, or the ``MAX_RETRIES`` environment variable).
        A timeout is not retried, since the attempt already waited ``timeout``.

    Returns
    -------
    dict of pathlib.Path to int
        Mapping of file paths whose local size does **not** match the
        remote size to the expected remote size. An empty dictionary
        means all existing files are valid.

    Raises
    ------
    InputTypeError
        If ``urls`` and ``file_paths`` are not lists of the same size.
    InputValueError
        If ``retries`` is less than 1.
    ServiceError
        If a remote size cannot be fetched, so the files cannot be checked.
    """
    _check_retries(retries)
    file_paths = [file_paths] if isinstance(file_paths, (str, Path)) else list(file_paths)
    file_paths = [Path(fp) for fp in file_paths]
    urls = [urls] if isinstance(urls, (str, URL)) else list(urls)
    if len(urls) != len(file_paths):
        msg = "urls/files_paths"
        raise InputTypeError(msg, "lists of the same size")

    existing = [(i, fp) for i, fp in enumerate(file_paths) if fp.exists()]
    if not existing:
        return {}

    existing_urls = [urls[i] for i, _ in existing]
    remote_sizes = _run_in_event_loop(
        _filesize_session(existing_urls, limit_per_host, timeout, ssl, retries)
    )
    return {
        fp: remote
        for (_, fp), remote in zip(existing, remote_sizes, strict=True)
        if remote >= 0 and fp.stat().st_size != remote
    }


def unique_filename(
    url: StrOrURL,
    *,
    params: dict[str, Any] | Iterable[tuple[str, Any]] | None = None,
    data: dict[str, Any] | str | None = None,
    prefix: str | None = None,
    file_extension: str = "",
) -> str:
    """Generate a unique filename using SHA-256 from a query.

    Parameters
    ----------
    url : str
        The URL for the request.
    params : dict, multidict.MultiDict, or iterable of (key, value) pairs, optional
        Query parameters for the request, default is ``None``. They are
        added to any query ``url`` already has, as in the request itself.
        The order of different keys does not change the name.
    data : dict, str, optional
        Data or JSON to include in the hash, default is ``None``.
    prefix : str, optional
        A custom prefix to attach to the filename, default is ``None``.
    file_extension : str, optional
        The file extension to append to the filename, default is ``""``.

    Returns
    -------
    str
        A unique filename with the SHA-256 hash, optional prefix, and
        the file extension.
    """
    url_obj = URL(url)

    if not isinstance(data, (dict, str, type(None))):  # pyright: ignore[reportUnnecessaryIsInstance]
        msg = "data"
        raise InputTypeError(msg, "dict or str.")

    if params is not None:
        try:
            extra = MultiDict(params)
            if extra:
                # Appended to the URL's own query, as aiohttp does for a request.
                query = MultiDict(url_obj.query)
                query.extend(extra)
                url_obj = url_obj.with_query(query)
        except (TypeError, ValueError) as ex:
            msg = "params"
            valid = (
                "dict or multidict.MultiDict, or (key, value) pairs, of str, int, or float values"
            )
            raise InputTypeError(msg, valid) from ex

    # Sorted by key only, so a key's repeated values keep their order.
    query = sorted(url_obj.query.items(), key=lambda item: item[0])
    hash_input = json.dumps(
        # The request target as sent: encoded, so a%2Fb and a/b stay apart, with the root
        # path spelled out and no fragment.
        [
            str(url_obj.with_query(None).with_path(url_obj.raw_path, encoded=True)),
            query,
            data or None,
        ],
        sort_keys=True,
        separators=(",", ":"),
    )
    prefix_part = prefix or ""
    hash_digest = hashlib.sha256(hash_input.encode("utf-8")).hexdigest()
    file_extension = file_extension.lstrip(".")
    file_extension = f".{file_extension}" if file_extension else ""
    return f"{prefix_part}{hash_digest}{file_extension}"


@overload
async def _batch_request(
    urls: list[StrOrURL],
    method: RequestMethod,
    response_handler: _ResponseHandler,
    *,
    limit_per_host: int,
    timeout: float,
    ssl: bool | SSLContext,
    request_kwargs: list[dict[str, Any]] | None,
    raise_status: Literal[False],
    retries: int = MAX_RETRIES,
) -> list[ResponseT | None]: ...


@overload
async def _batch_request(
    urls: list[StrOrURL],
    method: RequestMethod,
    response_handler: _ResponseHandler,
    *,
    limit_per_host: int,
    timeout: float,
    ssl: bool | SSLContext,
    request_kwargs: list[dict[str, Any]] | None,
    raise_status: Literal[True],
    retries: int = MAX_RETRIES,
) -> list[ResponseT]: ...


async def _batch_request(
    urls: list[StrOrURL],
    method: RequestMethod,
    response_handler: _ResponseHandler,
    *,
    limit_per_host: int,
    timeout: float,
    ssl: bool | SSLContext,
    request_kwargs: list[dict[str, Any]] | None,
    raise_status: bool,
    retries: int = MAX_RETRIES,
) -> list[ResponseT] | list[ResponseT | None]:
    """Execute multiple HTTP requests in parallel."""
    no_kwargs: dict[str, Any] = {}
    kwargs_list = [no_kwargs] * len(urls) if request_kwargs is None else request_kwargs
    slots = _host_slots(limit_per_host)
    async with _client_session(limit_per_host, ssl) as session:
        return await _gather(  # pyright: ignore[reportUnknownVariableType]
            (
                _with_retries(
                    partial(
                        _make_request_once,
                        session,
                        method,
                        url,
                        response_handler,
                        timeout,
                        **kwargs,
                    ),
                    url,
                    slots,
                    retries=retries,
                    timeout=timeout,
                    raise_status=raise_status,
                    method=method,
                )
                for url, kwargs in zip(urls, kwargs_list, strict=True)
            )
        )


def _check_url_kwargs(
    urls: StrOrURL | Iterable[StrOrURL],
    request_kwargs: dict[str, Any] | Iterable[dict[str, Any]] | None,
) -> tuple[list[StrOrURL], list[dict[str, Any]] | None]:
    """Check the input types for URLs and request_kwargs."""
    urls = [urls] if isinstance(urls, (str, URL)) else urls
    if not isinstance(urls, (Iterable, Sequence)):  # pyright: ignore[reportUnnecessaryIsInstance]
        msg = "urls"
        raise InputTypeError(msg, "Iterable or Sequence")

    url_list = list(urls)
    if any(not isinstance(url, (str, URL)) for url in url_list):  # pyright: ignore[reportUnnecessaryIsInstance]
        msg = "urls"
        raise InputTypeError(msg, "list of str or yarl.URL")

    if request_kwargs is None:
        kwargs_list = None
    elif isinstance(request_kwargs, dict) and all(isinstance(k, str) for k in request_kwargs):
        if len(url_list) != 1:
            msg = "request_kwargs"
            raise InputTypeError(msg, "list of dict, one per URL, when urls has several URLs")
        kwargs_list = cast("list[dict[str, Any]]", [request_kwargs])
    else:
        items: list[Any] | None = (
            list(request_kwargs)  # pyright: ignore[reportUnknownArgumentType]
            if isinstance(request_kwargs, Iterable)  # pyright: ignore[reportUnnecessaryIsInstance]
            else None
        )
        if items is None or not all(isinstance(k, dict) for k in items):
            msg = "request_kwargs"
            raise InputTypeError(msg, "list of dict, dict, or None")
        kwargs_list = cast("list[dict[str, Any]]", items)
        if len(kwargs_list) != len(url_list):
            msg = "request_kwargs"
            raise InputTypeError(msg, "list of the same length as urls")
    return url_list, kwargs_list


def fetch(
    urls: StrOrURL | Iterable[StrOrURL],
    return_type: ReturnType,
    *,
    request_method: RequestMethod = "get",
    request_kwargs: dict[str, Any] | Iterable[dict[str, Any]] | None = None,
    limit_per_host: int = MAX_HOSTS,
    timeout: float = TIMEOUT,
    ssl: bool | SSLContext = True,
    raise_status: bool = True,
    retries: int = MAX_RETRIES,
) -> Any:  # The stub's overloads give the type for each return_type.
    """Fetch data from multiple URLs asynchronously.

    Parameters
    ----------
    urls : str, yarl.URL, or list of them
        URL(s) to fetch data from.
    return_type : {"text", "json", "binary"}
        Desired response format, which can be ``text``, ``json``, or ``binary``.
    request_method : {"get", "post"}, optional
        HTTP method to use, by default ``get``.
    request_kwargs : dict, list of dict, optional
        Keyword argument(s) for (each) request, by default ``None``.
        A dict applies to a single URL; for several URLs, pass a list of
        dicts of the same length as ``urls``. Keys are those of
        ``aiohttp.ClientSession.request`` except ``method``, ``url``, and
        ``timeout``, which ``fetch`` sets itself.
    limit_per_host : int, optional
        Maximum number of concurrent connections per host, by default 4, or 0 for
        no per-host limit.
    timeout : int, optional
        Request timeout in seconds, counted once the request gets one of its
        host's ``limit_per_host`` slots, by default 2 minutes.
    ssl : bool or ssl.SSLContext, optional
        SSL configuration for the requests, by default True.
    raise_status : bool, optional
        Raise an exception if a request fails, by default True.
        Otherwise, the failure is logged as a warning and the function continues.
        The queries that failed will return ``None``.
    retries : int, optional
        Number of attempts per request for transient errors, by default
        ``MAX_RETRIES`` (3, or the ``MAX_RETRIES`` environment variable).
        A timeout is not retried, since the attempt already waited ``timeout``.

    Returns
    -------
    str, bytes, any JSON value, or a list of them
        The response data from the requests, a list when ``urls`` is a list.

    Raises
    ------
    InputTypeError
        If urls is not a str or iterable
        If request_kwargs is provided and its length doesn't match urls
        If request_kwargs is provided and is not a dict or list of dict
    InputValueError
        If request_method is not ``get`` or ``post``
        If return_type is not ``text``, ``json``, or ``binary``
        If ``retries`` is less than 1
    ServiceError
        If the request fails or response cannot be processed when ``raise_status=True``
    """
    _check_retries(retries)
    if request_method not in ("get", "post"):
        msg = "request_method"
        raise InputValueError(msg, ("get", "post"))

    handlers: dict[ReturnType, _ResponseHandler] = {  # pyright: ignore[reportAssignmentType]
        "text": lambda r: r.text(),
        "json": lambda r: r.json(content_type=None),
        "binary": lambda r: r.read(),
    }

    if return_type not in handlers:
        msg = "return_type"
        raise InputValueError(msg, tuple(handlers))

    url_list, kwargs_list = _check_url_kwargs(urls, request_kwargs)

    if kwargs_list is not None:
        # fetch sets the method, URL, and timeout of each request itself.
        params = signature(ClientSession._request).parameters  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        valid_kwds = [p for p in params if p not in ("self", "method", "str_or_url", "timeout")]
        not_found = [p for kwds in kwargs_list for p in kwds if p not in valid_kwds]
        if not_found:
            invalids = f"request_kwds ({', '.join(not_found)})"
            raise InputValueError(invalids, valid_kwds)

    if raise_status:
        resp: list[Any] = _run_in_event_loop(
            _batch_request(
                url_list,
                request_method,
                handlers[return_type],
                limit_per_host=limit_per_host,
                timeout=timeout,
                ssl=ssl,
                request_kwargs=kwargs_list,
                raise_status=True,
                retries=retries,
            )
        )
    else:
        resp = _run_in_event_loop(
            _batch_request(
                url_list,
                request_method,
                handlers[return_type],
                limit_per_host=limit_per_host,
                timeout=timeout,
                ssl=ssl,
                request_kwargs=kwargs_list,
                raise_status=False,
                retries=retries,
            )
        )
    if isinstance(urls, (str, URL)):
        return resp[0]
    return resp


async def _fetch_response_once(
    session: ClientSession,
    method: RequestMethod,
    url: StrOrURL,
    response_handler: _ResponseHandler,
    timeout: float,
    **kwargs: Any,
) -> Response:
    """Single attempt that returns a Response regardless of HTTP status.

    Body parsing failures (``ValueError`` from ``r.json()`` on a non-JSON
    error page, ``UnicodeDecodeError`` on a malformed text body) are
    swallowed and yield ``data=None`` — the status and headers are still
    surfaced so the caller can act on them. Network-level failures
    (connection drops mid-read, DNS errors, timeouts) are not swallowed
    and propagate to the retry layer.
    """
    async with session.request(method, url, timeout=ClientTimeout(timeout), **kwargs) as response:
        try:
            body: Any = await response_handler(response)
        except (UnicodeDecodeError, ValueError):
            body = None
        return Response(
            data=body,
            status=response.status,
            headers=CIMultiDict(response.headers),
        )


async def _fetch_response(
    session: ClientSession,
    method: RequestMethod,
    url: StrOrURL,
    response_handler: _ResponseHandler,
    *,
    slots: defaultdict[str | None, asyncio.Semaphore],
    timeout: float,
    retries: int,
    **kwargs: Any,
) -> Response:
    """Make a request with retries; return the final ``Response`` regardless of status.

    Each attempt waits for a free slot of its host first, so its timeout does not
    include the wait.

    Retries on retryable HTTP statuses (429, and 5xx except for POST) — honoring the server's
    ``Retry-After`` header — and on retryable network exceptions. Network
    errors that survive all retries are wrapped in :class:`ServiceError`.
    """
    for attempt in range(retries):
        try:
            async with slots[URL(url).host]:
                resp = await _fetch_response_once(
                    session, method, url, response_handler, timeout, **kwargs
                )
        except _HANDLED_EXCEPTIONS as ex:
            if attempt < retries - 1 and _is_retryable(ex, method):
                await _backoff_sleep(attempt, exc=ex)
                continue
            raise ServiceError(str(ex), str(url)) from ex
        if attempt < retries - 1 and _is_retryable_status(resp.status, method):
            await _backoff_sleep(attempt, headers=resp.headers)
            continue
        return resp
    msg = "unreachable: retry loop exited without returning or raising"
    raise RuntimeError(msg)  # pragma: no cover


async def _batch_response(
    urls: list[StrOrURL],
    method: RequestMethod,
    response_handler: _ResponseHandler,
    *,
    limit_per_host: int,
    timeout: float,
    ssl: bool | SSLContext,
    request_kwargs: list[dict[str, Any]] | None,
    retries: int = MAX_RETRIES,
) -> list[Response]:
    """Execute multiple requests concurrently, returning ``Response`` objects."""
    connector = TCPConnector(limit_per_host=limit_per_host, limit=MAX_CONCURRENT_CALLS, ssl=ssl)
    slots = _host_slots(limit_per_host)
    async with ClientSession(
        connector=connector,
        loop=_get_loop_handler().loop,
        json_serialize=_json_serialize,
        trust_env=True,
        # NOTE: deliberately no raise_for_status — fetch_response surfaces
        # all statuses to the caller.
        fallback_charset_resolver=lambda r, _: r.charset or "latin1",
    ) as session:
        if request_kwargs is None:
            tasks = [
                asyncio.create_task(
                    _fetch_response(
                        session,
                        method,
                        url,
                        response_handler,
                        slots=slots,
                        timeout=timeout,
                        retries=retries,
                    )
                )
                for url in urls
            ]
        else:
            tasks = [
                asyncio.create_task(
                    _fetch_response(
                        session,
                        method,
                        url,
                        response_handler,
                        slots=slots,
                        timeout=timeout,
                        retries=retries,
                        **kwargs,
                    )
                )
                for url, kwargs in zip(urls, request_kwargs, strict=False)
            ]
        return await asyncio.gather(*tasks)


def fetch_response(
    urls: StrOrURL | Iterable[StrOrURL],
    return_type: ReturnType,
    *,
    request_method: RequestMethod = "get",
    request_kwargs: dict[str, Any] | Iterable[dict[str, Any]] | None = None,
    limit_per_host: int = MAX_HOSTS,
    timeout: float = TIMEOUT,
    ssl: bool | SSLContext = True,
    retries: int = MAX_RETRIES,
) -> Response | list[Response]:
    """Fetch URL(s) and return :class:`Response` objects with status and headers.

    Unlike :func:`fetch`, ``fetch_response`` does **not** raise on HTTP
    error status codes. The :class:`Response` object is returned regardless
    of status; the caller decides what to do based on ``response.status``.
    Retries are still applied to network errors and to retryable statuses
    (5xx, 429) — ``Retry-After`` headers are honored when present.

    Network errors (DNS, OS, timeout) that survive all retries are raised
    as :class:`ServiceError`.

    Parameters
    ----------
    urls : str or list of str
        URL(s) to fetch.
    return_type : {"text", "json", "binary"}
        Body parser. Parse failures yield ``Response.data = None`` (status
        and headers are still populated).
    request_method : {"get", "post"}, optional
        HTTP method, by default ``"get"``.
    request_kwargs : dict or list of dict, optional
        Per-request kwargs (e.g. ``{"params": ..., "headers": ..., "json": ...}``).
        When given as a list, must match the length of ``urls``.
    limit_per_host : int, optional
        Maximum concurrent connections per host, by default 4.
    timeout : float, optional
        Request timeout in seconds, counted once the request gets one of its
        host's ``limit_per_host`` slots, by default 2 minutes.
    ssl : bool or ssl.SSLContext, optional
        SSL configuration, by default ``True``.
    retries : int, optional
        Number of retry attempts for transient failures, by default 3.

    Returns
    -------
    Response or list of Response
        A single :class:`Response` for a single-URL input, otherwise a list.

    Raises
    ------
    InputTypeError
        If ``urls`` is not a str/iterable, or ``request_kwargs`` length
        does not match ``urls``.
    InputValueError
        If ``request_method`` is not ``"get"``/``"post"`` or
        ``return_type`` is not one of the accepted values.
    ServiceError
        If a network-level failure survives all retry attempts.
    """
    if request_method not in ("get", "post"):
        msg = "request_method"
        raise InputValueError(msg, ("get", "post"))

    handlers: dict[ReturnType, _ResponseHandler] = {  # pyright: ignore[reportAssignmentType]
        "text": lambda r: r.text(),
        "json": lambda r: r.json(),
        "binary": lambda r: r.read(),
    }

    if return_type not in handlers:
        msg = "return_type"
        raise InputValueError(msg, tuple(handlers))

    url_list, kwargs_list = _check_url_kwargs(urls, request_kwargs)

    if kwargs_list is not None:
        valid_kwds = signature(ClientSession._request)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        not_found = [p for kwds in kwargs_list for p in kwds if p not in valid_kwds.parameters]
        if not_found:
            invalids = f"request_kwds ({', '.join(not_found)})"
            raise InputValueError(invalids, list(valid_kwds.parameters))

    resp = _run_in_event_loop(
        _batch_response(
            url_list,
            request_method,
            handlers[return_type],
            limit_per_host=limit_per_host,
            timeout=timeout,
            ssl=ssl,
            request_kwargs=kwargs_list,
            retries=retries,
        )
    )
    if isinstance(urls, (str, URL)):
        return resp[0]
    return resp
