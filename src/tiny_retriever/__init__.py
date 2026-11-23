"""Top-level package for TinyRetriever."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

from tiny_retriever import exceptions
from tiny_retriever.tiny_retriever import check_downloads, download, fetch, unique_filename

try:
    __version__ = version("tiny_retriever")
except PackageNotFoundError:
    __version__ = "999"

__all__ = [
    "__version__",
    "check_downloads",
    "download",
    "exceptions",
    "fetch",
    "unique_filename",
]
