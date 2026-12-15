`fetch_response()` starts each request's timeout once the request gets one of its host's
`limit_per_host` slots, so a large batch no longer times out requests still waiting for
a connection.
