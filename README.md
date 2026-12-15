# TinyRetriever: HTTP Requests Made Easy

[![PyPi](https://img.shields.io/pypi/v/tiny-retriever.svg)](https://pypi.python.org/pypi/tiny-retriever)
[![Conda Version](https://img.shields.io/conda/vn/conda-forge/tiny-retriever.svg)](https://anaconda.org/conda-forge/tiny-retriever)
[![CodeCov](https://codecov.io/gh/cheginit/tiny-retriever/branch/main/graph/badge.svg)](https://codecov.io/gh/cheginit/tiny-retriever)
[![Python Versions](https://img.shields.io/pypi/pyversions/tiny-retriever.svg)](https://pypi.python.org/pypi/tiny-retriever)

[![Downloads](https://static.pepy.tech/badge/tiny-retriever)](https://pepy.tech/project/tiny-retriever)
[![CodeFactor](https://www.codefactor.io/repository/github/cheginit/tiny-retriever/badge)](https://www.codefactor.io/repository/github/cheginit/tiny-retriever)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit&logoColor=white)](https://github.com/pre-commit/pre-commit)
[![Binder](https://mybinder.org/badge_logo.svg)](https://mybinder.org/v2/gh/cheginit/tiny-retriever/HEAD?labpath=docs%2Fexamples)

TinyRetriever is a lightweight synchronous wrapper for
[AIOHTTP](https://docs.aiohttp.org/en/stable/) that abstracts away the complexities of
making asynchronous HTTP requests. It is designed to be simple, easy to use, and
efficient. TinyRetriever is built on top of AIOHTTP and
[AIOFiles](https://github.com/Tinche/aiofiles), which are popular asynchronous HTTP
client and file management libraries for Python.

📚 Full documentation is available [here](https://cheginit.github.io/tiny-retriever).

## Features

TinyRetriever provides the following features:

- **Concurrent Downloads**: Efficiently download multiple files simultaneously, and a
    large file as several byte ranges at once
- **Flexible Response Types**: Get responses as text, JSON, or binary data
- **Rate Limiting**: Built-in per-host connection limiting to respect server constraints
- **Streaming Support**: Stream large files efficiently with customizable chunk sizes
- **Unique Filenames**: Generate unique filenames based on query parameters
- **Works in Jupyter Notebooks**: Easily use TinyRetriever in Jupyter notebooks without
    any additional setup or dependencies
- **Automatic Retries**: Exponential backoff with jitter for transient errors (5xx,
    failed or dropped connections, cut-off responses)
- **Robust Error Handling**: Optional status raising and comprehensive error messages
- **Performance Optimized**: Uses [`msgspec`](https://github.com/jcrist/msgspec) when
    available for faster JSON serialization

TinyRetriever does not use `nest-asyncio`, instead it creates and manages a dedicated
thread for running the event loop. This allows you to use TinyRetriever in Jupyter
notebooks and other environments where the event loop is already running.

There are four main functions in TinyRetriever:

- `download`: Download files concurrently;
- `check_downloads`: Validate existing downloaded files against remote file sizes;
- `fetch`: Fetch queries concurrently and return responses as text, JSON, or binary;
- `unique_filename`: Generate unique filenames based on query parameters.

## Installation

Choose your preferred installation method:

### Using `pip`

```console
pip install tiny-retriever
```

### Using `micromamba`

```console
micromamba install -c conda-forge tiny-retriever
```

Alternatively, you can use `conda` or `mamba`.

## Quick Start Guide

Please refer to the [documentation](https://cheginit.github.io/tiny-retriever) for
detailed usage instructions and more elaborate examples.

### Downloading Files

```python
from pathlib import Path
import tiny_retriever as terry

urls = ["https://example.com/file1.pdf", "https://example.com/file2.pdf"]
paths = [Path("downloads/file1.pdf"), Path("downloads/file2.pdf")]
# or generate unique filenames
paths = (terry.unique_filename(u) for u in urls)
paths = [Path("downloads", p) for p in paths]

# Download files concurrently
terry.download(urls, paths)
```

Each attempt streams to its own temporary `<name>.<random>.part` file, which replaces
the target only once complete and keeps an existing target's permissions. A failed
download leaves an existing file unchanged, and concurrent downloads to one path each
publish a whole body.

A large file on a server that answers HTTP range requests, such as Amazon S3, downloads
faster as several byte ranges at once. The ranges stream into the same temporary file,
each is retried on its own, and they share the host's `limit_per_host` connections.
Connections to one server can differ in speed several times over, so more ranges than
connections let the fast ones take more of the file and keep a slow one from holding up
the end:

```python
# 16 ranges of at least chunk_size bytes, 8 at a time
terry.download(url, path, parts=16, limit_per_host=8)
```

A file whose server ignores the range, gives no file size, or sends the whole file to a
range request downloads as a single stream instead.

### Fetching Data

```python
urls = ["https://api.example.com/data1", "https://api.example.com/data2"]

# Get JSON responses
json_responses = terry.fetch(urls, "json")

# Get text responses
text_responses = terry.fetch(urls, "text")

# Get binary responses
binary_responses = terry.fetch(urls, "binary")
```

### Validating Downloads

```python
# Check if previously downloaded files match remote sizes
invalid = terry.check_downloads(urls, paths)
if invalid:
    for path, expected_size in invalid.items():
        print(f"{path}: local={path.stat().st_size}, expected={expected_size}")
else:
    print("All files are valid!")
```

`check_downloads` raises `ServiceError` when it cannot get a remote size, and skips a
file whose server sends no `Content-Length`.

### Generate Unique Filenames

```python
url = "https://api.example.com/data"
params = {"key": "value"}

# Generate unique filename based on URL and parameters
filename = terry.unique_filename(url, params=params, file_extension=".json")
```

## Advanced Usage

### Custom Request Parameters

Note that you can also pass a single url and a dictionary of request parameters to the
`fetch` function. The default network related parameters are conservative and can be
modified as needed.

```python
urls = "https://api.example.com/data"
kwargs = {"headers": {"Authorization": "Bearer token"}}

responses = terry.fetch(
    urls,
    return_type="json",
    request_method="post",
    request_kwargs=kwargs,
    limit_per_host=2,
    timeout=30,
)
```

### Error Handling

```python
from tiny_retriever import fetch
from tiny_retriever.exceptions import ServiceError

try:
    responses = fetch(urls, return_type="json", raise_status=True)
except ServiceError as e:
    print(f"Request failed: {e}")
```

For an HTTP error, the message quotes the start of the response body, and `e.status`
holds the status code. `e.status` is `None` when the request got no response. `e.url`
holds the requested URL.

### Retry Configuration

All functions retry transient errors (5xx responses, failed or dropped connections,
cut-off responses) automatically with exponential backoff and jitter. A timeout is
reported as transient without a retry, since the request already waited the full
timeout, and so is a 5xx response to a POST request, since the server may have acted on
it. Other errors, such as 4xx responses and TLS or certificate failures, fail at once,
and local file errors such as a full disk raise as they are. You can control the number
of attempts:

```python
# Retry up to 5 times on transient errors
terry.fetch(urls, "json", retries=5)

# Disable retries
terry.download(urls, paths, retries=1)
```

## Configuration

TinyRetriever can be configured through environment variables and function parameters:

- `MAX_CONCURRENT_CALLS`: Maximum concurrent requests per call (default: 10)
- `MAX_RETRIES`: Attempts per request for transient errors (default: 3)
- `BACKOFF_FACTOR`: Seconds before the first retry, doubling up to 30 (default: 0.5)
- Default chunk size for downloads: 1 MB
- Default timeout: 2 minutes for a fetch request, and 10 minutes for a download to
    connect or to receive its next chunk of data
- Default connections per host: 4, and `limit_per_host=0` sets no per-host limit

The environment variables are read once, when `tiny_retriever` is first imported, and an
unusable value logs a warning and falls back to the default. A request that still fails
with a transient error (5xx, timeout, connection) raises `ServiceError` saying to try
again later.

## Contributing

We welcome contributions! Please see the
[contributing](https://cheginit.github.io/tiny-retriever/CONTRIBUTING/) section for
guidelines and instructions.

## License

This project is licensed under the terms of the MIT license.
