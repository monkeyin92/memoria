from __future__ import annotations

import asyncio
import logging
import struct
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
import websockets
from services.agent.src.observability.metrics import MetricsRegistry
from services.agent.src.providers import doubao_tts, doubao_tts_support
from services.agent.src.providers.cosyvoice_tts import (
    CosyVoiceConfig,
    CosyVoicePool,
)
from services.agent.src.providers.cosyvoice_tts import (
    PooledConnection as CosyVoiceConnection,
)
from services.agent.src.providers.doubao_tts import (
    DoubaoTTSConfig,
    DoubaoTTSPool,
)
from services.agent.src.providers.doubao_tts_support import (
    PooledConnection as DoubaoConnection,
)
from websockets.protocol import State


class FakeWebSocket:
    def __init__(self) -> None:
        self.closed = False
        self.state = State.OPEN

    async def send(self, _payload: object) -> None:
        return None

    async def recv(self) -> bytes:
        connect_id = b"fake-connection"
        payload = b"{}"
        return (
            b"\x11\x94\x10\x00"
            + struct.pack(">iI", doubao_tts.EventType.CONNECTION_STARTED, len(connect_id))
            + connect_id
            + struct.pack(">I", len(payload))
            + payload
        )

    async def close(self) -> None:
        self.closed = True
        self.state = State.CLOSED


def _doubao_pool() -> tuple[DoubaoTTSPool, DoubaoConnection]:
    ws = FakeWebSocket()
    pool = DoubaoTTSPool(
        DoubaoTTSConfig(
            api_key="test",
            speaker="zh_female_shaoergushi_uranus_bigtts",
            pool_size=1,
        )
    )
    return pool, DoubaoConnection(ws=ws, conn_id="doubao-test")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_doubao_pool_reports_active_connections_and_refill_reconnects() -> None:
    pool = DoubaoTTSPool(
        DoubaoTTSConfig(
            api_key="test",
            speaker="zh_female_shaoergushi_uranus_bigtts",
            pool_size=1,
        ),
        metrics=MetricsRegistry(),
    )
    ws = FakeWebSocket()
    conn = DoubaoConnection(ws=ws, conn_id="doubao-test")  # type: ignore[arg-type]
    pool._all[conn.conn_id] = conn
    pool._report_connection_opened(conn)

    assert pool.metrics.get("provider_ws_active", {"provider": "tts"}) == 1

    async def refill() -> None:
        pool._all[conn.conn_id] = conn
        pool._available.put_nowait(conn)
        pool.metrics.inc_provider_ws_reconnect("tts")
        pool._report_connection_opened(conn)

    pool._refill_one = refill
    await pool.discard(conn, reason="error")
    await asyncio.sleep(0)

    assert pool.metrics.get("provider_ws_reconnect_total", {"provider": "tts"}) == 1
    assert pool.metrics.get("provider_ws_active", {"provider": "tts"}) == 1


@pytest.mark.asyncio
async def test_doubao_active_connections_are_aggregated_across_pools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def connect(*_args: object, **_kwargs: object) -> FakeWebSocket:
        return FakeWebSocket()

    monkeypatch.setattr(doubao_tts.websockets, "connect", connect)
    metrics = MetricsRegistry()
    config = DoubaoTTSConfig(
        api_key="test",
        speaker="zh_female_shaoergushi_uranus_bigtts",
        pool_size=1,
    )
    first = DoubaoTTSPool(config, metrics=metrics)
    second = DoubaoTTSPool(config, metrics=metrics)

    await first.warm()
    await second.warm()
    assert metrics.get("provider_ws_active", {"provider": "tts"}) == 2

    await first.aclose()
    assert metrics.get("provider_ws_active", {"provider": "tts"}) == 1
    await second.aclose()
    assert metrics.get("provider_ws_active", {"provider": "tts"}) == 0


@pytest.mark.asyncio
async def test_doubao_release_removes_a_socket_already_marked_closed() -> None:
    metrics = MetricsRegistry()
    pool = DoubaoTTSPool(
        DoubaoTTSConfig(
            api_key="test",
            speaker="zh_female_shaoergushi_uranus_bigtts",
            pool_size=1,
        ),
        metrics=metrics,
    )
    conn = DoubaoConnection(ws=FakeWebSocket(), conn_id="closed")  # type: ignore[arg-type]
    conn.closed = True
    pool._all[conn.conn_id] = conn
    pool._report_connection_opened(conn)

    async def no_refill() -> None:
        return None

    pool._refill_one = no_refill
    await pool.release(conn)

    assert pool._all == {}
    assert metrics.get("provider_ws_active", {"provider": "tts"}) == 0


@pytest.mark.asyncio
async def test_doubao_acquire_replaces_a_server_expired_pooled_connection() -> None:
    metrics = MetricsRegistry()
    pool = DoubaoTTSPool(
        DoubaoTTSConfig(
            api_key="test",
            speaker="zh_female_shaoergushi_uranus_bigtts",
            pool_size=1,
        ),
        metrics=metrics,
    )
    # Doubao closes idle sockets with a 1000 frame; only ws.state records it.
    expired = DoubaoConnection(ws=FakeWebSocket(), conn_id="expired")  # type: ignore[arg-type]
    expired.ws.state = State.CLOSED  # type: ignore[attr-defined]
    replacement = DoubaoConnection(ws=FakeWebSocket(), conn_id="fresh")  # type: ignore[arg-type]
    pool._all[expired.conn_id] = expired
    await pool._available.put(expired)

    async def open_replacement() -> DoubaoConnection:
        pool._all[replacement.conn_id] = replacement
        return replacement

    async def no_refill() -> None:
        return None

    pool._open = open_replacement
    pool._refill_one = no_refill

    acquired = await pool.acquire(wait_s=0)

    assert acquired is replacement
    assert expired.conn_id not in pool._all
    assert metrics.get("tts_connections_discarded_total", {"reason": "expired"}) == 1
    # A retired idle socket is lifecycle, not a provider fault.
    assert pool._breaker.consecutive_failures == 0
    assert pool._breaker.state == "closed"

    await pool.aclose()


def _cosyvoice_pool() -> tuple[CosyVoicePool, CosyVoiceConnection]:
    ws = FakeWebSocket()
    pool = CosyVoicePool(CosyVoiceConfig(api_key="test", ws_url="wss://example.test", pool_size=1))
    return pool, CosyVoiceConnection(ws=ws, conn_id="cosyvoice-test")  # type: ignore[arg-type]


_POOL_FACTORIES: tuple[Callable[[], tuple[Any, Any]], ...] = (
    _doubao_pool,
    _cosyvoice_pool,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("pool_factory", _POOL_FACTORIES)
async def test_cancel_discard_does_not_wait_for_replacement_handshake(
    pool_factory: Callable[[], tuple[Any, Any]],
) -> None:
    pool, conn = pool_factory()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def refill() -> None:
        entered.set()
        await release.wait()

    pool._refill_one = refill
    pool._all[conn.conn_id] = conn
    if hasattr(conn, "session_id"):
        conn.session_id = "session-cancel"

    discard = asyncio.create_task(pool.discard(conn, reason="cancel"))
    await entered.wait()
    await asyncio.sleep(0)
    finished_without_refill = discard.done()
    release.set()
    await discard
    await pool.aclose()

    assert finished_without_refill


@pytest.mark.asyncio
@pytest.mark.parametrize("pool_factory", _POOL_FACTORIES)
async def test_pool_close_waits_for_inflight_acquire_open(
    pool_factory: Callable[[], tuple[Any, Any]],
) -> None:
    pool, conn = pool_factory()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_open() -> Any:
        entered.set()
        await release.wait()
        pool._all[conn.conn_id] = conn
        return conn

    pool._open = slow_open
    acquire = asyncio.create_task(pool.acquire(wait_s=0))
    await entered.wait()
    close = asyncio.create_task(pool.aclose())
    await asyncio.sleep(0)
    waited_for_open = not close.done()
    release.set()
    await asyncio.gather(acquire, close)

    assert waited_for_open
    assert not pool._all
    assert pool.available_approx == 0
    assert conn.ws.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("pool_factory", _POOL_FACTORIES)
async def test_timed_out_acquire_rechecks_queue_before_opening(
    pool_factory: Callable[[], tuple[Any, Any]],
) -> None:
    pool, conn = pool_factory()
    replacement = replace(conn, ws=FakeWebSocket(), conn_id=f"{conn.conn_id}-replacement")

    async def unexpected_open() -> Any:
        raise AssertionError("acquire opened a duplicate connection")

    pool._open = unexpected_open
    pool._all[replacement.conn_id] = replacement
    async with pool._lock:
        acquire = asyncio.create_task(pool.acquire(wait_s=0.001))
        await asyncio.sleep(0.01)
        await pool._available.put(replacement)

    acquired = await acquire
    await pool.release(acquired)
    await pool.aclose()

    assert acquired is replacement


@pytest.mark.asyncio
@pytest.mark.parametrize("pool_factory", _POOL_FACTORIES)
async def test_pool_close_waits_for_inflight_warm_open(
    pool_factory: Callable[[], tuple[Any, Any]],
) -> None:
    pool, conn = pool_factory()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_open() -> Any:
        entered.set()
        await release.wait()
        pool._all[conn.conn_id] = conn
        return conn

    pool._open = slow_open
    warm = asyncio.create_task(pool.warm(1))
    await entered.wait()
    close = asyncio.create_task(pool.aclose())
    await asyncio.sleep(0)
    waited_for_open = not close.done()
    release.set()
    await asyncio.gather(warm, close)

    assert waited_for_open
    assert not pool._all
    assert pool.available_approx == 0
    assert conn.ws.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("pool_factory", _POOL_FACTORIES)
async def test_pool_close_cancels_and_awaits_background_refill(
    pool_factory: Callable[[], tuple[Any, Any]],
) -> None:
    pool, conn = pool_factory()
    entered = asyncio.Event()
    finished = asyncio.Event()

    async def refill() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    pool._refill_one = refill
    pool._all[conn.conn_id] = conn
    await pool.discard(conn, reason="cancel")
    await entered.wait()

    await pool.aclose()

    assert finished.is_set()
    assert not pool._refill_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("pool_factory", _POOL_FACTORIES)
async def test_burst_connection_is_closed_instead_of_becoming_idle(
    pool_factory: Callable[[], tuple[Any, Any]],
) -> None:
    pool, pooled = pool_factory()
    burst = replace(pooled, ws=FakeWebSocket(), conn_id=f"{pooled.conn_id}-burst")
    pool._all[pooled.conn_id] = pooled
    await pool._available.put(pooled)
    held = await pool.acquire(wait_s=0)

    async def open_burst() -> Any:
        pool._all[burst.conn_id] = burst
        return burst

    pool._open = open_burst
    acquired_burst = await pool.acquire(wait_s=0)
    await pool.release(acquired_burst)

    assert acquired_burst is burst
    assert burst.ws.closed
    assert burst.conn_id not in pool._all
    assert pool.available_approx == 0

    await pool.release(held)
    assert pool.available_approx == 1
    await pool.aclose()


@pytest.mark.asyncio
async def test_doubao_cancelled_open_closes_connected_websocket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()

    class HangingWebSocket(FakeWebSocket):
        async def recv(self) -> bytes:
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    ws = HangingWebSocket()

    async def connect(*_args: object, **_kwargs: object) -> HangingWebSocket:
        return ws

    monkeypatch.setattr(doubao_tts.websockets, "connect", connect)
    pool, _ = _doubao_pool()
    warm = asyncio.create_task(pool.warm(1))
    await entered.wait()
    warm.cancel()

    with pytest.raises(asyncio.CancelledError):
        await warm

    assert ws.closed
    await pool.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("pool_factory", _POOL_FACTORIES)
async def test_pool_close_serializes_with_release_enqueue(
    pool_factory: Callable[[], tuple[Any, Any]],
) -> None:
    pool, conn = pool_factory()
    entered = asyncio.Event()
    allow_put = asyncio.Event()
    original_put = pool._available.put

    async def delayed_put(item: Any) -> None:
        entered.set()
        await allow_put.wait()
        await original_put(item)

    pool._available.put = delayed_put
    pool._all[conn.conn_id] = conn
    conn.in_use = True
    release = asyncio.create_task(pool.release(conn))
    await entered.wait()
    close = asyncio.create_task(pool.aclose())
    await asyncio.sleep(0)
    close_waited_for_release = not close.done()
    allow_put.set()
    await asyncio.gather(release, close)

    assert close_waited_for_release
    assert pool.available_approx == 0
    assert conn.ws.closed


def _rejection(status: int) -> Exception:
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    return InvalidStatus(Response(status, "rejected", Headers(), b""))


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["warm", "acquire"])
@pytest.mark.parametrize("status", [401, 403, 429, None])
async def test_doubao_handshake_logs_only_observed_auth_status(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    entry: str,
    status: int | None,
) -> None:
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    marker = "synthetic-private-"
    detail = f"{marker}vendor HTTP 401 / 403"
    error = (
        OSError(detail)
        if status is None
        else InvalidStatus(
            Response(
                status, detail, Headers({"X-Fixture": marker + "header"}), (marker + "body").encode()
            )
        )
    )
    attempts = 0

    async def refuse(*args: object, **kwargs: object) -> object:
        nonlocal attempts
        attempts += 1
        raise error

    monkeypatch.setattr(websockets, "connect", refuse)
    config = DoubaoTTSConfig(
        app_id=marker + "app",
        access_token=marker + "token",
        resource_id=marker + "resource",
        speaker=marker + "voice",
        instruction=marker + "user",
        ws_url="wss://example.invalid/?" + marker + "query",
        pool_size=1,
    )
    latch = doubao_tts_support.DoubaoAuthLatch()
    pool = DoubaoTTSPool(config, auth_latch=latch)
    caplog.set_level(logging.DEBUG)
    try:
        expected_error: type[Exception]
        if status in (401, 403):
            expected_error = doubao_tts_support.DoubaoAuthRejectedError
            expected = [f"Doubao TTS handshake category=auth_rejected http_status={status}"]
        else:
            expected_error = type(error)
            expected = ["Doubao TTS handshake category=handshake_failed http_status=unknown"]
        with pytest.raises(expected_error) as raised:
            if entry == "warm":
                await pool.warm()
            else:
                await pool.acquire(wait_s=0)
        if status in (401, 403):
            assert raised.value.__cause__ is error
            with pytest.raises(doubao_tts_support.DoubaoAuthRejectedError):
                await pool.acquire(wait_s=0)
            expected.append("Doubao TTS handshake category=auth_latch_skip http_status=unknown")
        else:
            assert raised.value is error
            assert not latch.is_open(config.resource_id)
        assert attempts == 1
        assert marker not in caplog.text
        assert all(marker not in repr(vars(record)) for record in caplog.records)
        assert [r.getMessage() for r in caplog.records if r.name == doubao_tts.__name__] == expected
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_doubao_failure_after_upgrade_is_not_logged_as_a_handshake(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class BrokenSocket(FakeWebSocket):
        async def send(self, _payload: object) -> None:
            raise OSError("HTTP 401")

    socket = BrokenSocket()

    async def connect(*args: object, **kwargs: object) -> FakeWebSocket:
        return socket

    monkeypatch.setattr(websockets, "connect", connect)
    pool = DoubaoTTSPool(DoubaoTTSConfig(), auth_latch=doubao_tts_support.DoubaoAuthLatch())
    caplog.set_level(logging.DEBUG)
    with pytest.raises(OSError):
        await pool.warm()
    assert socket.closed
    assert not any(record.name == doubao_tts.__name__ for record in caplog.records)
    await pool.aclose()


@pytest.mark.asyncio
async def test_a_credential_rejection_stops_later_sessions_paying_the_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The account, not the pool, is what failed, so the fact outlives one pool.

    A device session builds its own pool, so the per-pool breaker never
    accumulated. Production ran a day of sessions that each paid three
    handshakes before the child heard the floor line.
    """

    attempts: list[str] = []
    latch = doubao_tts_support.DoubaoAuthLatch(open_s=300.0)

    async def connect(*_args: object, **_kwargs: object) -> object:
        attempts.append("refused")
        raise _rejection(403)

    monkeypatch.setattr(doubao_tts.websockets, "connect", connect)
    config = DoubaoTTSConfig(
        api_key="test",
        speaker="zh_female_shaoergushi_uranus_bigtts",
        pool_size=1,
    )
    first = DoubaoTTSPool(config, auth_latch=latch)
    with pytest.raises(doubao_tts_support.DoubaoAuthRejectedError):
        await first.warm()
    await first.aclose()
    assert attempts == ["refused"]

    # A brand new pool, exactly what the next device session builds.
    second = DoubaoTTSPool(config, auth_latch=latch)
    with pytest.raises(doubao_tts_support.DoubaoAuthRejectedError):
        await second.warm()
    await second.aclose()
    assert attempts == ["refused"], "the latch must answer without a socket"


@pytest.mark.asyncio
async def test_the_latch_expires_so_the_next_attempt_proves_the_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A console change has to take effect without restarting the bridge."""

    now = {"value": 100.0}
    attempts: list[str] = []
    latch = doubao_tts_support.DoubaoAuthLatch(open_s=300.0, clock=lambda: now["value"])

    async def connect(*_args: object, **_kwargs: object) -> object:
        attempts.append("refused")
        raise _rejection(403)

    monkeypatch.setattr(doubao_tts.websockets, "connect", connect)
    pool = DoubaoTTSPool(
        DoubaoTTSConfig(
            api_key="test",
            speaker="zh_female_shaoergushi_uranus_bigtts",
            pool_size=1,
        ),
        auth_latch=latch,
    )
    with pytest.raises(doubao_tts_support.DoubaoAuthRejectedError):
        await pool.warm()
    assert attempts == ["refused"]

    now["value"] += 301.0
    with pytest.raises(doubao_tts_support.DoubaoAuthRejectedError):
        await pool.warm()
    assert attempts == ["refused", "refused"], "the window must let one attempt through"
    await pool.aclose()


def test_one_rejected_resource_does_not_silence_the_other() -> None:
    """seed-tts-2.0 and seed-icl-2.0 are granted separately by the account."""

    latch = doubao_tts_support.DoubaoAuthLatch(open_s=300.0, clock=lambda: 10.0)

    latch.record_rejection("seed-tts-2.0")

    assert latch.is_open("seed-tts-2.0")
    assert not latch.is_open("seed-icl-2.0")

    latch.record_success("seed-tts-2.0")
    assert not latch.is_open("seed-tts-2.0")


@pytest.mark.asyncio
async def test_a_transport_failure_leaves_the_latch_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only credentials are remembered; a flaky network still retries."""

    latch = doubao_tts_support.DoubaoAuthLatch(open_s=300.0)

    async def connect(*_args: object, **_kwargs: object) -> object:
        raise OSError("connection refused")

    monkeypatch.setattr(doubao_tts.websockets, "connect", connect)
    pool = DoubaoTTSPool(
        DoubaoTTSConfig(
            api_key="test",
            speaker="zh_female_shaoergushi_uranus_bigtts",
            pool_size=1,
        ),
        auth_latch=latch,
    )
    with pytest.raises(OSError):
        await pool.warm()

    assert not latch.is_open("seed-tts-2.0")
    await pool.aclose()
