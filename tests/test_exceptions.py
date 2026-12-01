# pyright: reportMissingParameterType=false,reportArgumentType=false,reportCallIssue=false
from __future__ import annotations

import pickle

import pytest
from aioresponses import aioresponses

from tiny_retriever import check_downloads, download, fetch, unique_filename
from tiny_retriever.exceptions import InputTypeError, InputValueError, ServiceError


class TestInputValidation:
    def test_fetch_invalid_urls_type(self):
        with pytest.raises(InputTypeError, match="Iterable or Sequence"):
            fetch(123, "text")

    def test_fetch_invalid_urls_content(self):
        with pytest.raises(InputTypeError, match="list of str"):
            fetch([1, 2, 3], "text")

    def test_fetch_invalid_return_type(self):
        with pytest.raises(InputValueError, match="Given return_type"):
            fetch(["http://example.com"], "invalid")

    def test_fetch_invalid_request_method(self):
        with pytest.raises(InputValueError, match="Given request_method"):
            fetch(["http://example.com"], "text", request_method="invalid")

    def test_fetch_request_kwargs_length_mismatch(self):
        with pytest.raises(InputTypeError, match="list of the same length as urls"):
            fetch(
                ["http://example.com/1", "http://example.com/2"],
                "text",
                request_kwargs=[{"params": {"a": "1"}}],
            )

    def test_fetch_one_kwargs_dict_for_several_urls(self):
        with aioresponses() as m, pytest.raises(InputTypeError, match="one per URL"):
            m.get("http://example.com/1?a=1", body="first")
            fetch(
                ["http://example.com/1", "http://example.com/2"],
                "text",
                request_kwargs={"params": {"a": "1"}},
            )

    def test_fetch_request_kwargs_not_dict(self):
        with pytest.raises(InputTypeError, match="list of dict"):
            fetch(["http://example.com/1"], "text", request_kwargs=["invalid"])

    def test_fetch_request_kwargs_invalid_keys(self):
        with pytest.raises(InputValueError, match="invalid"):
            fetch(["http://example.com/1"], "text", request_kwargs=[{"invalid": "value"}])

    @pytest.mark.parametrize("key", ["timeout", "method", "str_or_url", "self"])
    def test_fetch_request_kwargs_set_by_fetch(self, key):
        with aioresponses() as m, pytest.raises(InputValueError, match=key):
            m.get("http://example.com/1", body="ok")
            fetch("http://example.com/1", "text", request_kwargs={key: "x"})

    def test_fetch_request_kwargs_generator(self):
        with aioresponses() as m:
            m.get("http://example.com/1?a=1", body="r1")
            m.get("http://example.com/2?b=2", body="r2")
            result = fetch(
                ["http://example.com/1", "http://example.com/2"],
                "text",
                request_kwargs=({"params": p} for p in ({"a": "1"}, {"b": "2"})),
            )
        assert result == ["r1", "r2"]

    def test_download_length_mismatch(self):
        with pytest.raises(InputTypeError, match="lists of the same size"):
            download(["http://example.com/1", "http://example.com/2"], ["file1.txt"])

    def test_download_to_a_directory(self, tmp_path):
        with aioresponses() as m, pytest.raises(InputTypeError, match="directories"):
            m.get("http://example.com/1", body="ok")
            download("http://example.com/1", tmp_path)

    def test_check_downloads_length_mismatch(self):
        with pytest.raises(InputTypeError, match="lists of the same size"):
            check_downloads(["http://example.com/1", "http://example.com/2"], ["file1.txt"])

    def test_unique_filename_invalid_params(self):
        with pytest.raises(InputTypeError, match=r"dict or multidict\.MultiDict"):
            unique_filename("http://example.com", params=["invalid"])

    def test_unique_filename_invalid_data(self):
        with pytest.raises(InputTypeError, match="dict or str"):
            unique_filename("http://example.com", data=["invalid"])


class TestServiceError:
    def test_http_500(self):
        with aioresponses() as m:
            m.get("http://example.com/error", status=500)
            with pytest.raises(ServiceError):
                fetch(["http://example.com/error"], "text", retries=1)

    def test_http_404(self):
        with aioresponses() as m:
            m.get("http://example.com/missing", status=404)
            with pytest.raises(ServiceError):
                fetch(["http://example.com/missing"], "text")

    def test_service_error_message_contains_url(self):
        with aioresponses() as m:
            m.get("http://example.com/fail", status=500)
            with pytest.raises(ServiceError, match=r"example\.com/fail"):
                fetch("http://example.com/fail", "text", retries=1)

    def test_http_error_keeps_status_and_body_excerpt(self):
        body = "Invalid parameter 'foo'" + "x" * 2000
        with aioresponses() as m:
            m.get("http://example.com/bad", status=400, body=body)
            with pytest.raises(ServiceError) as err:
                fetch("http://example.com/bad", "text")
        assert err.value.status == 400
        assert "Invalid parameter 'foo'" in str(err.value)
        assert len(str(err.value)) < 700

    def test_download_http_error(self):
        with aioresponses() as m:
            m.get("http://example.com/file", status=503)
            with pytest.raises(ServiceError):
                download("http://example.com/file", "test_dl_err.txt", retries=1)


class TestExceptionClasses:
    def test_service_error_attrs(self):
        err = ServiceError("connection refused", "http://example.com")
        assert "connection refused" in err.message
        assert "http://example.com" in err.message
        assert err.status is None

    @pytest.mark.parametrize("status", [None, 404])
    def test_service_error_survives_pickling(self, status):
        err = ServiceError("not found", "http://example.com/f", status)
        copy = pickle.loads(pickle.dumps(err))  # nosec B301
        assert type(copy) is ServiceError
        assert (str(copy), copy.message, copy.url, copy.status) == (
            str(err),
            err.message,
            "http://example.com/f",
            status,
        )

    def test_input_value_error_message(self):
        err = InputValueError("method", ("get", "post"))
        assert "method" in err.message
        assert "get" in str(err)

    def test_input_type_error_message(self):
        err = InputTypeError("urls", "list of str")
        assert "urls" in err.message
        assert "list of str" in str(err)
