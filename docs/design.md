# Design decisions

This page records the design decisions behind `tiny-retriever`, the mistakes that shaped
them, and the questions still open. Contributors and coding agents check it before
proposing a design change and update it in the same change that makes or reverses a
decision.

## Maintaining this page

- Search here before deciding. If a decision (`D-`) or lesson (`L-`) covers the case,
    follow it, or argue against it with evidence it does not already account for.
- A new decision gets a `D-` entry with its date. A mistake worth not repeating gets an
    `L-` entry that names the test or CI job catching it, since a comment or a manual
    step fires on nothing.
- Record a decision only when it is hard to reverse: a public name, a wire format, a
    dependency, or a rule other code relies on. A choice that one commit can undo
    without breaking a caller gets no entry.
- To reverse a decision, set the old entry's status to `superseded by D-NN` and keep its
    text.
- An answered question (`Q-`) becomes a `D-` entry, and the question's status becomes
    `answered by D-NN`.
- Some decisions have a one-line summary under "Design rules" in `AGENTS.md`. Update
    that line in the same change.
- Never renumber. New entries take the next free number.
- D-02 to D-08 and D-10 predate this page (release 0.4.0, December 2026) and carry no
    individual dates.

Each decision lists its status, the decision, why, what was rejected, and its limits.

## Scope

`tiny-retriever` makes many HTTP requests to web services, mostly geospatial ones (WFS,
WMS, OGC API, ArcGIS REST, USGS services), from synchronous code. `fetch()` returns
text, JSON, or bytes; `fetch_response()` returns the status and headers with the body;
`download()` streams files to disk; `check_downloads()` compares local files with the
remote size. The servers are often rate-limited and run on constrained infrastructure,
and the callers are scripts and notebooks.

## Decisions

### D-01: Four runtime dependencies and an optional encoder

- **Status:** accepted; optional encoder changed from orjson to msgspec 2026-12-15.
- **Decision:** `aiohttp`, `aiofiles`, `multidict`, and `yarl` are the runtime
    dependencies, with floors at their first Python 3.12 wheels. `msgspec`, installed
    with the `json` extra, encodes JSON request bodies; whatever it cannot encode, such
    as a `str` subclass or a `None` key, goes to the standard library's `json.dumps`.
- **Why:** The package is meant for small installs. msgspec ships wheels for every
    supported Python, including manylinux 2.17 wheels for 3.15, where orjson's need
    glibc 2.39.
- **Rejected:** Decoding JSON responses with msgspec: it rejects the `NaN` that some
    geospatial services return, which the standard library accepts.
- **Limits:** With msgspec, a `datetime` in a request body encodes with a `Z` suffix;
    without it, `json.dumps` raises `TypeError` on a `datetime`.

### D-02: A synchronous API on a dedicated event loop thread

- **Status:** accepted.
- **Decision:** Every public function is blocking. It runs its coroutine on one event
    loop in a daemon thread (`_AsyncLoopThread`), started on first use and stopped at
    exit, and waits for the result.
- **Why:** The callers are scripts and notebooks. A notebook already runs an event loop,
    where `asyncio.run` fails.
- **Rejected:** `nest-asyncio`, which patches the running loop; `asyncio.run` per call.
- **Limits:** If the caller is interrupted (Ctrl-C), the coroutine is cancelled and gets
    up to 5 s to clean up before the call returns.

### D-03: One retry loop with exponential backoff

- **Status:** accepted.
- **Decision:** `fetch()`, `download()`, and `check_downloads()` run each request
    through `_with_retries`. A request gets `retries` attempts (`MAX_RETRIES`, default
    3). A 429, a 5xx (except for a POST), a dropped connection, or a cut-off body is
    retried after `BACKOFF_FACTOR` (default 0.5 s) doubled per attempt, capped at 30 s,
    plus up to 50% jitter; a `Retry-After` header is honored as given. A timeout is not
    retried, since the attempt already waited the full timeout. The last failure raises
    `ServiceError` with the status and the start of the body and, when transient, says
    to try again later. With `raise_status=False`, it logs a warning and the result is
    `None`.
- **Why:** Public services fail briefly and often; a caller should get one clear error
    after a short window and decide when to try again.
- **Rejected:** Retrying a POST's 5xx, since the server may have acted on it; retrying
    TLS and certificate failures, which do not heal.
- **Limits:** `fetch_response()` runs its own loop and returns the last response
    whatever its status.

### D-04: Per-host slots

- **Status:** accepted.
- **Decision:** Each call allows `limit_per_host` requests per host at once (default 4;
    0 means no per-host limit) and `MAX_CONCURRENT_CALLS` in all (default 10). In
    `fetch()`, `download()`, and `check_downloads()`, every attempt, including each byte
    range of a download, takes a slot first, and its timeout starts once it has one.
- **Why:** Rate-limited municipal and government services ban or throttle clients that
    open many connections.
- **Rejected:** A global limit only, which lets one host take every connection.
- **Limits:** `fetch_response()` takes no slot. aiohttp's connector caps its connections
    to the same limits, and its timeout runs while a request waits for one.

### D-05: A download publishes whole files only

- **Status:** accepted; cancellation handling extended 2026-12-15.
- **Decision:** Each attempt streams into its own `<name>.<random>.part` beside the
    target, created with `O_EXCL` and opened without `O_CREAT`. The part replaces the
    target only once complete and checked against `Content-Length`, and the target's
    permission bits carry over. A failed or cancelled download removes its part file and
    leaves an existing target as it was. A cancelled open or close of the part file
    finishes in its thread before the part file is removed.
- **Why:** A half-written file that looks complete is worse than no file; a handle still
    open makes the removal fail on Windows.
- **Rejected:** Writing to the target directly; one fixed `.part` name, which concurrent
    downloads to one path would share.
- **Limits:** A file whose server sends no `Content-Length` is accepted as received.

### D-06: Download timeouts bound the gaps

- **Status:** accepted.
- **Decision:** A download's `timeout` (default 600 s) bounds the connection and the
    wait for each chunk; a download that keeps receiving data has no overall limit.
    `fetch()` uses an overall request timeout (default 120 s).
- **Why:** Large files on slow links take longer than any fixed total.

### D-07: Local file errors raise as they are

- **Status:** accepted; identity on Python 3.12 restored 2026-12-15 (L-01).
- **Decision:** An error from a local file operation, such as a full disk or a stalled
    network drive's `TimeoutError`, reaches the caller as the same exception object,
    never as `ServiceError` and never retried. `_local_file_ops` marks such errors, and
    the loop thread hands exceptions back as values so the caller raises the original.
- **Why:** A retry cannot fix a full disk, and a caller handling `OSError` needs the
    real one with its `filename`.

### D-08: Uncompressed bodies for files and sizes

- **Status:** accepted.
- **Decision:** `download()` and `check_downloads()` send `Accept-Encoding: identity`.
- **Why:** `Content-Length` then equals the file size on disk, which the size checks
    rely on.

### D-09: Opt-in byte-range downloads

- **Status:** accepted, 2026-12-15.
- **Decision:** `download(..., parts=N)` asks for the first byte (`Range: bytes=0-0`).
    On a 206 with `Content-Range: bytes 0-0/<total>` and no content encoding, it splits
    the file into `min(parts, total // chunk_size)` ranges, each at least `chunk_size`
    bytes and retried on its own (D-03), all writing through one handle of one part file
    (D-05). Each range carries `If-Range` with a strong ETag, and every 206 must match
    the probe's ETag, weak or strong. A 200, another range, or another ETag stops every
    range and downloads the file as one stream. A range body shorter or longer than its
    range fails without retry. The ranges share `limit_per_host` (D-04).
- **Why:** On a 687 MB S3 object, 16 ranges on 8 connections took 7.8 to 12.5 s against
    15.8 to 23.7 s for one stream. Connections to one server differ in speed several
    times over, so more ranges than connections let fast connections take more of the
    file.
- **Rejected:** Splitting automatically above a size threshold, which costs every
    download an extra request on services that mostly serve small files; a HEAD probe,
    which presigned URLs reject and which proves less than a 206.
- **Limits:** A file the server sends with no ETag can still change between ranges
    without detection when its size stays the same.

### D-10: Python packages from PyPI, wheels only

- **Status:** accepted.
- **Decision:** Python packages come from PyPI. `pixi.lock` pins no sdist outside
    `scripts/lock_sdists.py`'s `ALLOWED`; a package whose wheels need a newer OS gets a
    platform floor in `[tool.pixi.workspace] platforms`.
- **Why:** An sdist compiles on install and fails where no compiler or library is
    present.

### D-11: Python 3.12 and newer

- **Status:** accepted, 2026-12-15.
- **Decision:** `requires-python = ">=3.12"`. CI tests 3.12 and 3.15, the lowest and
    highest supported versions.
- **Why:** The maintainer's call. The code now uses Python 3.12 syntax (PEP 695 type
    parameters), so older versions cannot import it, and the floors in D-01 are the
    dependencies' first 3.12 wheels.

## Lessons

### L-01: Python 3.12 copied a TimeoutError across threads

`asyncio.run_coroutine_threadsafe` rebuilds a `TimeoutError` as it crosses into the
caller's thread on Python 3.12, so a local `TimeoutError` lost its `filename` and cause
(D-07). Python 3.14 does not, and CI then tested 3.10 and 3.14 only. Caught by
`tests/test_sockets.py::TestPermanentErrors::test_local_file_errors_are_not_service_errors`
on `test312`.

### L-02: A long range body overwrote the next range

A range body longer than its range, cut off mid-stream, wrote into the next range; the
retry repaired only its own span, and the file passed the size check (D-09). Caught by
the `long body` case of
`tests/test_sockets.py::TestRanges::test_a_wrong_size_range_fails_and_keeps_the_target`.

### L-03: A weak ETag let two versions mix

The probe dropped weak ETags, so a file that changed between ranges was assembled from
both versions (D-09). Caught by the `weak ETag` case of
`tests/test_sockets.py::TestRanges::test_a_file_that_changes_mid_download_is_fetched_whole_again`.

## Open questions

None yet.
