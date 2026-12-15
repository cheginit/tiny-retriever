# Reviewing tiny-retriever

For every reviewer of a change here, a person or an agent. Read `AGENTS.md` first, and
the `docs/design.md` entries the change touches.

## What failure looks like here

1. **A file lies.** A download publishes a truncated, mixed, or stale file, or replaces
    a good target after a failure: a range written outside its span, a 200 body mixed
    with 206 bodies, two versions of a file assembled, or a size check skipped (D-05,
    D-09, L-02, L-03).
1. **A caller hammers a service.** A path skips its host slot, retries what D-03 says
    not to (a timeout, a POST's 5xx), or ignores `Retry-After`, and a rate-limited
    service throttles or bans the caller (D-03, D-04).
1. **An error changes shape.** A local file error becomes a `ServiceError`, loses its
    identity, or gets retried; a transient failure stops saying to try again later; a
    `raise_status=False` failure goes unlogged (D-03, D-07, L-01).
1. **A thread or file leaks.** A cancelled or interrupted call leaves a `.part` file, an
    open handle, or a task running on the loop thread (D-02, D-05).
1. **The public surface moves silently.** A public name or signature changes without the
    `.pyi` stub, or a name is removed without a release that first raises a
    `DeprecationWarning`.
1. **A claim outruns its test.** A docstring or design-record sentence states behavior
    that no test pins.

## Out of scope

- `pixi.lock`, notebook outputs in `docs/examples/*.ipynb`, and generated docs pages.
- Anything the gate already enforces: ruff with `select = ["ALL"]`, pyright strict on
    `src/` and `docs/examples/`, mdformat, codespell, vulture.
- Accepted entries in `docs/design.md`. Challenge one only with evidence or a
    consequence the entry does not account for.

## How to report

- Each finding names the file and line, the input or state that triggers it, and what
    goes wrong. A guess from a name is no finding.
- Mark each finding verified (you read the code or ran a probe) or inferred.
- Tag each one important, nit, or pre-existing (present before this change). Report at
    most three nits.
- Report the class of a bug: when one site has it, list every site that does, so one fix
    round covers them.
- Open with the count, "N findings (I important, P pre-existing)", and say "No findings"
    when there are none.
- Close with what the review did not check: files skipped, tests not run, paths not
    executed.
- On a re-review, give a fixed or still-open verdict on each earlier finding first,
    review only the new diff, and repeat no finding already answered.

## Depth

Match the depth to what a missed bug would cost:

| Change touches                                                                    | Review                                      |
| --------------------------------------------------------------------------------- | ------------------------------------------- |
| Only docs, `pixi.lock`, pre-commit revisions, or tests                            | CI only                                     |
| Other code in `src/` or `scripts/`                                                | A review of the diff                        |
| The retry loop, the download path, the loop thread, the exports, or the workflows | A review of the whole project at the change |

After three review rounds on one change, stop and reconsider the approach before a
fourth.
