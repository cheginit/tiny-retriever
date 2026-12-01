"""Behavior over real sockets, against the local server in conftest.py."""

from __future__ import annotations

import asyncio
import errno
import os
import signal
import sys
import threading
from types import SimpleNamespace

import aiofiles.os
import aiofiles.threadpool
import pytest
from aiohttp import ServerFingerprintMismatch, web

from tiny_retriever import check_downloads, download, fetch
from tiny_retriever.exceptions import ServiceError
from tiny_retriever.tiny_retriever import _get_loop_handler, _host_slots, _replace, _with_retries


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


class TestQueuing:
    def test_timeout_starts_once_a_host_slot_is_free(self, server):
        async def slow(request):
            await asyncio.sleep(0.1)
            return web.Response(text="ok")

        server.handlers["slow"] = slow
        urls = [server.url("slow")] * 16
        assert fetch(urls, "text", limit_per_host=2, timeout=0.5) == ["ok"] * 16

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

    def test_open_cancelled_in_its_thread_leaves_no_file(self, server, tmp_path, monkeypatch):
        entered, gate, done = threading.Event(), threading.Event(), threading.Event()
        real_open = aiofiles.threadpool.sync_open

        def gated_open(file, *args, **kwargs):
            entered.set()
            gate.wait(2)
            try:
                return real_open(file, *args, **kwargs)
            finally:
                done.set()

        async def missing(request):
            await asyncio.to_thread(entered.wait, 2)
            return web.Response(status=404)

        server.handlers.update(ok=_ok, missing=missing)
        monkeypatch.setattr(aiofiles.threadpool, "sync_open", gated_open)
        # The 404 cancels the other download while its open waits at the gate.
        with pytest.raises(ServiceError, match="404"):
            download([server.url("ok"), server.url("missing")], [tmp_path / "a", tmp_path / "b"])
        gate.set()
        assert done.wait(2)
        assert list(tmp_path.iterdir()) == []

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


def test_text_without_charset_is_utf8_then_latin1(server):
    async def utf8(request):
        return web.Response(body="café".encode(), content_type="text/plain")

    async def latin1(request):
        return web.Response(body="café".encode("latin1"), content_type="text/plain")

    server.handlers.update(utf8=utf8, latin1=latin1)
    assert fetch([server.url("utf8"), server.url("latin1")], "text") == ["café", "café"]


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
            asyncio.run(_with_retries(mismatch, url, _host_slots(4), 3, 1, raise_status=True))
        assert "try again later" not in str(err.value)
        assert (calls, backoffs) == ([1], [])
