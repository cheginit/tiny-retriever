# pyright: reportArgumentType=false
from __future__ import annotations

import hashlib
import json

import pytest
from multidict import MultiDict

from tiny_retriever import unique_filename
from tiny_retriever.exceptions import InputTypeError


def _expected(url, query=(), data=None):
    """The name for a URL without its query, the query's sorted pairs, and the data."""
    hash_input = json.dumps(
        [url, [list(q) for q in query], data], sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(hash_input.encode("utf-8")).hexdigest()


def test_generate_filename_basic():
    """Test with minimal valid inputs."""
    url = "https://example.com/api"
    assert unique_filename(url) == _expected(url)


def test_generate_filename_is_stable():
    """Cache names must not change by accident."""
    name = unique_filename("https://example.com/api", params={"b": "2", "a": "1"}, data="x")
    assert name == "c8a42448b2199dd89778cab9caf3e6f0ba61d0a6f51036e61ae452f03535b49c"


def test_generate_filename_with_params():
    """Test with query parameters."""
    url = "https://example.com/api"
    params = {"key1": "value1", "key2": "value2"}
    expected = _expected(url, [("key1", "value1"), ("key2", "value2")])
    assert unique_filename(url, params=params) == expected


def test_generate_filename_with_data():
    """Test with data."""
    url = "https://example.com/api"
    data = {"field1": "value1", "field2": "value2"}
    assert unique_filename(url, data=data) == _expected(url, data=data)


def test_generate_filename_with_prefix_and_suffix():
    """Test with custom prefix and suffix."""
    url = "https://example.com/api"
    prefix = "test_prefix_"
    suffix = "json"
    assert (
        unique_filename(url, prefix=prefix, file_extension=suffix)
        == f"{prefix}{_expected(url)}.json"
    )


def test_generate_filename_strip_suffix_dot():
    """Test that leading dot in suffix is handled."""
    url = "https://example.com/api"
    suffix = ".json"
    assert unique_filename(url, file_extension=suffix) == f"{_expected(url)}.json"


def test_generate_filename_with_invalid_params():
    """Test invalid params type raises exception."""
    url = "https://example.com/api"
    invalid_params = ["invalid", "list"]
    with pytest.raises(InputTypeError) as excinfo:
        unique_filename(url, params=invalid_params)
    assert "dict or multidict.MultiDict" in str(excinfo.value)


def test_generate_filename_with_invalid_data():
    """Test invalid data type raises exception."""
    url = "https://example.com/api"
    invalid_data = ["invalid", "list"]
    with pytest.raises(InputTypeError) as excinfo:
        unique_filename(url, data=invalid_data)
    assert "dict or str" in str(excinfo.value)


def test_generate_filename_with_empty_data_and_params():
    """Empty data and params name the same file as none."""
    url = "https://example.com/api"
    assert unique_filename(url, params=None, data=None) == _expected(url)
    assert unique_filename(url, params={}, data="") == _expected(url)


def test_generate_filename_with_multidict_params():
    """Test with multidict parameters."""
    url = "https://example.com/api"
    params = MultiDict({"key1": "value1", "key2": "value2"})
    expected = _expected(url, [("key1", "value1"), ("key2", "value2")])
    assert unique_filename(url, params=params) == expected


def test_generate_filename_with_empty_prefix():
    """Test with an empty prefix."""
    url = "https://example.com/api"
    assert unique_filename(url, prefix="") == _expected(url)


def test_generate_filename_with_edge_case_inputs():
    """Test edge cases like empty strings and special characters."""
    params = {"": ""}
    data = {"": ""}
    name = unique_filename("", params=params, data=data, prefix="", file_extension=".")
    assert name == _expected("", [("", "")], data)


def test_generate_filename_adds_params_to_url_query():
    """Params add to the URL's own query, so distinct requests get distinct names."""
    url = "https://example.com/api"
    name = unique_filename(f"{url}?x=1", params={"a": "1"})
    assert name != unique_filename(f"{url}?x=2", params={"a": "1"})
    assert name == unique_filename(f"{url}?x=1&a=1")


def test_generate_filename_with_param_pairs():
    """Params may be (key, value) pairs, as the signature allows."""
    url = "https://example.com/api"
    assert unique_filename(url, params=[("a", "1")]) == unique_filename(url, params={"a": "1"})


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("https://e.com/a", {}, "b"), ("https://e.com/ab", {}, None)),
        (("https://e.com/a", {"x": "1"}, None), ("https://e.com/a?x=1", {}, "x=1")),
        (("https://e.com/a", {"x": "1"}, None), ("https://e.com/a", {}, {"x": "1"})),
        (("https://e.com/a%2Fb", {}, None), ("https://e.com/a/b", {}, None)),
    ],
)
def test_generate_filename_keeps_fields_apart(first, second):
    """Text moved from one field into its neighbor names a different file."""
    names = [unique_filename(u, params=p, data=d) for u, p, d in (first, second)]
    assert names[0] != names[1]


def test_generate_filename_names_one_request_once():
    """Spellings of one request URL share a name."""
    assert unique_filename("https://e.com/a b") == unique_filename("https://e.com/a%20b")
    assert unique_filename("https://e.com") == unique_filename("https://e.com/")
    assert unique_filename("https://e.com?x=1") == unique_filename("https://e.com/?x=1")
    assert unique_filename("https://e.com/a#top") == unique_filename("https://e.com/a")


def test_generate_filename_ignores_key_order():
    url = "https://example.com/api"
    name = unique_filename(url, params={"a": "1", "b": "2"})
    assert name == unique_filename(url, params={"b": "2", "a": "1"})
    assert name == unique_filename(f"{url}?b=2", params={"a": "1"})


def test_generate_filename_keeps_repeated_value_order():
    url = "https://example.com/api"
    first = unique_filename(url, params=[("a", "1"), ("a", "2")])
    assert first != unique_filename(url, params=[("a", "2"), ("a", "1")])


@pytest.mark.parametrize("params", [{"flag": True}, {"key": None}, "a=1", 5])
def test_generate_filename_with_unusable_params(params):
    with pytest.raises(InputTypeError, match="params"):
        unique_filename("https://example.com/api", params=params)
