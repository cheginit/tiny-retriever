from __future__ import annotations

import asyncio
import inspect
import threading
from collections import Counter
from unittest.mock import Mock

import aioresponses.core
import pytest
from aiohttp import ClientResponse, web

if "stream_writer" in inspect.signature(ClientResponse.__init__).parameters:

    class _MockedResponse(ClientResponse):
        # shortcut: aioresponses 0.7.9 omits stream_writer, which aiohttp 3.14 requires;
        # drop once an aioresponses release passes it.
        def __init__(self, *args, **kwargs) -> None:
            kwargs.setdefault("stream_writer", Mock(output_size=0))
            super().__init__(*args, **kwargs)

    aioresponses.core.ClientResponse = _MockedResponse


class LocalServer:
    """An aiohttp server on 127.0.0.1, in its own thread, that routes ``/<name>`` to ``handlers[name]``."""

    async def _dispatch(self, request):
        name = request.match_info["name"]
        self.hits[name] += 1
        return await self.handlers[name](request)

    def __init__(self) -> None:
        self.handlers = {}
        self.hits = Counter()
        self.loop = asyncio.new_event_loop()
        app = web.Application()
        app.router.add_route("*", "/{name}", self._dispatch)
        # Cancel a handler when its client hangs up, so a stalled handler ends with its test.
        self.runner = web.AppRunner(app, handler_cancellation=True, shutdown_timeout=0.1)
        self.loop.run_until_complete(self.runner.setup())
        self.loop.run_until_complete(web.TCPSite(self.runner, "127.0.0.1", 0).start())
        self.port = self.runner.addresses[0][1]
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def url(self, name):
        return f"http://127.0.0.1:{self.port}/{name}"

    def close(self):
        asyncio.run_coroutine_threadsafe(self.runner.cleanup(), self.loop).result()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join()
        self.loop.close()


@pytest.fixture(scope="session")
def _local_server():
    server = LocalServer()
    yield server
    server.close()


@pytest.fixture
def server(_local_server):
    """The shared local server, with no handlers and zero hits."""
    _local_server.handlers.clear()
    _local_server.hits.clear()
    return _local_server
