"""Behavior over real sockets, against the local server in conftest.py."""

from __future__ import annotations

import asyncio
import errno
import gzip
import os
import random
import signal
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import aiofiles.os
import aiofiles.threadpool
import pytest
from aiohttp import ServerFingerprintMismatch, web

from tiny_retriever import check_downloads, download, fetch, fetch_response
from tiny_retriever.exceptions import InputValueError, ServiceError
from tiny_retriever.tiny_retriever import (
    _close_part,
    _get_loop_handler,
    _host_slots,
    _replace,
    _with_retries,
)


@pytest.fixture(autouse=True)
def backoffs(monkeypatch):
    """Record each backoff instead of sleeping."""
    waits = []

    async def _record(attempt, *_args, **_kwargs):
        waits.append(attempt)

    monkeypatch.setattr("tiny_retriever.tiny_retriever._backoff_sleep", _record)
    return waits


async def _ok(request):
    return web.Response(body=b"ok")


async def _drop(request):
    """Hang up without answering."""
    request.transport.close()
    return web.Response()


async def _truncated(request):
    """Promise 1000 bytes, send 500, and hang up."""
    resp = web.StreamResponse(headers={"Content-Length": "1000"})
    await resp.prepare(request)
    await resp.write(b"x" * 500)
    request.transport.close()
    return resp


class TestTransientErrors:
    def test_disconnect_is_retried_then_reported(self, server):
        server.handlers["drop"] = _drop
        with pytest.raises(ServiceError, match="try again later"):
            fetch(server.url("drop"), "text", retries=3)
        assert server.hits["drop"] == 3
        assert fetch(server.url("drop"), "text", raise_status=False, retries=1) is None

    def test_fetch_response_sends_each_attempt_once(self, server):
        server.handlers["drop"] = _drop
        with pytest.raises(ServiceError):
            fetch_response(server.url("drop"), "text", retries=3)
        assert server.hits["drop"] == 3

    def test_download_and_size_check_send_each_attempt_once(self, server, tmp_path):
        server.handlers["drop"] = _drop
        with pytest.raises(ServiceError, match=r"\(3 attempts failed\)"):
            download(server.url("drop"), tmp_path / "new.bin", retries=3)
        assert server.hits["drop"] == 3
        server.hits.clear()
        fp = tmp_path / "old.bin"
        fp.write_bytes(b"cached")
        with pytest.raises(ServiceError, match=r"\(3 attempts failed\)"):
            check_downloads(server.url("drop"), fp, retries=3)
        assert server.hits["drop"] == 3

    def test_recovers_after_disconnect(self, server):
        async def flaky(request):
            return await (_drop(request) if server.hits["flaky"] == 1 else _ok(request))

        server.handlers["flaky"] = flaky
        assert fetch(server.url("flaky"), "text", retries=2) == "ok"

    def test_truncated_download_is_retried_and_keeps_existing_file(self, server, tmp_path):
        server.handlers["cut"] = _truncated
        fp = tmp_path / "out.bin"
        fp.write_bytes(b"cached")
        with pytest.raises(ServiceError, match="try again later"):
            download(server.url("cut"), fp, retries=2)
        assert server.hits["cut"] == 2
        download(server.url("cut"), fp, raise_status=False, retries=1)
        assert fp.read_bytes() == b"cached"
        assert list(tmp_path.iterdir()) == [fp]


async def _hang(request):
    await asyncio.sleep(5)
    return web.Response()


class TestTimeouts:
    def test_fetch_timeout_is_not_retried_and_says_how_long(self, server):
        server.handlers["hang"] = _hang
        with pytest.raises(ServiceError) as err:
            fetch(server.url("hang"), "text", timeout=0.2, retries=3)
        assert server.hits["hang"] == 1
        assert "Timed out after 0.2 s" in str(err.value)
        assert "(1 attempt failed); try again later" in str(err.value)

    def test_download_timeout_is_not_retried_and_says_how_long(self, server, tmp_path):
        server.handlers["hang"] = _hang
        with pytest.raises(ServiceError, match=r"Timed out after 0\.2 s"):
            download(server.url("hang"), tmp_path / "out.bin", timeout=0.2, retries=3)
        assert server.hits["hang"] == 1


def test_download_that_keeps_arriving_is_not_cut_off(server, tmp_path):
    async def trickle(request):
        resp = web.StreamResponse(headers={"Content-Length": "6"})
        await resp.prepare(request)
        for _ in range(6):
            await resp.write(b"x")
            await asyncio.sleep(0.1)
        return resp

    server.handlers["trickle"] = trickle
    fp = tmp_path / "out.bin"
    download(server.url("trickle"), fp, timeout=0.4)
    assert fp.read_bytes() == b"xxxxxx"


def _texts(urls, **kwargs):
    return fetch(urls, "text", **kwargs)


def _response_texts(urls, **kwargs):
    return [r.data for r in fetch_response(urls, "text", **kwargs)]


class TestQueuing:
    @pytest.mark.parametrize("get", [_texts, _response_texts], ids=["fetch", "fetch_response"])
    def test_timeout_starts_once_a_host_slot_is_free(self, server, get):
        async def slow(request):
            await asyncio.sleep(0.1)
            return web.Response(text="ok")

        server.handlers["slow"] = slow
        urls = [server.url("slow")] * 16
        assert get(urls, limit_per_host=2, timeout=0.5) == ["ok"] * 16

    def test_zero_limit_per_host_means_no_limit(self, server):
        server.handlers["ok"] = _ok
        result = []
        caller = threading.Thread(
            target=lambda: result.append(fetch(server.url("ok"), "text", limit_per_host=0)),
            daemon=True,
        )
        caller.start()
        caller.join(2)
        assert result == ["ok"]


class TestCompression:
    def test_compressible_file_downloads_and_checks(self, server, tmp_path):
        csv = b"a,b\n" * 5000

        async def compressible(request):
            resp = web.Response(body=csv, content_type="text/csv")
            resp.enable_compression()
            return resp

        server.handlers["csv"] = compressible
        fp = tmp_path / "data.csv"
        download(server.url("csv"), fp)
        assert fp.read_bytes() == csv
        assert check_downloads(server.url("csv"), fp) == {}


_BODY = random.Random(0).randbytes(10240)  # No repeats, so a misplaced range shows


def _ranged(body=_BODY, etag='"v1"', *, if_range=True):
    """Serve ``body`` as S3 does: 206 for one byte range, unless If-Range names another ETag."""

    async def handler(request):
        rng = request.http_range
        if rng.start is not None and rng.start >= len(body):
            return web.Response(status=416, headers={"Content-Range": f"bytes */{len(body)}"})
        tag = {"ETag": etag} if etag else {}
        if rng.start is None or (if_range and request.headers.get("If-Range", etag) != etag):
            return web.Response(body=body, headers=tag)
        stop = min(rng.stop or len(body), len(body))
        headers = {**tag, "Content-Range": f"bytes {rng.start}-{stop - 1}/{len(body)}"}
        return web.Response(status=206, body=body[rng.start : stop], headers=headers)

    return handler


class TestTemporaryFiles:
    def test_concurrent_downloads_to_one_path_publish_whole_bodies(
        self, server, tmp_path, monkeypatch
    ):
        both_open = threading.Barrier(2, timeout=2)
        real_open = aiofiles.threadpool.sync_open

        def open_together(file, *args, **kwargs):
            if str(file).endswith(".part"):
                both_open.wait()
            return real_open(file, *args, **kwargs)

        async def a(request):
            return web.Response(body=b"a" * 8)

        async def b(request):
            return web.Response(body=b"b" * 8)

        server.handlers.update(a=a, b=b)
        monkeypatch.setattr(aiofiles.threadpool, "sync_open", open_together)
        fp = tmp_path / "out.bin"
        stray = tmp_path / "out.bin.part"
        stray.write_bytes(b"unrelated")
        download([server.url("a"), server.url("b")], [fp, fp])
        assert fp.read_bytes() in (b"a" * 8, b"b" * 8)
        assert stray.read_bytes() == b"unrelated"
        assert sorted(tmp_path.iterdir()) == [fp, stray]

    @pytest.mark.parametrize(("platform", "calls"), [("win32", 2), ("linux", 1)])
    def test_busy_target_is_retried_only_on_windows(self, tmp_path, monkeypatch, platform, calls):
        part, target = tmp_path / "out.bin.part", tmp_path / "out.bin"
        part.write_bytes(b"new")
        seen = []
        real_replace = aiofiles.os.replace

        async def busy_once(src, dst):
            seen.append(dst)
            if len(seen) == 1:
                raise PermissionError(errno.EACCES, "Access is denied")
            await real_replace(src, dst)

        monkeypatch.setattr("tiny_retriever.tiny_retriever.sys", SimpleNamespace(platform=platform))
        monkeypatch.setattr(aiofiles.os, "replace", busy_once)
        if platform == "win32":
            asyncio.run(_replace(part, target))
            assert target.read_bytes() == b"new"
        else:
            with pytest.raises(PermissionError):
                asyncio.run(_replace(part, target))
        assert len(seen) == calls

    @pytest.mark.parametrize("parts", [1, 2], ids=["one stream", "ranges"])
    @pytest.mark.parametrize("opened_first", [False, True], ids=["before open", "after open"])
    def test_cancelled_open_leaves_no_file_or_handle(
        self, server, tmp_path, monkeypatch, parts, opened_first
    ):
        entered, gate, handles, open_at_unlink = threading.Event(), threading.Event(), [], []
        real_open, real_unlink = aiofiles.threadpool.sync_open, Path.unlink

        def gated_open(file, *args, **kwargs):
            if opened_first:
                handles.append(real_open(file, *args, **kwargs))
            entered.set()
            gate.wait(2)
            if not opened_first:
                handles.append(real_open(file, *args, **kwargs))
            return handles[-1]

        def recorded_unlink(path, *args, **kwargs):
            # An open handle makes the removal fail on Windows.
            open_at_unlink.append(any(not h.closed for h in handles))
            return real_unlink(path, *args, **kwargs)

        async def missing(request):
            await asyncio.to_thread(entered.wait, 2)
            # The open finishes only after the 404 has cancelled the other download.
            threading.Timer(0.2, gate.set).start()
            return web.Response(status=404)

        server.handlers.update(ok=_ok if parts == 1 else _ranged(), missing=missing)
        monkeypatch.setattr(aiofiles.threadpool, "sync_open", gated_open)
        monkeypatch.setattr(Path, "unlink", recorded_unlink)
        with pytest.raises(ServiceError, match="404"):
            download(
                [server.url("ok"), server.url("missing")],
                [tmp_path / "a", tmp_path / "b"],
                parts=parts,
                chunk_size=1024,
            )
        assert open_at_unlink == [False]
        assert all(h.closed for h in handles)
        assert list(tmp_path.iterdir()) == []

    def test_a_close_finishes_before_its_cancellations(self):
        closed = []

        class SlowClose:
            async def close(self):
                await asyncio.sleep(0.1)
                closed.append(True)

        async def cancel_twice():
            task = asyncio.ensure_future(_close_part(SlowClose()))
            for _ in range(2):
                await asyncio.sleep(0.01)
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert closed == [True]

        asyncio.run(cancel_twice())

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
    def test_new_files_follow_the_umask_and_replaced_files_keep_their_mode(self, server, tmp_path):
        server.handlers["ok"] = _ok
        new, private = tmp_path / "new.bin", tmp_path / "private.bin"
        private.write_bytes(b"stale")
        private.chmod(0o600)
        umask = os.umask(0o027)
        try:
            download([server.url("ok")] * 2, [new, private])
        finally:
            os.umask(umask)
        assert private.read_bytes() == b"ok"
        assert (new.stat().st_mode & 0o777, private.stat().st_mode & 0o777) == (0o640, 0o600)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_replacing_a_setuid_file_drops_the_special_bits(server, tmp_path):
    server.handlers["ok"] = _ok
    target = tmp_path / "tool"
    target.write_bytes(b"stale")
    target.chmod(0o4755)
    download(server.url("ok"), target)
    assert target.stat().st_mode & 0o7777 == 0o755


def test_download_to_a_long_file_name(server, tmp_path):
    server.handlers["ok"] = _ok
    target = tmp_path / ("x" * 245)
    download(server.url("ok"), target)
    assert target.read_bytes() == b"ok"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.skipif(sys.platform == "win32", reason="needs signal.pthread_kill")
def test_ctrl_c_cancels_the_download(server, tmp_path, monkeypatch):
    part_open, release = threading.Event(), threading.Event()
    real_open = aiofiles.threadpool.sync_open

    def open_and_report(file, *args, **kwargs):
        part_open.set()
        return real_open(file, *args, **kwargs)

    async def stalled(request):
        resp = web.StreamResponse(headers={"Content-Length": "8"})
        await resp.prepare(request)
        await resp.write(b"1234")
        await asyncio.to_thread(release.wait, 2)
        await resp.write(b"5678")
        return resp

    armed = True

    def on_sigint(*_args):
        # Drop a signal that comes once the download is over, so it cannot hit pytest.
        if armed:
            raise KeyboardInterrupt

    def interrupt(main):
        if part_open.wait(2):
            signal.pthread_kill(main, signal.SIGINT)

    server.handlers["stalled"] = stalled
    monkeypatch.setattr(aiofiles.threadpool, "sync_open", open_and_report)
    previous = signal.signal(signal.SIGINT, on_sigint)
    sender = threading.Thread(target=interrupt, args=(threading.get_ident(),))
    sender.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            download(server.url("stalled"), tmp_path / "out.bin", timeout=5)
    finally:
        armed = False
        release.set()
        sender.join()
        signal.signal(signal.SIGINT, previous)
    # The interrupted call returns only after the temporary file is gone.
    assert list(tmp_path.iterdir()) == []


def test_failure_cancels_the_rest_of_the_batch(server, monkeypatch):
    async def busy(request):
        return web.Response(status=503)

    async def missing(request):
        await asyncio.sleep(0.05)
        return web.Response(status=404)

    async def long_backoff(*_args, **_kwargs):
        await asyncio.sleep(0.5)

    async def running_tasks():
        return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

    server.handlers.update(busy=busy, missing=missing)
    monkeypatch.setattr("tiny_retriever.tiny_retriever._backoff_sleep", long_backoff)
    with pytest.raises(ServiceError, match="404"):
        fetch([server.url("busy"), server.url("missing")], "text")
    loop = _get_loop_handler().loop
    assert asyncio.run_coroutine_threadsafe(running_tasks(), loop).result() == []


def test_failure_cancels_the_rest_of_a_fetch_response_batch(server, monkeypatch):
    async def busy(request):
        await asyncio.sleep(0.2)
        return web.Response(status=503)

    async def long_backoff(*_args, **_kwargs):
        await asyncio.sleep(0.5)

    async def running_tasks():
        return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

    server.handlers.update(busy=busy, drop=_drop)
    monkeypatch.setattr("tiny_retriever.tiny_retriever._backoff_sleep", long_backoff)
    # The dropped request fails while the busy one waits out its backoff.
    with pytest.raises(ServiceError):
        fetch_response([server.url("busy"), server.url("drop")], "text", retries=2)
    loop = _get_loop_handler().loop
    assert asyncio.run_coroutine_threadsafe(running_tasks(), loop).result() == []


@pytest.mark.parametrize("get", [_texts, _response_texts], ids=["fetch", "fetch_response"])
def test_text_without_charset_is_utf8_then_latin1(server, get):
    async def utf8(request):
        return web.Response(body="café".encode(), content_type="text/plain")

    async def latin1(request):
        return web.Response(body="café".encode("latin1"), content_type="text/plain")

    server.handlers.update(utf8=utf8, latin1=latin1)
    assert get([server.url("utf8"), server.url("latin1")]) == ["café", "café"]


class TestPermanentErrors:
    def test_local_file_error_is_raised_as_is(self, server, tmp_path, monkeypatch, backoffs):
        def disk_full(*_args, **_kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        server.handlers["ok"] = _ok
        monkeypatch.setattr("tiny_retriever.tiny_retriever.aiofiles.open", disk_full)
        with pytest.raises(OSError, match="No space left"):
            download(server.url("ok"), tmp_path / "out.bin", retries=3)
        assert server.hits["ok"] == 1
        assert backoffs == []

    @pytest.mark.parametrize(
        "error",
        [TimeoutError(errno.ETIMEDOUT, "Operation timed out"), ValueError("embedded null byte")],
    )
    def test_local_file_errors_are_not_service_errors(
        self, server, tmp_path, monkeypatch, backoffs, error
    ):
        async def failing_replace(*_args, **_kwargs):
            raise error

        server.handlers["ok"] = _ok
        monkeypatch.setattr(aiofiles.os, "replace", failing_replace)
        with pytest.raises(type(error)) as raised:
            download(server.url("ok"), tmp_path / "out.bin", raise_status=False, retries=3)
        assert raised.value is error
        assert (server.hits["ok"], backoffs) == (1, [])
        assert list(tmp_path.iterdir()) == []

    def test_tls_failure_is_not_called_temporary(self, server, backoffs):
        server.handlers["ok"] = _ok
        with pytest.raises(ServiceError) as err:
            fetch(server.url("ok").replace("http:", "https:"), "text", retries=3)
        assert "try again later" not in str(err.value)
        assert backoffs == []

    @pytest.mark.parametrize("body", ["cut", "stalled"])
    def test_http_error_with_a_failed_body_keeps_its_status(self, server, body, backoffs):
        async def bad_request(request):
            resp = web.StreamResponse(status=400, headers={"Content-Length": "1000"})
            await resp.prepare(request)
            if body == "cut":
                request.transport.close()
            else:
                await asyncio.sleep(5)
            return resp

        server.handlers["bad"] = bad_request
        with pytest.raises(ServiceError) as err:
            fetch(server.url("bad"), "text", timeout=0.2, retries=3)
        assert err.value.status == 400
        assert "try again later" not in str(err.value)
        assert (server.hits["bad"], backoffs) == (1, [])

    def test_5xx_whose_body_times_out_is_not_retried(self, server, backoffs):
        async def unavailable(request):
            resp = web.StreamResponse(status=503, headers={"Content-Length": "1000"})
            await resp.prepare(request)
            await asyncio.sleep(5)
            return resp

        server.handlers["busy"] = unavailable
        with pytest.raises(ServiceError) as err:
            fetch(server.url("busy"), "text", timeout=0.2, retries=3)
        assert err.value.status == 503
        assert "try again later" in str(err.value)
        assert (server.hits["busy"], backoffs) == (1, [])

    def test_certificate_fingerprint_mismatch_is_not_called_temporary(self, backoffs):
        calls = []

        async def mismatch():
            calls.append(1)
            raise ServerFingerprintMismatch(b"a" * 32, b"b" * 32, "127.0.0.1", 443)

        url = "https://127.0.0.1/f"
        with pytest.raises(ServiceError) as err:
            asyncio.run(
                _with_retries(
                    mismatch, url, _host_slots(4), retries=3, timeout=1, raise_status=True
                )
            )
        assert "try again later" not in str(err.value)
        assert (calls, backoffs) == ([1], [])


def _recorded(handler, seen):
    """Record the Range and If-Range headers of each request before ``handler`` answers it."""

    async def record(request):
        seen.append((request.headers.get("Range"), request.headers.get("If-Range")))
        return await handler(request)

    return record


async def _whole(request):
    return web.Response(body=_BODY)


async def _whole_unsized(request):
    resp = web.StreamResponse()
    resp.enable_chunked_encoding()
    await resp.prepare(request)
    await resp.write(_BODY)
    return resp


def _probe_answer(**kwargs):
    """Answer a range request with a ``web.Response(**kwargs)`` and any other with the whole file."""

    async def handler(request):
        return web.Response(**kwargs) if "Range" in request.headers else web.Response(body=_BODY)

    return handler


class TestRanges:
    def test_ranges_assemble_the_file_and_replace_the_target(self, server, tmp_path):
        seen = []
        server.handlers["f"] = _recorded(_ranged(), seen)
        fp = tmp_path / "out.bin"
        fp.write_bytes(b"cached")
        download(server.url("f"), fp, parts=4, chunk_size=1024)
        assert fp.read_bytes() == _BODY
        assert list(tmp_path.iterdir()) == [fp]
        assert seen[0] == ("bytes=0-0", None)
        assert sorted(seen[1:]) == [
            (f"bytes={s}-{s + 2559}", '"v1"') for s in (0, 2560, 5120, 7680)
        ]
        # A target of the right size is kept after the first-byte request.
        server.hits.clear()
        download(server.url("f"), fp, parts=4, chunk_size=1024)
        assert server.hits["f"] == 1

    def test_no_range_is_smaller_than_a_chunk(self, server, tmp_path):
        seen = []
        server.handlers["f"] = _recorded(_ranged(), seen)
        download(server.url("f"), tmp_path / "a.bin", parts=8, chunk_size=4096)
        assert sorted(r for r, _ in seen[1:]) == ["bytes=0-5119", "bytes=5120-10239"]
        seen.clear()
        download(server.url("f"), tmp_path / "b.bin", parts=8, chunk_size=8192)
        assert [r for r, _ in seen] == ["bytes=0-0", None]
        assert (tmp_path / "a.bin").read_bytes() == (tmp_path / "b.bin").read_bytes() == _BODY

    @pytest.mark.parametrize(
        "handler",
        [
            _whole,
            _whole_unsized,
            _probe_answer(status=206, body=b"x"),
            _probe_answer(status=206, body=b"x", headers={"Content-Range": "bytes 0-0/*"}),
            _probe_answer(
                status=206,
                body=gzip.compress(_BODY[:1]),
                headers={"Content-Range": f"bytes 0-0/{len(_BODY)}", "Content-Encoding": "gzip"},
            ),
        ],
        ids=["range ignored", "no length", "no Content-Range", "unknown size", "encoded body"],
    )
    def test_a_file_the_server_will_not_split_downloads_whole(self, server, tmp_path, handler):
        seen = []
        server.handlers["f"] = _recorded(handler, seen)
        fp = tmp_path / "out.bin"
        download(server.url("f"), fp, parts=4, chunk_size=1024)
        assert fp.read_bytes() == _BODY
        assert [r for r, _ in seen] == ["bytes=0-0", None]
        assert list(tmp_path.iterdir()) == [fp]

    def test_an_empty_file_downloads_whole(self, server, tmp_path):
        seen = []
        server.handlers["f"] = _recorded(_ranged(b""), seen)
        fp = tmp_path / "out.bin"
        download(server.url("f"), fp, parts=4, chunk_size=1024)
        assert fp.read_bytes() == b""
        assert [r for r, _ in seen] == ["bytes=0-0", None]

    def test_a_failed_range_is_retried_alone(self, server, tmp_path, backoffs):
        seen, ranged = [], _ranged()

        async def flaky(request):
            if seen.count(("bytes=5120-10239", '"v1"')) == 1 and seen[-1][0] == "bytes=5120-10239":
                return web.Response(status=503)
            return await ranged(request)

        server.handlers["f"] = _recorded(flaky, seen)
        fp = tmp_path / "out.bin"
        download(server.url("f"), fp, parts=2, chunk_size=1024)
        assert fp.read_bytes() == _BODY
        assert sorted(r for r, _ in seen) == [
            "bytes=0-0",
            "bytes=0-5119",
            "bytes=5120-10239",
            "bytes=5120-10239",
        ]
        assert backoffs == [0]

    @pytest.mark.parametrize(
        ("body", "cut", "error"),
        [
            (_BODY[5120:6000], False, "range size does not match"),
            (_BODY[5120:6000], True, r"\(2 attempts failed\)"),
            # Longer than its range and cut off: refused before the extra bytes reach the next range.
            (_BODY[5120:] + b"x" * 500, True, "longer than"),
        ],
        ids=["short body", "dropped connection", "long body"],
    )
    def test_a_wrong_size_range_fails_and_keeps_the_target(
        self, server, tmp_path, body, cut, error
    ):
        ranged = _ranged()

        async def wrong_size(request):
            if request.headers.get("Range") != "bytes=5120-10239":
                return await ranged(request)
            headers = {"ETag": '"v1"', "Content-Range": f"bytes 5120-10239/{len(_BODY)}"}
            if not cut:
                return web.Response(status=206, body=body, headers=headers)
            size = str(len(body) + 1000)
            resp = web.StreamResponse(status=206, headers={**headers, "Content-Length": size})
            await resp.prepare(request)
            await resp.write(body)
            await asyncio.sleep(0.1)  # Lets the client read the body before the hang-up.
            request.transport.close()
            return resp

        server.handlers["f"] = wrong_size
        fp = tmp_path / "out.bin"
        fp.write_bytes(b"cached")
        with pytest.raises(ServiceError, match=error):
            download(server.url("f"), fp, parts=2, chunk_size=1024, retries=2)
        download(server.url("f"), fp, parts=2, chunk_size=1024, retries=2, raise_status=False)
        assert fp.read_bytes() == b"cached"
        assert list(tmp_path.iterdir()) == [fp]

    @pytest.mark.parametrize(
        ("etags", "if_range"),
        [
            (('"v1"', '"v2"'), True),
            (('"v1"', '"v2"'), False),
            (('W/"v1"', 'W/"v2"'), True),
            (('W/"v1"', None), True),
        ],
        ids=["If-Range", "ETag", "weak ETag", "ETag dropped"],
    )
    def test_a_file_that_changes_mid_download_is_fetched_whole_again(
        self, server, tmp_path, etags, if_range
    ):
        old, new = _ranged(etag=etags[0]), _ranged(_BODY[::-1], etags[1], if_range=if_range)

        async def changing(request):
            # The file changes once the first-byte request and the first range are served.
            return await (old if server.hits["f"] <= 2 else new)(request)

        server.handlers["f"] = changing
        fp = tmp_path / "out.bin"
        download(server.url("f"), fp, parts=2, chunk_size=1024)
        assert fp.read_bytes() == _BODY[::-1]
        assert list(tmp_path.iterdir()) == [fp]

    def test_ranges_share_the_host_limit(self, server, tmp_path):
        ranged, active, peak = _ranged(), [0], [0]

        async def slow(request):
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            try:
                await asyncio.sleep(0.05)
                return await ranged(request)
            finally:
                active[0] -= 1

        server.handlers["f"] = slow
        fp = tmp_path / "out.bin"
        download(server.url("f"), fp, parts=8, chunk_size=1024, limit_per_host=2)
        assert fp.read_bytes() == _BODY
        assert peak[0] == 2

    def test_fewer_than_one_part_is_rejected(self, tmp_path):
        with pytest.raises(InputValueError, match=r"parts \(0\)"):
            download("http://127.0.0.1/f", tmp_path / "out.bin", parts=0)
