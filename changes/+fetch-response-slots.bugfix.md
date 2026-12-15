`fetch_response()` starts each request's timeout once the request gets one of its host's
`limit_per_host` slots, so a request waiting for a connection to its host no longer
times out before it is sent.
