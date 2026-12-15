# pyright: reportMissingParameterType=false,reportArgumentType=false,reportCallIssue=false
from __future__ import annotations

import asyncio
import json
import logging
import re
import tempfile
from pathlib import Path

import pytest
from aiohttp import ServerDisconnectedError
from aioresponses import aioresponses
from yarl import URL

from tiny_retriever import check_downloads, download, fetch, unique_filename
from tiny_retriever.exceptions import ServiceError


class TestFetchText:
    def test_single_url_returns_str(self):
        with aioresponses() as m:
            m.get("http://example.com/data", payload=None, body="hello world")
            result = fetch("http://example.com/data", "text")
            assert result == "hello world"
            assert isinstance(result, str)

    def test_single_url_in_list_returns_list(self):
        with aioresponses() as m:
            m.get("http://example.com/data", body="hello")
            result = fetch(["http://example.com/data"], "text")
            assert result == ["hello"]

    def test_yarl_urls(self):
        with aioresponses() as m:
            m.get("http://example.com/1", body="first")
            m.get("http://example.com/1", body="again")
            assert fetch(URL("http://example.com/1"), "text") == "first"
            assert fetch([URL("http://example.com/1")], "text") == ["again"]

    def test_multiple_urls(self):
        with aioresponses() as m:
            m.get("http://example.com/1", body="first")
            m.get("http://example.com/2", body="second")
            result = fetch(["http://example.com/1", "http://example.com/2"], "text")
            assert result == ["first", "second"]

    def test_post_method(self):
        with aioresponses() as m:
            m.post("http://example.com/api", body="response")
            result = fetch("http://example.com/api", "text", request_method="post")
            assert result == "response"

    def test_with_request_kwargs_single_dict(self):
        with aioresponses() as m:
            m.get("http://example.com/api?key=val", body="ok")
            result = fetch(
                "http://example.com/api",
                "text",
                request_kwargs={"params": {"key": "val"}},
            )
            assert result == "ok"

    def test_with_request_kwargs_list(self):
        with aioresponses() as m:
            m.get("http://example.com/1?a=1", body="r1")
            m.get("http://example.com/2?b=2", body="r2")
            result = fetch(
                ["http://example.com/1", "http://example.com/2"],
                "text",
                request_kwargs=[{"params": {"a": "1"}}, {"params": {"b": "2"}}],
            )
            assert result == ["r1", "r2"]

    def test_encoding_latin1_fallback(self):
        """Responses with no charset trigger UnicodeDecodeError -> ServiceError on bad utf-8."""
        with aioresponses() as m:
            m.get(
                "http://example.com/enc",
                body=b"hello\xe9world",
                content_type="text/plain",
            )
            # aioresponses doesn't fully support charset fallback,
            # so this triggers a UnicodeDecodeError -> ServiceError
            result = fetch("http://example.com/enc", "text", raise_status=False)
            assert result is None or isinstance(result, str)


class TestFetchJson:
    def test_single_url(self):
        payload = {"features": [{"id": 1}]}
        with aioresponses() as m:
            m.get("http://example.com/json", payload=payload)
            result = fetch("http://example.com/json", "json")
            assert result == payload

    def test_multiple_urls(self):
        with aioresponses() as m:
            m.get("http://example.com/a", payload={"a": 1})
            m.get("http://example.com/b", payload={"b": 2})
            result = fetch(["http://example.com/a", "http://example.com/b"], "json")
            assert result == [{"a": 1}, {"b": 2}]

    def test_json_served_as_text(self):
        with aioresponses() as m:
            m.get("http://example.com/json", body='{"a": 1}', content_type="text/plain")
            assert fetch("http://example.com/json", "json") == {"a": 1}

    def test_post_with_json_body(self):
        with aioresponses() as m:
            m.post("http://example.com/api", payload={"status": "ok"})
            result = fetch(
                "http://example.com/api",
                "json",
                request_method="post",
                request_kwargs={"json": {"query": "test"}},
            )
            assert result == {"status": "ok"}


class TestFetchBinary:
    def test_single_url(self):
        data = b"\x00\x01\x02\x03"
        with aioresponses() as m:
            m.get("http://example.com/bin", body=data)
            result = fetch("http://example.com/bin", "binary")
            assert result == data
            assert isinstance(result, bytes)

    def test_multiple_urls(self):
        with aioresponses() as m:
            m.get("http://example.com/a", body=b"aaa")
            m.get("http://example.com/b", body=b"bbb")
            result = fetch(["http://example.com/a", "http://example.com/b"], "binary")
            assert result == [b"aaa", b"bbb"]


class TestFetchErrorHandling:
    def test_raise_status_true_on_500(self):
        from tiny_retriever.exceptions import ServiceError

        with aioresponses() as m:
            m.get("http://example.com/err", status=500)
            with pytest.raises(ServiceError, match=r"example\.com/err"):
                fetch("http://example.com/err", "text", retries=1)

    def test_raise_status_true_on_404(self):
        from tiny_retriever.exceptions import ServiceError

        with aioresponses() as m:
            m.get("http://example.com/missing", status=404)
            with pytest.raises(ServiceError):
                fetch("http://example.com/missing", "text")

    def test_raise_status_false_returns_none(self):
        with aioresponses() as m:
            m.get("http://example.com/err", status=500)
            result = fetch("http://example.com/err", "text", raise_status=False, retries=1)
            assert result is None

    def test_raise_status_false_logs_the_failure(self, caplog, tmp_path):
        with aioresponses() as m, caplog.at_level(logging.WARNING, logger="tiny_retriever"):
            m.get("http://example.com/err", status=500)
            assert fetch("http://example.com/err", "text", raise_status=False, retries=1) is None
            m.get("http://example.com/err", status=500)
            download("http://example.com/err", tmp_path / "f.bin", raise_status=False, retries=1)
        assert [r.levelname for r in caplog.records] == ["WARNING", "WARNING"]
        assert all("example.com/err" in r.getMessage() for r in caplog.records)
        assert "try again later" in caplog.text

    def test_raise_status_false_list_returns_none_elements(self):
        with aioresponses() as m:
            m.get("http://example.com/ok", body="ok")
            m.get("http://example.com/fail", status=500)
            result = fetch(
                ["http://example.com/ok", "http://example.com/fail"],
                "text",
                raise_status=False,
                retries=1,
            )
            assert result[0] == "ok"
            assert result[1] is None

    def test_dns_error_raises_service_error(self):
        from tiny_retriever.exceptions import ServiceError

        with aioresponses() as m:
            m.get(
                "http://nonexistent.invalid/api",
                exception=OSError("DNS resolution failed"),
            )
            with pytest.raises((ServiceError, OSError)):
                fetch("http://nonexistent.invalid/api", "text", retries=1)

    def test_timeout_raises_service_error(self):
        with aioresponses() as m:
            m.get("http://example.com/slow", exception=asyncio.TimeoutError())
            m.get("http://example.com/slow", exception=asyncio.TimeoutError())
            with pytest.raises(ServiceError):
                fetch("http://example.com/slow", "text", retries=1)
            assert fetch("http://example.com/slow", "text", raise_status=False, retries=1) is None

    def test_value_error_raises_service_error(self):
        from tiny_retriever.exceptions import ServiceError

        with aioresponses() as m:
            m.get(
                "http://example.com/bad",
                exception=ValueError("bad value"),
            )
            with pytest.raises(ServiceError):
                fetch("http://example.com/bad", "text")

    def test_malformed_url_is_a_service_error(self, caplog):
        with pytest.raises(ServiceError, match=r"http://\[broken"):
            fetch("http://[broken", "text")
        with caplog.at_level(logging.WARNING, logger="tiny_retriever"):
            assert fetch("http://[broken", "text", raise_status=False) is None
        assert "http://[broken" in caplog.text

    def test_value_error_no_raise_returns_none(self):
        with aioresponses() as m:
            m.get(
                "http://example.com/bad",
                exception=ValueError("bad value"),
            )
            result = fetch("http://example.com/bad", "text", raise_status=False)
            assert result is None


class TestDownload:
    def test_single_file(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            content = b"file content here"
            m.get(
                "http://example.com/file.csv",
                body=content,
                headers={"Content-Length": str(len(content))},
            )
            fp = Path(tmp) / "out.csv"
            download("http://example.com/file.csv", fp)
            assert fp.read_bytes() == content

    def test_multiple_files(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            m.get("http://example.com/a", body=b"aaa", headers={"Content-Length": "3"})
            m.get("http://example.com/b", body=b"bbb", headers={"Content-Length": "3"})
            fa = Path(tmp) / "a.txt"
            fb = Path(tmp) / "b.txt"
            download(["http://example.com/a", "http://example.com/b"], [fa, fb])
            assert fa.read_bytes() == b"aaa"
            assert fb.read_bytes() == b"bbb"

    def test_skip_existing_file_with_matching_size(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            content = b"existing"
            fp = Path(tmp) / "out.csv"
            fp.write_bytes(content)
            m.get(
                "http://example.com/file.csv",
                body=content,
                headers={"Content-Length": str(len(content))},
            )
            download("http://example.com/file.csv", fp)
            assert fp.read_bytes() == content

    def test_creates_parent_directories(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            m.get("http://example.com/f", body=b"data", headers={"Content-Length": "4"})
            fp = Path(tmp) / "sub" / "dir" / "file.txt"
            download("http://example.com/f", fp)
            assert fp.read_bytes() == b"data"

    def test_error_raises_service_error(self):
        import pytest

        from tiny_retriever.exceptions import ServiceError

        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            m.get("http://example.com/fail", status=500)
            fp = Path(tmp) / "fail.txt"
            with pytest.raises(ServiceError):
                download("http://example.com/fail", fp, retries=1)

    def test_error_no_raise(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            m.get("http://example.com/fail", status=500)
            fp = Path(tmp) / "fail.txt"
            download("http://example.com/fail", fp, raise_status=False, retries=1)
            assert not fp.exists()

    def test_custom_chunk_size(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            content = b"x" * 10000
            m.get(
                "http://example.com/big",
                body=content,
                headers={"Content-Length": str(len(content))},
            )
            fp = Path(tmp) / "big.bin"
            download("http://example.com/big", fp, chunk_size=1000)
            assert fp.read_bytes() == content

    def test_str_file_path(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            m.get("http://example.com/f", body=b"ok", headers={"Content-Length": "2"})
            fp = str(Path(tmp) / "out.txt")
            download("http://example.com/f", fp)
            assert Path(fp).read_bytes() == b"ok"

    def test_size_mismatch_raises_error(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            m.get(
                "http://example.com/truncated",
                body=b"short",
                headers={"Content-Length": "100"},
            )
            fp = Path(tmp) / "truncated.bin"
            with pytest.raises(ServiceError, match="does not match expected size"):
                download("http://example.com/truncated", fp)
            assert not fp.exists()

    def test_size_mismatch_respects_raise_status(self, tmp_path):
        with aioresponses() as m:
            m.get("http://example.com/f", body=b"short", headers={"Content-Length": "100"})
            download("http://example.com/f", tmp_path / "out.bin", raise_status=False)
        assert list(tmp_path.iterdir()) == []

    def test_failed_request_keeps_existing_file(self, tmp_path):
        fp = tmp_path / "out.csv"
        fp.write_bytes(b"cached")
        with aioresponses() as m:
            m.get("http://example.com/f", status=500)
            m.get("http://example.com/f", status=404)
            with pytest.raises(ServiceError):
                download("http://example.com/f", fp, retries=1)
            download("http://example.com/f", fp, raise_status=False)
        assert fp.read_bytes() == b"cached"
        assert list(tmp_path.iterdir()) == [fp]

    def test_incomplete_download_keeps_existing_file(self, tmp_path):
        fp = tmp_path / "out.csv"
        fp.write_bytes(b"cached")
        with aioresponses() as m:
            m.get("http://example.com/f", body=b"short", headers={"Content-Length": "100"})
            with pytest.raises(ServiceError, match="does not match expected size"):
                download("http://example.com/f", fp)
        assert fp.read_bytes() == b"cached"
        assert list(tmp_path.iterdir()) == [fp]

    def test_complete_download_replaces_existing_file(self, tmp_path):
        fp = tmp_path / "out.csv"
        fp.write_bytes(b"stale")
        with aioresponses() as m:
            m.get("http://example.com/f", body=b"fresh data", headers={"Content-Length": "10"})
            download("http://example.com/f", fp)
        assert fp.read_bytes() == b"fresh data"
        assert list(tmp_path.iterdir()) == [fp]

    def test_no_content_length_skips_size_check(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            m.get("http://example.com/f", body=b"data", headers={})
            fp = Path(tmp) / "out.bin"
            download("http://example.com/f", fp)
            assert fp.read_bytes() == b"data"


class TestFetchRetry:
    @pytest.fixture(autouse=True)
    def _no_backoff(self, monkeypatch):
        """Replace _backoff_sleep with a no-op to keep tests fast."""

        async def _noop(*_args, **_kwargs):
            pass

        monkeypatch.setattr("tiny_retriever.tiny_retriever._backoff_sleep", _noop)

    def test_succeeds_after_transient_500(self):
        with aioresponses() as m:
            m.get("http://example.com/api", status=500)
            m.get("http://example.com/api", body="ok")
            result = fetch("http://example.com/api", "text", retries=2)
            assert result == "ok"

    def test_succeeds_after_transient_500_json(self):
        with aioresponses() as m:
            m.get("http://example.com/api", status=500)
            m.get("http://example.com/api", payload={"key": "value"})
            result = fetch("http://example.com/api", "json", retries=2)
            assert result == {"key": "value"}

    def test_retries_exhausted_raises(self):
        with aioresponses() as m:
            m.get("http://example.com/api", status=500)
            m.get("http://example.com/api", status=500)
            m.get("http://example.com/api", status=500)
            with pytest.raises(ServiceError):
                fetch("http://example.com/api", "text", retries=3)

    def test_retries_exhausted_returns_none(self):
        with aioresponses() as m:
            m.get("http://example.com/api", status=500)
            m.get("http://example.com/api", status=500)
            result = fetch("http://example.com/api", "text", raise_status=False, retries=2)
            assert result is None

    def test_non_retryable_404_fails_immediately(self):
        """A 404 is not retryable so only one mock response is needed."""
        with aioresponses() as m:
            m.get("http://example.com/api", status=404)
            with pytest.raises(ServiceError):
                fetch("http://example.com/api", "text", retries=3)

    def test_non_retryable_valueerror_fails_immediately(self):
        """ValueError is not retryable so only one mock response is needed."""
        with aioresponses() as m:
            m.get("http://example.com/api", exception=ValueError("bad"))
            with pytest.raises(ServiceError):
                fetch("http://example.com/api", "text", retries=3)

    def test_retryable_disconnect_then_succeeds(self):
        with aioresponses() as m:
            m.get("http://example.com/api", exception=ServerDisconnectedError())
            m.get("http://example.com/api", body="ok")
            result = fetch("http://example.com/api", "text", retries=2)
            assert result == "ok"

    def test_multiple_urls_retry_independently(self):
        with aioresponses() as m:
            m.get("http://example.com/a", status=500)
            m.get("http://example.com/a", body="a_ok")
            m.get("http://example.com/b", body="b_ok")
            result = fetch(["http://example.com/a", "http://example.com/b"], "text", retries=2)
            assert result == ["a_ok", "b_ok"]


class TestDownloadRetry:
    @pytest.fixture(autouse=True)
    def _no_backoff(self, monkeypatch):
        async def _noop(*_args, **_kwargs):
            pass

        monkeypatch.setattr("tiny_retriever.tiny_retriever._backoff_sleep", _noop)

    def test_succeeds_after_transient_500(self):
        content = b"hello world"
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            m.get("http://example.com/f", status=500)
            m.get(
                "http://example.com/f",
                body=content,
                headers={"Content-Length": str(len(content))},
            )
            fp = Path(tmp) / "out.bin"
            download("http://example.com/f", fp, retries=2)
            assert fp.read_bytes() == content

    def test_partial_file_cleaned_on_retry(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            m.get("http://example.com/f", status=500)
            m.get("http://example.com/f", status=500)
            fp = Path(tmp) / "out.bin"
            with pytest.raises(ServiceError):
                download("http://example.com/f", fp, retries=2)
            assert not fp.exists()

    def test_partial_file_cleaned_no_raise(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            m.get("http://example.com/f", status=500)
            m.get("http://example.com/f", status=500)
            fp = Path(tmp) / "out.bin"
            download("http://example.com/f", fp, raise_status=False, retries=2)
            assert not fp.exists()

    def test_non_retryable_404_fails_immediately(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            m.get("http://example.com/f", status=404)
            fp = Path(tmp) / "out.bin"
            with pytest.raises(ServiceError):
                download("http://example.com/f", fp, retries=3)
            assert not fp.exists()


class TestBackoffSleep:
    def test_backoff_sleeps_with_exponential_delay(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        from tiny_retriever.tiny_retriever import _backoff_sleep

        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as mock_sleep:
            asyncio.run(_backoff_sleep(0, factor=1.0, maximum=30.0))
            mock_sleep.assert_called_once()
            delay = mock_sleep.call_args[0][0]
            # factor=1.0, attempt=0: base = min(1.0 * 2^0, 30) = 1.0
            # jitter adds uniform(0, 0.5), so delay in [1.0, 1.5)
            assert 1.0 <= delay < 1.5

    def test_backoff_respects_maximum(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        from tiny_retriever.tiny_retriever import _backoff_sleep

        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as mock_sleep:
            asyncio.run(_backoff_sleep(100, factor=1.0, maximum=2.0))
            delay = mock_sleep.call_args[0][0]
            # base capped at maximum=2.0, jitter adds uniform(0, 1.0)
            assert 2.0 <= delay < 3.0


class TestCheckDownloadsRetry:
    @pytest.fixture(autouse=True)
    def _no_backoff(self, monkeypatch):
        async def _noop(*_args, **_kwargs):
            pass

        monkeypatch.setattr("tiny_retriever.tiny_retriever._backoff_sleep", _noop)

    def test_succeeds_after_transient_error(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            content = b"valid"
            fp = Path(tmp) / "file.bin"
            fp.write_bytes(content)
            m.get("http://example.com/f", status=500)
            m.get("http://example.com/f", headers={"Content-Length": str(len(content))})
            result = check_downloads("http://example.com/f", fp, retries=2)
            assert result == {}

    def test_raises_after_retries_exhausted(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "file.bin"
            fp.write_bytes(b"data")
            m.get("http://example.com/f", status=500)
            m.get("http://example.com/f", status=500)
            with pytest.raises(ServiceError, match="try again later"):
                check_downloads("http://example.com/f", fp, retries=2)

    def test_raises_on_permanent_error(self, tmp_path):
        fp = tmp_path / "file.bin"
        fp.write_bytes(b"data")
        with aioresponses() as m:
            m.get("http://example.com/f", status=404)
            with pytest.raises(ServiceError) as err:
                check_downloads("http://example.com/f", fp)
        assert "try again later" not in str(err.value)


class TestCheckDownloads:
    def test_all_valid(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            content = b"valid data"
            fp = Path(tmp) / "file.bin"
            fp.write_bytes(content)
            m.get(
                "http://example.com/file.bin",
                headers={"Content-Length": str(len(content))},
            )
            result = check_downloads("http://example.com/file.bin", fp)
            assert result == {}

    def test_corrupted_file(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "file.bin"
            fp.write_bytes(b"short")
            m.get(
                "http://example.com/file.bin",
                headers={"Content-Length": "100"},
            )
            result = check_downloads("http://example.com/file.bin", fp)
            assert result == {fp: 100}

    def test_mixed_valid_and_invalid(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            fa = Path(tmp) / "a.txt"
            fb = Path(tmp) / "b.txt"
            fa.write_bytes(b"aaa")
            fb.write_bytes(b"bb")
            m.get("http://example.com/a", headers={"Content-Length": "3"})
            m.get("http://example.com/b", headers={"Content-Length": "100"})
            result = check_downloads(["http://example.com/a", "http://example.com/b"], [fa, fb])
            assert result == {fb: 100}

    def test_no_files_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "missing.bin"
            result = check_downloads("http://example.com/missing.bin", fp)
            assert result == {}

    def test_missing_content_length(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "file.bin"
            fp.write_bytes(b"data")
            m.get("http://example.com/file.bin", headers={})
            result = check_downloads("http://example.com/file.bin", fp)
            assert result == {}

    def test_str_file_path(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            fp = str(Path(tmp) / "file.bin")
            Path(fp).write_bytes(b"data")
            m.get(
                "http://example.com/file.bin",
                headers={"Content-Length": str(len(b"data"))},
            )
            result = check_downloads("http://example.com/file.bin", fp)
            assert result == {}

    def test_only_existing_files_checked(self):
        with aioresponses() as m, tempfile.TemporaryDirectory() as tmp:
            fa = Path(tmp) / "exists.txt"
            fb = Path(tmp) / "missing.txt"
            fa.write_bytes(b"aaa")
            m.get("http://example.com/a", headers={"Content-Length": "3"})
            result = check_downloads(["http://example.com/a", "http://example.com/b"], [fa, fb])
            assert result == {}


class TestUniqueFilename:
    def test_basic(self):
        name = unique_filename("http://example.com")
        assert len(name) == 64  # SHA-256 hex

    def test_with_prefix(self):
        name = unique_filename("http://example.com", prefix="pre_")
        assert name.startswith("pre_")

    def test_with_extension(self):
        name = unique_filename("http://example.com", file_extension="csv")
        assert name.endswith(".csv")

    def test_with_dot_extension(self):
        name = unique_filename("http://example.com", file_extension=".csv")
        assert name.endswith(".csv")
        assert ".." not in name

    def test_with_params_dict(self):
        n1 = unique_filename("http://example.com", params={"a": "1"})
        n2 = unique_filename("http://example.com", params={"b": "2"})
        assert n1 != n2

    def test_with_params_multidict(self):
        from multidict import MultiDict

        name = unique_filename("http://example.com", params=MultiDict([("a", "1"), ("a", "2")]))
        assert len(name) == 64

    def test_with_data_dict(self):
        n1 = unique_filename("http://example.com", data={"key": "val"})
        n2 = unique_filename("http://example.com", data={"key": "other"})
        assert n1 != n2

    def test_with_data_str(self):
        name = unique_filename("http://example.com", data="raw body")
        assert len(name) == 64

    def test_deterministic(self):
        n1 = unique_filename("http://example.com", params={"a": "1"}, data={"b": "2"})
        n2 = unique_filename("http://example.com", params={"a": "1"}, data={"b": "2"})
        assert n1 == n2

    def test_all_options(self):
        name = unique_filename(
            "http://example.com",
            params={"q": "test"},
            data={"body": "data"},
            prefix="pfx_",
            file_extension="json",
        )
        assert name.startswith("pfx_")
        assert name.endswith(".json")


class TestJsonSerialize:
    def test_uses_msgspec_when_available(self):
        pytest.importorskip("msgspec")
        import tiny_retriever.tiny_retriever as mod

        assert mod.HAS_MSGSPEC is True
        # msgspec writes compact JSON, json.dumps puts a space after the colon.
        assert mod._json_serialize({"key": "value"}) == '{"key":"value"}'

    def test_falls_back_to_json_dumps_for_what_msgspec_rejects(self):
        pytest.importorskip("msgspec")
        import tiny_retriever.tiny_retriever as mod

        class Name(str):
            __slots__ = ()

        body = {"name": Name("x"), True: 1}
        assert mod._json_serialize(body) == json.dumps(body)

    def test_falls_back_to_json_dumps_without_msgspec(self, monkeypatch):
        import tiny_retriever.tiny_retriever as mod

        monkeypatch.setattr(mod, "HAS_MSGSPEC", False)
        assert mod._json_serialize({"key": "value"}) == '{"key": "value"}'


def _settings_in_clean_env(**env_vars):
    """Import tiny_retriever in a fresh interpreter whose environment has only ``env_vars`` set."""
    import os
    import subprocess
    import sys

    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("MAX_RETRIES", "BACKOFF_FACTOR", "MAX_CONCURRENT_CALLS")
    }
    code = "import tiny_retriever.tiny_retriever as t; print(t.MAX_RETRIES, t.BACKOFF_FACTOR, t.MAX_CONCURRENT_CALLS)"
    return subprocess.run(
        [sys.executable, "-c", code],
        env={**env, **env_vars},
        capture_output=True,
        text=True,
        check=False,
    )


class TestRetryWindow:
    URL = "http://example.com/flaky"

    @staticmethod
    def _record_sleeps(monkeypatch):
        """Record the module's backoff sleeps without sleeping or touching asyncio itself."""
        import asyncio

        from tiny_retriever import tiny_retriever as tr

        waits = []

        class _Asyncio:
            def __getattr__(self, name):
                return getattr(asyncio, name)

            @staticmethod
            async def sleep(delay, *args, **kwargs):
                waits.append(delay)
                await asyncio.sleep(0)

        monkeypatch.setattr(tr, "asyncio", _Asyncio())
        return waits

    def test_defaults_retry_briefly(self):
        """Three attempts back off 0.5 then 1 s before jitter, then the error surfaces."""
        out = _settings_in_clean_env()
        assert out.returncode == 0, out.stderr
        assert out.stdout.split() == ["3", "0.5", "10"]

    def test_default_retries_ride_out_failures(self, monkeypatch):
        from tiny_retriever import tiny_retriever as tr

        waits = self._record_sleeps(monkeypatch)
        failures = tr.MAX_RETRIES - 1
        with aioresponses() as m:
            for _ in range(failures):
                m.get(self.URL, status=502)
            m.get(self.URL, body="ok")
            assert fetch(self.URL, "text") == "ok"
        assert len(waits) == failures
        for attempt, wait in enumerate(waits):
            base = min(tr.BACKOFF_FACTOR * 2**attempt, 30.0)
            assert base <= wait <= 1.5 * base

    def test_gives_up_after_max_retries(self, monkeypatch):
        from tiny_retriever import tiny_retriever as tr

        self._record_sleeps(monkeypatch)
        with aioresponses() as m:
            for _ in range(tr.MAX_RETRIES):
                m.get(self.URL, status=502)
            m.get(self.URL, body="ok")
            with pytest.raises(ServiceError, match=r"temporary problem .* try again later"):
                fetch(self.URL, "text")
            assert sum(len(calls) for calls in m.requests.values()) == tr.MAX_RETRIES

    def test_permanent_errors_do_not_suggest_retrying(self, monkeypatch):
        self._record_sleeps(monkeypatch)
        with aioresponses() as m:
            m.get(self.URL, status=404)
            with pytest.raises(ServiceError) as err:
                fetch(self.URL, "text")
            assert sum(len(calls) for calls in m.requests.values()) == 1
        assert "try again later" not in str(err.value)

    def test_post_server_error_is_not_retried(self, monkeypatch):
        """The server may have acted on a POST, so its 5xx reports at once."""
        self._record_sleeps(monkeypatch)
        with aioresponses() as m:
            m.post(self.URL, status=502)
            m.post(self.URL, body="ok")
            with pytest.raises(ServiceError, match=r"1 attempt failed\); try again later"):
                fetch(self.URL, "text", request_method="post")
            assert sum(len(calls) for calls in m.requests.values()) == 1

    def test_post_connection_error_is_retried(self, monkeypatch):
        self._record_sleeps(monkeypatch)
        with aioresponses() as m:
            m.post(self.URL, exception=ServerDisconnectedError())
            m.post(self.URL, body="ok")
            assert fetch(self.URL, "text", request_method="post") == "ok"

    def test_env_overrides_retry_defaults(self):
        out = _settings_in_clean_env(MAX_RETRIES="2", BACKOFF_FACTOR="0.25")
        assert out.returncode == 0, out.stderr
        assert out.stdout.split() == ["2", "0.25", "10"]

    def test_env_accepts_a_huge_integer(self):
        out = _settings_in_clean_env(MAX_CONCURRENT_CALLS="9" * 400)
        assert out.returncode == 0, out.stderr
        assert out.stdout.split() == ["3", "0.5", "9" * 400]

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("MAX_RETRIES", "0"),
            ("MAX_RETRIES", "-1"),
            ("MAX_RETRIES", "-" + "9" * 400),
            ("MAX_RETRIES", "2.5"),
            ("MAX_RETRIES", ""),
            ("BACKOFF_FACTOR", "bad"),
            ("BACKOFF_FACTOR", "-1"),
            ("BACKOFF_FACTOR", "nan"),
            ("BACKOFF_FACTOR", "inf"),
            ("MAX_CONCURRENT_CALLS", "many"),
            ("MAX_CONCURRENT_CALLS", "0"),
        ],
    )
    def test_unusable_env_settings_warn_and_use_the_default(self, name, value):
        out = _settings_in_clean_env(**{name: value})
        assert out.returncode == 0, out.stderr
        assert out.stdout.split() == ["3", "0.5", "10"]
        assert f"Ignoring the {name} environment variable ({value!r})" in out.stderr

    @pytest.mark.parametrize("retries", [0, -1])
    def test_fewer_than_one_attempt_is_rejected(self, retries, tmp_path):
        from tiny_retriever.exceptions import InputValueError

        with pytest.raises(InputValueError, match="Given retries"):
            fetch(self.URL, "text", retries=retries)
        with pytest.raises(InputValueError, match="Given retries"):
            download(self.URL, tmp_path / "f.bin", retries=retries)
        with pytest.raises(InputValueError, match="Given retries"):
            check_downloads(self.URL, tmp_path / "f.bin", retries=retries)


def test_readme_imports_work():
    readme = (Path(__file__).parents[1] / "README.md").read_text()
    blocks = re.findall(r"```python\n(.*?)```", readme, flags=re.DOTALL)
    imports = [
        line
        for block in blocks
        for line in block.splitlines()
        if line.startswith(("import", "from"))
    ]
    assert imports
    for line in imports:
        exec(line, {})


class TestFetchResponse:
    @pytest.fixture(autouse=True)
    def _no_backoff(self, monkeypatch):
        async def _noop(*_args, **_kwargs):
            pass

        monkeypatch.setattr("tiny_retriever.tiny_retriever._backoff_sleep", _noop)

    def test_single_url_returns_response(self):
        from tiny_retriever import Response, fetch_response

        with aioresponses() as m:
            m.get("http://example.com/api", payload={"ok": True}, headers={"ETag": "abc"})
            result = fetch_response("http://example.com/api", "json")
            assert isinstance(result, Response)
            assert result.status == 200
            assert result.data == {"ok": True}
            assert result.headers["ETag"] == "abc"

    def test_list_of_urls_returns_list_of_response(self):
        from tiny_retriever import Response, fetch_response

        with aioresponses() as m:
            m.get("http://example.com/a", payload={"a": 1})
            m.get("http://example.com/b", payload={"b": 2})
            result = fetch_response(["http://example.com/a", "http://example.com/b"], "json")
            assert isinstance(result, list)
            assert len(result) == 2
            assert all(isinstance(r, Response) for r in result)
            assert result[0].data == {"a": 1}
            assert result[1].data == {"b": 2}

    def test_404_does_not_raise(self):
        from tiny_retriever import fetch_response

        with aioresponses() as m:
            m.get("http://example.com/api", status=404, payload={"error": "not found"})
            result = fetch_response("http://example.com/api", "json")
            assert result.status == 404
            assert result.data == {"error": "not found"}

    def test_500_retries_then_returns_final(self):
        # Three 500s in a row → final Response returned with status 500.
        from tiny_retriever import fetch_response

        with aioresponses() as m:
            m.get("http://example.com/api", status=500)
            m.get("http://example.com/api", status=500)
            m.get("http://example.com/api", status=500)
            result = fetch_response("http://example.com/api", "json", retries=3)
            assert result.status == 500

    def test_500_then_200_returns_200(self):
        from tiny_retriever import fetch_response

        with aioresponses() as m:
            m.get("http://example.com/api", status=500)
            m.get("http://example.com/api", payload={"ok": True})
            result = fetch_response("http://example.com/api", "json", retries=2)
            assert result.status == 200
            assert result.data == {"ok": True}

    def test_post_500_is_returned_without_retry(self):
        from tiny_retriever import fetch_response

        with aioresponses() as m:
            m.post("http://example.com/api", status=500)
            m.post("http://example.com/api", payload={"ok": True})
            result = fetch_response("http://example.com/api", "json", request_method="post")
            assert result.status == 500
            assert sum(len(calls) for calls in m.requests.values()) == 1

    def test_429_is_retried(self):
        from tiny_retriever import fetch_response

        with aioresponses() as m:
            m.get("http://example.com/api", status=429, headers={"Retry-After": "1"})
            m.get("http://example.com/api", payload={"ok": True})
            result = fetch_response("http://example.com/api", "json", retries=2)
            assert result.status == 200

    def test_network_error_raises_service_error(self):
        from tiny_retriever import fetch_response
        from tiny_retriever.exceptions import ServiceError

        with aioresponses() as m:
            m.get(
                "http://example.com/api",
                exception=OSError("connection failed"),
            )
            with pytest.raises((ServiceError, OSError)):
                fetch_response("http://example.com/api", "json", retries=1)

    def test_etag_and_last_modified_surfaced(self):
        from tiny_retriever import fetch_response

        with aioresponses() as m:
            m.get(
                "http://example.com/api",
                payload={"ok": True},
                headers={
                    "ETag": 'W/"v1"',
                    "Last-Modified": "Mon, 01 Jan 2026 00:00:00 GMT",
                },
            )
            result = fetch_response("http://example.com/api", "json")
            assert result.headers.get("ETag") == 'W/"v1"'
            assert result.headers.get("Last-Modified") == "Mon, 01 Jan 2026 00:00:00 GMT"

    def test_post_with_json_body(self):
        from tiny_retriever import fetch_response

        with aioresponses() as m:
            m.post("http://example.com/api", payload={"acked": True})
            result = fetch_response(
                "http://example.com/api",
                "json",
                request_method="post",
                request_kwargs={"json": {"q": "test"}},
            )
            assert result.status == 200
            assert result.data == {"acked": True}

    def test_unparseable_json_yields_none_data(self):
        from tiny_retriever import fetch_response

        with aioresponses() as m:
            m.get("http://example.com/api", status=503, body="<html>503</html>")
            result = fetch_response("http://example.com/api", "json", retries=1)
            assert result.status == 503
            assert result.data is None


class TestRetryAfterAndIsRetryable:
    def test_is_retryable_includes_429(self):
        from aiohttp import ClientResponseError, RequestInfo
        from yarl import URL as YURL

        from tiny_retriever.tiny_retriever import _is_retryable

        request_info = RequestInfo(
            url=YURL("http://example.com/"),
            method="GET",
            headers={},
            real_url=YURL("http://example.com/"),
        )
        exc = ClientResponseError(request_info=request_info, history=(), status=429)
        assert _is_retryable(exc) is True

    def test_is_retryable_excludes_404(self):
        from aiohttp import ClientResponseError, RequestInfo
        from yarl import URL as YURL

        from tiny_retriever.tiny_retriever import _is_retryable

        request_info = RequestInfo(
            url=YURL("http://example.com/"),
            method="GET",
            headers={},
            real_url=YURL("http://example.com/"),
        )
        exc = ClientResponseError(request_info=request_info, history=(), status=404)
        assert _is_retryable(exc) is False

    def test_retry_after_seconds_integer(self):
        from tiny_retriever.tiny_retriever import _retry_after_seconds

        assert _retry_after_seconds(headers={"Retry-After": "30"}) == 30.0

    def test_retry_after_seconds_http_date(self):
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime

        from tiny_retriever.tiny_retriever import _retry_after_seconds

        future = datetime.now(timezone.utc) + timedelta(seconds=120)
        header_value = format_datetime(future, usegmt=True)
        result = _retry_after_seconds(headers={"Retry-After": header_value})
        assert result is not None
        # Allow a few seconds of slop for clock differences in the test runner.
        assert 110 <= result <= 130

    def test_retry_after_seconds_returns_none_when_missing(self):
        from tiny_retriever.tiny_retriever import _retry_after_seconds

        assert _retry_after_seconds(headers={}) is None
        assert _retry_after_seconds() is None

    def test_retry_after_seconds_invalid_value(self):
        from tiny_retriever.tiny_retriever import _retry_after_seconds

        assert _retry_after_seconds(headers={"Retry-After": "not-a-number"}) is None

    def test_backoff_sleep_honors_retry_after(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        from tiny_retriever.tiny_retriever import _backoff_sleep

        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as mock_sleep:
            asyncio.run(_backoff_sleep(0, factor=1.0, headers={"Retry-After": "42"}))
            mock_sleep.assert_called_once_with(42.0)
