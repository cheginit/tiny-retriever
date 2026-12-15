# Security policy

## Reporting a vulnerability

Report a vulnerability in `tiny-retriever` through
[private vulnerability reporting](https://github.com/cheginit/tiny-retriever/security/advisories/new),
and keep it out of public issues until a fix is out. Include the version, the steps or
code that reproduce it, and what an attacker gains.

Reports that fit here include a crafted response that makes `fetch()` or `download()`
run code, exhaust memory, or write outside the target path the caller gave, and a
response that makes `download()` publish a file the server did not send.

Problems in the services `tiny-retriever` talks to go to their operators.

## Supported versions

Fixes go to the latest release.
