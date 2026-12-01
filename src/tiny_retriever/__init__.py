"""Top-level package for TinyRetriever."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

from tiny_retriever import exceptions
from tiny_retriever.tiny_retriever import (
    Response,
    check_downloads,
    download,
    fetch,
    fetch_response,
    unique_filename,
)

try:
    __version__ = version("tiny_retriever")
except PackageNotFoundError:
    __version__ = "999"

__all__ = [
    "Response",
    "__version__",
    "check_downloads",
    "download",
    "exceptions",
    "fetch",
    "fetch_response",
    "unique_filename",
]
