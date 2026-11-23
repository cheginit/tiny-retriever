from __future__ import annotations

import asyncio
import importlib
import signal
import sys
import threading
import warnings
from concurrent.futures import ThreadPoolExecutor

import pytest

from tiny_retriever.tiny_retriever import _AsyncLoopThread, _run_in_event_loop


def test_singleton_behavior():
    """Test that get_instance always returns the same instance."""
    instance1 = _AsyncLoopThread.get_instance()
    instance2 = _AsyncLoopThread.get_instance()
    assert instance1 is instance2
    assert instance1._running.is_set()
    assert instance1.is_alive()


def test_thread_safety():
    """Test thread-safe initialization under concurrent access."""

    def get_instance():
        return _AsyncLoopThread.get_instance()

    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = [executor.submit(get_instance) for _ in range(20)]
        instances = [f.result() for f in futures]

    assert all(instance is instances[0] for instance in instances)
    assert instances[0]._running.is_set()


def test_async_operations():
    """Test that the async loop actually works."""
    instance = _AsyncLoopThread.get_instance()

    async def async_task():
        await asyncio.sleep(0.1)
        return "success"

    future = asyncio.run_coroutine_threadsafe(async_task(), instance.loop)
    result = future.result(timeout=1)
    assert result == "success"


def test_concurrent_async_operations():
    """Test multiple async operations running concurrently."""
    instance = _AsyncLoopThread.get_instance()

    async def async_task(task_id: int) -> str:
        await asyncio.sleep(0.1)
        return f"task_{task_id}"

    futures = [asyncio.run_coroutine_threadsafe(async_task(i), instance.loop) for i in range(5)]

    results = [f.result(timeout=1) for f in futures]
    assert results == [f"task_{i}" for i in range(5)]


def test_cleanup():
    """Test cleanup behavior."""
    instance = _AsyncLoopThread.get_instance()
    assert instance._running.is_set()
    assert instance.is_alive()

    _AsyncLoopThread._cleanup()
    assert not instance._running.is_set()
    assert not instance.is_alive()

    new_instance = _AsyncLoopThread.get_instance()
    assert new_instance._running.is_set()
    assert new_instance.is_alive()
    assert new_instance is not instance


def test_cleanup_when_no_instance():
    """Test cleanup when no instance exists."""
    _AsyncLoopThread._instance = None
    _AsyncLoopThread._cleanup()  # Should not raise
    assert _AsyncLoopThread._instance is None


def test_stop_when_not_running():
    """Test stop on an already-stopped instance."""
    instance = _AsyncLoopThread.get_instance()
    instance.stop()
    assert not instance._running.is_set()
    # Calling stop again should be a no-op
    instance.stop()
    assert not instance._running.is_set()


def test_stop_and_restart():
    """Test stopping and restarting the thread."""
    instance1 = _AsyncLoopThread.get_instance()
    assert instance1._running.is_set()
    assert instance1.is_alive()

    instance1.stop()
    assert not instance1._running.is_set()
    assert not instance1.is_alive()

    instance2 = _AsyncLoopThread.get_instance()
    assert instance2._running.is_set()
    assert instance2.is_alive()
    assert instance2 is not instance1

    async def async_task():
        await asyncio.sleep(0.1)
        return "success"

    future = asyncio.run_coroutine_threadsafe(async_task(), instance2.loop)
    result = future.result(timeout=1)
    assert result == "success"


def test_stop_lets_pending_tasks_clean_up():
    instance = _AsyncLoopThread.get_instance()
    started, cleaned = threading.Event(), threading.Event()

    async def work():
        started.set()
        try:
            await asyncio.sleep(10)
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    asyncio.run_coroutine_threadsafe(work(), instance.loop)
    assert started.wait(2)
    instance.stop()
    assert cleaned.is_set()


@pytest.mark.skipif(sys.platform == "win32", reason="needs signal.pthread_kill")
def test_interrupted_caller_waits_for_the_cleanup():
    started, cleaned = threading.Event(), threading.Event()

    async def work():
        started.set()
        try:
            await asyncio.sleep(10)
        finally:
            # Cleanup that needs the loop for a while, as closing a session does.
            await asyncio.sleep(0.1)
            cleaned.set()

    def interrupt(main):
        if started.wait(2):
            signal.pthread_kill(main, signal.SIGINT)

    sender = threading.Thread(target=interrupt, args=(threading.get_ident(),))
    sender.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            _run_in_event_loop(work())
    finally:
        sender.join()
    assert cleaned.is_set()


def test_windows_loop_leaves_the_global_policy_alone(monkeypatch):
    """The selector loop comes without the policy call that 3.14 deprecates."""
    import tiny_retriever

    monkeypatch.setattr(asyncio, "WindowsSelectorEventLoopPolicy", object, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        importlib.reload(tiny_retriever)
        loop = _AsyncLoopThread().loop
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
    finally:
        loop.close()


@pytest.fixture(autouse=True)
def cleanup_after_test():
    """Cleanup after each test."""
    yield
    if _AsyncLoopThread._instance is not None:
        _AsyncLoopThread._instance.stop()
    _AsyncLoopThread._instance = None
