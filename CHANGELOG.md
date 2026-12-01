# Changelog

All notable changes to this project will be documented in this file. The format is based
on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.4.0] - 2026-12-01

### Added

- Widen the default retry window and read it from the environment
- Give ServiceError the HTTP status and the start of the error body
- Retry 429 responses and honor Retry-After
- Add fetch_response to return status and headers for any HTTP status

### Changed

- Run fetch, download, and check_downloads through one retry loop
- Sort the local test server methods
- Drop a no-op wait from the loop thread stop

### Fixed

- Reject unusable retry settings and attempt counts below one
- Default to three attempts and tell the caller a transient failure is worth retrying
    later
- Download to a .part file so a failed request keeps the existing file
- Retry dropped connections and cut-off bodies, and fail fast on TLS and local file
    errors
- Report a timeout after one attempt and say how long it waited
- Start the request timeout once a per-host slot is free
- Raise ServiceError when check_downloads cannot get a remote size
- Ask for uncompressed bodies when downloading and checking sizes
- Log the failures that raise_status=False turns into None
- Cancel the requests when the caller is interrupted
- Cancel the rest of a batch when one request fails
- Reject one request_kwargs dict for several URLs
- Add unique_filename params to the URL's own query
- Decode JSON responses whatever their mimetype
- Decode text without a declared charset as UTF-8 before latin1
- Accept yarl.URL in fetch as its annotation says
- Reject request_kwargs keys that fetch sets, and accept a generator of dicts
- Accept (key, value) pairs as unique_filename params and reject unusable values
- Reject a directory as a download target before any request
- Let a download that keeps receiving data run past its timeout
- Validate MAX_CONCURRENT_CALLS like the other settings and document it as per call
- Make the Windows selector loop directly instead of setting the deprecated global
    policy
- Type JSON results as any JSON value and drop a stale stub header
- Let ServiceError survive pickling and expose its url
- Report a malformed URL as a ServiceError that raise_status=False logs
- Treat limit_per_host=0 as no per-host limit, as aiohttp does
- Do not call a certificate fingerprint mismatch temporary
- Keep the HTTP status when the error body fails to arrive
- Send each download and size-check attempt once
- Stream each download attempt to its own temporary file and keep the target mode
- Open the temporary file without creating it, so a cancelled open leaves nothing
- Raise errors of local file operations as they are, timeouts included
- Let cancelled work clean up after Ctrl-C and before the loop closes
- Do not retry a 5xx whose error body timed out
- Drop special mode bits when replacing a file and fit long names in the temporary file
- Warn and use the default for an unusable environment setting
- Keep unique_filename fields apart and ignore query key order
- Do not retry a POST request that got a 5xx response
- Stop a huge environment integer from failing the import
- Name files from the encoded URL so an escaped slash keeps its own name
- Give a bare host and its root path one file name
- Retry a download's final replace while Windows holds the target

## [0.3.0] - 2026-03-30

### Added

- Add retry with exponential backoff for transient errors

## [0.2.1] - 2026-02-09

### Added

- Add a new function to check for corrupted download files.

## [0.2.0] - 2026-01-30

### Added

- Rewrite all tests using aioresponses.
- Add support for toggling ssl verification.

## [0.1.3] - 2025-02-20

### Added

- Change the timeout from session to request level.

## [0.1.2] - 2025-02-18

### Fixed

- Make \_AsyncLoopThread a singleton
- More robust handling of thread starting/stopping to avoid issues with other threadsafe
    libraries.

## [0.1.1] - 2025-02-12

### Added

- Check if the input query parameters that are apssed to aiohttp are valid

## [0.1.0] - 2025-02-12

### Added

- Add support for passing a single url/kwargs instead of a list.

### Fixed

- If the input is a single url/kwargs return a response instead of list.

### New Contributors

- @ made their first contribution
- @cheginit made their first contribution

[0.1.1]: https://github.com/cheginit/tiny-retriever/compare/v0.1.0...v0.1.1
[0.1.2]: https://github.com/cheginit/tiny-retriever/compare/v0.1.1...v0.1.2
[0.1.3]: https://github.com/cheginit/tiny-retriever/compare/v0.1.2...v0.1.3
[0.2.0]: https://github.com/cheginit/tiny-retriever/compare/v0.1.3...v0.2.0
[0.2.1]: https://github.com/cheginit/tiny-retriever/compare/v0.2.0...v0.2.1
[0.3.0]: https://github.com/cheginit/tiny-retriever/compare/v0.2.1...v0.3.0
[0.4.0]: https://github.com/cheginit/tiny-retriever/compare/v0.3.0...v0.4.0
