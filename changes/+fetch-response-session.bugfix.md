`fetch_response()` decodes text without a declared charset as UTF-8 before Latin-1,
sends each attempt once, and cancels the rest of its batch when one request fails, as
`fetch()` does.
