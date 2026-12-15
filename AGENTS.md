# Contributing

Conventions for human contributors and AI coding agents working in this repository. The
docs site renders this file as its contributing guide. Everyone taking part in the
project follows the
[code of conduct](https://github.com/cheginit/tiny-retriever/blob/main/CODE_OF_CONDUCT.md).

## Project

`tiny-retriever` makes concurrent HTTP requests from synchronous code. `fetch()` returns
text, JSON, or bytes, `fetch_response()` returns the status and headers with the body,
`download()` streams files to disk, `check_downloads()` compares local files with the
remote size, and `unique_filename()` names a file after its query. `README.md` shows the
usage.

The servers it talks to are mostly public geospatial services, often rate-limited. Keep
live requests in tests and examples to a few small ones.

## Design record

`docs/design.md` holds every design decision (`D-`), the lessons from past mistakes
(`L-`), and the open questions (`Q-`), each with its rationale and rejected
alternatives.

- Before designing a component or proposing an alternative to a rule below, search it.
    Do not reopen an accepted decision without evidence it does not already account for.
- When a change makes or reverses a decision, answers a question, or exposes a mistake
    worth not repeating, update `docs/design.md` in the same change, following the rules
    at its top.

## Design rules

One-line summaries of the decisions any code change can break. The IDs point into
`docs/design.md`.

- `aiohttp`, `aiofiles`, `multidict`, and `yarl` are the runtime dependencies; `msgspec`
    encodes JSON request bodies when installed, `json.dumps` otherwise and for what
    msgspec cannot encode (D-01).
- Every public function is blocking and runs its coroutine on one event loop in a daemon
    thread (D-02).
- `fetch()`, `download()`, and `check_downloads()` retry through `_with_retries`: a 429,
    a 5xx except for a POST, a dropped connection, or a cut-off body, with exponential
    backoff; a timeout is never retried (D-03).
- In `fetch()`, `download()`, and `check_downloads()`, every attempt, each byte range
    included, takes one of its host's `limit_per_host` slots before its timeout starts
    (D-04).
- A download streams into its own `.part` file and replaces the target only when
    complete; a failure leaves the target as it was (D-05).
- A local file error reaches the caller as the same exception object, never as
    `ServiceError` (D-07).
- `download(..., parts=N)` never assembles a file from a 200 and a 206, or from a range
    whose ETag differs from the first-byte request's (D-09).
- Python packages come from PyPI, and `pixi.lock` pins no sdist outside
    `scripts/lock_sdists.py`'s `ALLOWED` (D-10).

## Commands

Install [pixi](https://pixi.sh) and run everything through it; each environment is
created on first use. Never call bare `pytest`, `python`, or `pyright`. The environments
install on Linux with glibc 2.28 or newer (pixi's default), on macOS 15 or newer with
Apple Silicon, and on 64-bit Windows.

| Task                       | Command                                     |
| -------------------------- | ------------------------------------------- |
| Lint (pre-commit)          | `pixi r lint`                               |
| Dependency audit           | `pixi r audit`                              |
| Type check                 | `pixi r typecheck`                          |
| Test (3.12)                | `pixi r -e test312 test`                    |
| Test (3.15)                | `pixi r -e test315 test`                    |
| Coverage report / HTML     | `pixi r -e test315 report` / `html`         |
| Run Python                 | `pixi r -e dev python ...`                  |
| Spell check (writes fixes) | `pixi r spell`                              |
| Changelog, preview         | `pixi r -e dev changelog`                   |
| Changelog, build a release | `pixi r -e dev changelog-update v<version>` |
| Docs, strict build         | `pixi r docs`                               |
| Docs, live preview         | `pixi r docs-serve`                         |
| Notebooks, sync and run    | `pixi r nb-run`                             |
| Notebooks, pair a new one  | `pixi r nb-pair`                            |

Environments: `dev`, `test312`, `test315`, `typecheck`, `lint`, `docs`.

A change is done when lint, typecheck, and the tests on test312 and test315, the lowest
and highest supported Pythons, pass, plus `pixi r docs` when it touches `docs/`,
`README.md`, or `zensical.toml`. `.github/workflows/ci.yml` runs the first three, and
`.github/workflows/docs.yml` builds the site on every PR and deploys `main` to GitHub
Pages.

## Code style

- Python >= 3.12, with `from __future__ import annotations` in every file.
- ruff with 100-character lines and `select = ["ALL"]`; pyright in strict mode. Both are
    configured in `pyproject.toml`.
- NumPy-convention docstrings.
- Source in `src/tiny_retriever/`, tests in `tests/`.
- Tests run offline. `tests/test_sockets.py` drives real sockets against the local
    aiohttp server in `tests/conftest.py`; the other tests mock HTTP with
    `aioresponses`.
- `addopts` runs the tests on every core (`-n auto`).

## Gotchas

- `src/tiny_retriever/tiny_retriever.pyi` carries the public signatures and the
    overloads of `fetch()` and `fetch_response()`. A change to a public signature
    updates it too. The pre-commit ruff hook does not check `.pyi` files.
- `MAX_RETRIES`, `BACKOFF_FACTOR`, and `MAX_CONCURRENT_CALLS` are read from the
    environment once, at import. A test that changes them imports the module in a
    subprocess (`tests/test_retriever.py`, `_settings_in_clean_env`).
- `addopts` sets `--cov-append` and coverage runs in parallel mode, so coverage
    accumulates across runs. Delete `.coverage` and any `.coverage.*` files before
    trusting a number.
- pyright checks `src/` and the `docs/examples/*.py` scripts, so a green `typecheck`
    says nothing about `tests/` or the paired `.ipynb` files.
- `pixi r lint` runs vulture at 80% confidence, which catches only unused imports,
    unused function arguments, and unreachable code.
- mdformat rewraps markdown to 88 columns during `pixi r lint`. pre-commit's
    `--all-files` sees only git-tracked files, so `pixi r lint` runs
    `scripts/lint_untracked.py` after it to lint untracked, non-ignored files by name.
- `pixi r lint` also runs `scripts/lock_sdists.py`, which fails when `pixi.lock` pins a
    PyPI sdist outside its `ALLOWED` set. A new sdist gets a platform floor in
    `[tool.pixi.workspace] platforms` or an `ALLOWED` entry with its reason.
- `docs/index.md` only includes `README.md`, and `docs/contributing.md` only includes
    this file. Edit the source files. Links in both must be absolute URLs: a relative
    link resolves against the site, where its target does not exist, and the strict
    build does not catch it.
- Each example in `docs/examples/` is a notebook paired with a jupytext `py:percent`
    script; edit either and commit both, the notebook with its outputs. `pixi r nb-run`
    syncs and executes them in the `dev` environment, which calls the live services.
- `pixi r docs` converts each notebook into a Markdown page beside it without running
    it, so docs builds never call the live services. The generated `.md` files and
    `*_files/` folders are git-ignored, apart from `index.md`.
- Skills live in `.agents/skills/`. `.claude/skills` is a symlink to it for Claude Code,
    which does not read `.agents/`.

## Git

- Conventional Commits: `<type>[optional scope]: <description>`, with type one of
    `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`.
    A breaking change takes `!` after the type or a `BREAKING CHANGE:` footer.
- Subject under 72 characters, imperative mood.
- Every change reaches `main` through a PR from its own branch, named
    `<type>/<short-description>` (`fix/retry-window`).
- PRs fill in `.github/pull_request_template.md`. A PR names the issue it finishes with
    `Closes #N` in its description.
- towncrier builds `CHANGELOG.md` from news fragments. A PR that changes what users see
    adds `changes/<PR number>.<kind>.md` with one entry: what changed, in the user's
    terms, ending with a period. The kinds are `feature`, `breaking`, `deprecation`,
    `bugfix`, `performance`, `doc`, and `internal`. towncrier adds the PR link from the
    file name, and the same text in fragments of several PRs becomes one entry with all
    their links. An entry with no PR is `+<name>.<kind>.md`. A PR that changes nothing
    users see carries the `no changelog` label; the Changelog workflow fails a PR with
    neither. `pixi r -e dev changelog` previews the next section. The release PR adds
    the release summary as `+release.summary.md` and runs
    `pixi r -e dev changelog-update v<version>`, which writes the section dated today
    and deletes the fragments. The release workflow publishes that section as the GitHub
    release notes (`scripts/release_notes.py`).
- `pixi r release v<version> [notes-file]` tags a commit already on `origin/main` and
    pushes that tag, which publishes to PyPI. Run it only when a maintainer asks.

## Writing style

These rules cover code comments, docstrings, commit messages, PR descriptions, issues,
and docs.

- American spelling. Fix British spellings on sight.
- Active voice, present tense, concise.
- Use an em or en dash only when no comma, colon, semicolon, parentheses, or new
    sentence works.
- Be concrete. A number, name, or mechanism beats an abstraction: "handles errors
    robustly" becomes "makes three attempts at a 503 with exponential backoff, then
    raises `ServiceError`".
- No contrastive framing. Say what a thing is and stop, without a negated counterpart
    added for rhythm or emphasis: "the launch is checked rather than trusted" reads "the
    launch is checked". The ban covers "rather than", "not X but Y", "instead of", and
    "X, not Y" in any position. A real either/or, where both options are live and the
    reader needs to know which was picked, stays.
- Keep terms consistent. Once something has a name, reuse it, because a reader takes a
    new word for a new thing.
- Cut filler ("it's worth noting", "in order to", "when it comes to"), puffery ("plays a
    vital role", "stands as a testament"), and closing summaries that restate what came
    before.
- Banned words: delve, foster, empower, streamline, facilitate, cutting-edge, seamless,
    multifaceted, nuanced, intricate, meticulous, paramount, transformative, elevate,
    embark, supercharge.

Comments and commits:

- Comment only what the code does not say: a decision a reader would not guess, or
    behavior a reader would not see from reading it.
- Keep a comment or commit body to a line or two. Cut the rationale to the sentence that
    stops the next reader from undoing the change.
- Comments describe the code as it stands. History ("used to", "the old code", the bug
    that prompted the change) goes in the commit message.

Reviews and reports:

- A code review follows `REVIEW.md`: what failure looks like here, what to skip, how to
    report, and how deep to go.
- Say which claims you checked against the source and which you infer.
- Reserve prose for what changes the conclusion. Minor issues go in a numbered list at
    the end.
