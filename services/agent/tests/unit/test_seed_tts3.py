import asyncio
import base64
import json
from http import HTTPStatus
from unittest.mock import AsyncMock

import pytest
from services.agent.src.config import AgentSettings
from services.agent.src.contracts.ids import GenerationFence
from services.agent.src.providers import seed_tts3 as seed
from services.agent.src.providers.doubao_voice_catalog import (
    DEFAULT_VOICE_PROFILE,
    DOUBAO_TTS_MODEL,
    resolve_approved_voice,
)
from services.agent.src.providers.provider_errors import TTSUnavailableError
from services.agent.src.providers.tts_factory import build_tts, standalone_doubao_factory
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response


def settings(monkeypatch):
    speaker = resolve_approved_voice(profile_id=DEFAULT_VOICE_PROFILE, model=DOUBAO_TTS_MODEL)
    assert speaker
    monkeypatch.setenv("DOUBAO_TTS_PROTOCOL", "3.0")
    monkeypatch.setenv("DOUBAO_TTS3_API_KEY", "synthetic-project")
    monkeypatch.setenv("DOUBAO_TTS3_VOICE_MAP", json.dumps({speaker: "fixture/one ?"}))
    return AgentSettings()


@pytest.mark.asyncio
@pytest.mark.parametrize("standalone", [True, False])
async def test_real_factory_delivers_pcm_before_end_and_waits_for_closed(monkeypatch, standalone):
    configured = settings(monkeypatch)
    engine = standalone_doubao_factory(configured)() if standalone else build_tts(configured)
    events = []
    first = bytes(1920)
    second = bytes([1, 2]) * 960
    closing = asyncio.Event()
    finish = asyncio.Event()

    async def handler(ws):
        assert ws.request.path == "/fixture%2Fone%20%3F/streaming-input"
        assert ws.request.headers["X-Api-Key"] == "synthetic-project"
        assert "X-Api-Resource-Id" not in ws.request.headers
        init = json.loads(await ws.recv())
        assert init["event"] == "init" and init["model_id"] == seed.MODEL
        assert init["output_format"] == {"format": "pcm", "sample_rate": 24000}
        await ws.send('{"event":"ready"}')
        async for message in ws:
            item = json.loads(message)
            event = item["event"]
            events.append(event)
            if event == "text":
                assert item["content"]
                pcm = first if len(events) == 1 else second
                await ws.send(
                    json.dumps({"event": "audio", "audio": base64.b64encode(pcm).decode()})
                )
            elif event == "flush":
                await ws.send(
                    '{"event":"final","is_final":true,"reason":"TTS_STREAM_FINAL_REASON_FLUSHED"}'
                )
            elif event == "close":
                closing.set()
                await finish.wait()
                await ws.send(
                    '{"event":"final","is_final":true,"reason":"TTS_STREAM_FINAL_REASON_CLOSED"}'
                )
                return

    async with asyncio.timeout(4), serve(handler, "127.0.0.1", 0) as server:
        monkeypatch.setattr(
            seed, "ENDPOINT", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        )
        stream = engine.stream()
        stream.push_text("first.")
        if standalone:
            stream.flush()
        packet = await anext(stream)
        assert packet.frame.sample_rate == 24000 and not packet.is_final
        stream.push_text("second.")
        stream.end_input()
        await closing.wait()
        assert not stream.done
        finish.set()
        rest = [event async for event in stream]
        assert rest[-1].is_final
        assert packet.frame.data + b"".join(event.frame.data for event in rest) == first + second
        assert events == (
            ["text", "flush", "text", "close"] if standalone else ["text", "text", "close"]
        )
        await engine.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,category",
    [(401, "authentication_error"), (402, "payment_required"), (403, "authorization_error")],
)
async def test_handshake_only_logs_typed_status(monkeypatch, caplog, status, category):
    engine = standalone_doubao_factory(settings(monkeypatch))()
    context = AsyncMock()
    context.__aenter__.side_effect = InvalidStatus(
        Response(status, HTTPStatus(status).phrase, Headers(), b"sensitive-fixture")
    )
    monkeypatch.setattr(seed, "_Connect", lambda *args, **kwargs: context)
    stream = engine.stream()
    stream.push_text("sensitive-fixture")
    stream.end_input()
    with pytest.raises(TTSUnavailableError, match=category):
        await anext(stream)
    assert f"http_status={status}" in caplog.text and "sensitive-fixture" not in caplog.text
    await engine.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event,category",
    [
        (
            {"event": "error", "error": {"type": "validation_error", "message": "private-fixture"}},
            "validation_error",
        ),
        ({"event": "error", "error": {"type": "private-fixture"}}, "provider_error"),
        ({"event": "audio", "audio": "%%%"}, "invalid_event"),
        ({"event": "final", "is_final": True, "reason": "unknown"}, "unexpected_final"),
    ],
)
async def test_stream_failure_is_bounded_and_sanitized(monkeypatch, caplog, event, category):
    engine = standalone_doubao_factory(settings(monkeypatch))()
    context = AsyncMock()
    socket = context.__aenter__.return_value
    socket.recv.side_effect = ['{"event":"ready"}', json.dumps(event)]
    monkeypatch.setattr(seed, "_Connect", lambda *args, **kwargs: context)
    stream = engine.stream()
    stream.push_text("private-fixture")
    stream.end_input()
    with pytest.raises(TTSUnavailableError, match=category):
        await anext(stream)
    assert "private-fixture" not in caplog.text and "http_status=unknown" in caplog.text
    await engine.aclose()


@pytest.mark.asyncio
async def test_cancelling_one_fence_discards_queued_pcm_and_preserves_other_socket(monkeypatch):
    engine = standalone_doubao_factory(settings(monkeypatch))()
    sockets = []

    async def handler(ws):
        sockets.append(ws)
        await ws.recv()
        await ws.send('{"event":"ready"}')
        await ws.recv()
        await ws.send(
            json.dumps({"event": "audio", "audio": base64.b64encode(bytes(4800)).decode()})
        )
        await ws.wait_closed()

    async with asyncio.timeout(4), serve(handler, "127.0.0.1", 0) as server:
        monkeypatch.setattr(
            seed, "ENDPOINT", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        )
        old = GenerationFence("fixture", 1, 1, 0)
        engine.bind_fence(old)
        first = engine.stream()
        first.push_text("old")
        engine.bind_fence(GenerationFence("fixture", 2, 2, 0))
        second = engine.stream()
        second.push_text("new")
        await asyncio.gather(anext(first), anext(second))
        await engine.discard_active_connection(old)
        assert [item async for item in first] == []
        assert (await anext(second)).frame.data and len(sockets) == 2
        await engine.aclose()


def test_project_key_and_authorized_mapping_are_required(monkeypatch):
    settings(monkeypatch)
    monkeypatch.setenv("DOUBAO_TTS3_API_KEY", "")
    monkeypatch.setenv("DOUBAO_TTS_APP_ID", "legacy")
    monkeypatch.setenv("DOUBAO_TTS_ACCESS_TOKEN", "legacy")
    with pytest.raises(ValueError, match="DOUBAO_TTS3_API_KEY"):
        standalone_doubao_factory(AgentSettings())
    monkeypatch.setenv("DOUBAO_TTS3_API_KEY", "fixture")
    monkeypatch.setenv("DOUBAO_TTS3_VOICE_MAP", '{"other":"fixture"}')
    with pytest.raises(ValueError, match="VOICE_MAP"):
        standalone_doubao_factory(AgentSettings())


@pytest.mark.asyncio
async def test_unmapped_personal_profile_never_speaks_through_default(monkeypatch):
    from services.agent.src.providers.doubao_presynthesis import DOUBAO_PERSONAL_VOICE_MODEL

    engine = standalone_doubao_factory(settings(monkeypatch))()
    engine.apply_voice_profile(
        model=DOUBAO_PERSONAL_VOICE_MODEL,
        voice="private-fixture",
        profile_id="profile-fixture",
        voice_kind="personal",
        provider="volcengine_doubao",
    )
    with pytest.raises(TTSUnavailableError, match="voice_mapping_missing"):
        engine.stream()
    await engine.aclose()


@pytest.mark.parametrize("mapping", ["", "invalid", '{"unused":"fixture"}'])
def test_bridge_startup_and_environment_verifier_reject_invalid_project_mapping(
    monkeypatch, mapping
):
    from services.agent.src.config import load_settings
    from services.agent.src.contracts.errors import ConfigValidationError
    from services.agent.src.media_agent_factory import build_production_media_session_factory

    settings(monkeypatch)
    monkeypatch.setenv("OFFLINE_MOCK", "false")
    monkeypatch.setenv("DOUBAO_TTS3_VOICE_MAP", mapping)
    with pytest.raises(ConfigValidationError, match="VOICE_MAP"):
        load_settings(require_keys=True)
    with pytest.raises(ValueError, match="VOICE_MAP"):
        build_production_media_session_factory(AgentSettings())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [
        [b"\x01\x00" * 960, b"\x02\x00" * 960],
        [b"\x00\x00" * 480, b"\x02\x00" * 960],
    ],
)
async def test_readiness_uses_dotenv_protocol_without_subtitles_and_accepts_nonzero_pcm(
    monkeypatch, tmp_path, chunks
):
    from scripts.provider_smoke_test import SMOKE_MARKER, smoke_doubao

    settings(monkeypatch)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("DOUBAO_TTS_PROTOCOL=3.0\n")
    monkeypatch.delenv("DOUBAO_TTS_PROTOCOL")
    seen_init: dict[str, object] = {}

    async def handler(ws):
        seen_init.update(json.loads(await ws.recv()))
        await ws.send('{"event":"ready"}')
        assert json.loads(await ws.recv())["event"] == "text"
        assert json.loads(await ws.recv())["event"] == "close"
        for chunk in chunks:
            await ws.send(json.dumps({"event": "audio", "audio": base64.b64encode(chunk).decode()}))
        await ws.send('{"event":"final","is_final":true,"reason":"TTS_STREAM_FINAL_REASON_CLOSED"}')

    async with serve(handler, "127.0.0.1", 0) as server:
        monkeypatch.setattr(
            seed, "ENDPOINT", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        )
        samples = await smoke_doubao()
        assert seen_init["enable_subtitle"] is False
        assert len(samples) == 1
        pcm_16k, expected_markers, forbidden_markers = samples[0]
        assert pcm_16k and len(pcm_16k) % 2 == 0 and any(pcm_16k)
        assert expected_markers == (SMOKE_MARKER,)
        assert forbidden_markers == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "exc_type", "match"),
    [
        ("no_audio", TTSUnavailableError, "invalid_pcm"),
        ("empty_audio", TTSUnavailableError, "invalid_pcm"),
        ("all_zero_pcm", ValueError, "silent PCM"),
        ("odd_byte_pcm", TTSUnavailableError, "invalid_pcm"),
        ("premature_close", TTSUnavailableError, "connection_error"),
        ("missing_closed", TTSUnavailableError, "connection_error"),
    ],
)
async def test_readiness_3_0_rejects_missing_silent_or_incomplete_pcm(
    monkeypatch, mode, exc_type, match
):
    from scripts.provider_smoke_test import smoke_doubao

    configured = settings(monkeypatch)

    async def handler(ws):
        assert json.loads(await ws.recv())["enable_subtitle"] is False
        await ws.send('{"event":"ready"}')
        assert json.loads(await ws.recv())["event"] == "text"
        assert json.loads(await ws.recv())["event"] == "close"
        if mode == "no_audio":
            await ws.send(
                '{"event":"final","is_final":true,"reason":"TTS_STREAM_FINAL_REASON_CLOSED"}'
            )
        elif mode == "empty_audio":
            await ws.send(json.dumps({"event": "audio", "audio": ""}))
            await ws.send(
                '{"event":"final","is_final":true,"reason":"TTS_STREAM_FINAL_REASON_CLOSED"}'
            )
        elif mode == "all_zero_pcm":
            await ws.send(
                json.dumps({"event": "audio", "audio": base64.b64encode(bytes(1920)).decode()})
            )
            await ws.send(
                '{"event":"final","is_final":true,"reason":"TTS_STREAM_FINAL_REASON_CLOSED"}'
            )
        elif mode == "odd_byte_pcm":
            await ws.send(
                json.dumps({"event": "audio", "audio": base64.b64encode(b"\x01\x00\x02").decode()})
            )
            await ws.send(
                '{"event":"final","is_final":true,"reason":"TTS_STREAM_FINAL_REASON_CLOSED"}'
            )
        elif mode == "premature_close":
            await ws.send(
                json.dumps({"event": "audio", "audio": base64.b64encode(b"\x01\x00" * 960).decode()})
            )
            await ws.close()
        elif mode == "missing_closed":
            await ws.send(
                json.dumps({"event": "audio", "audio": base64.b64encode(b"\x01\x00" * 960).decode()})
            )
            await ws.send(
                '{"event":"final","is_final":true,"reason":"TTS_STREAM_FINAL_REASON_FLUSHED"}'
            )
            await ws.close()

    async with serve(handler, "127.0.0.1", 0) as server:
        monkeypatch.setattr(
            seed, "ENDPOINT", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        )
        with pytest.raises(exc_type, match=match):
            await smoke_doubao(configured)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("transcript", "expected_exit", "expected_output"),
    [
        ("你好，这是语音测试。", 0, "provider_smoke_test PASS: VolcASR, DeepSeek, Doubao"),
        ("你好，这是普通内容。", 1, "provider_smoke_test FAIL: AssertionError: Volc ASR final mismatch"),
    ],
)
async def test_provider_smoke_main_3_0_verifies_asr_marker_hit_and_miss(
    monkeypatch, capsys, transcript, expected_exit, expected_output
):
    from scripts import provider_smoke_test
    from services.agent.src.providers.funasr_protocol import FunASRSentence, FunASRServerEvent

    settings(monkeypatch)
    monkeypatch.setenv("OFFLINE_MOCK", "false")
    monkeypatch.setenv("MEMORIA_PROVIDER_SMOKE_REQUIRED", "true")
    monkeypatch.setenv("ASR_PROVIDER", "volc")
    monkeypatch.setenv("VOLC_ASR_APP_ID", "synthetic-app")
    monkeypatch.setenv("VOLC_ASR_ACCESS_TOKEN", "synthetic-token")
    monkeypatch.setenv("SENSEVOICE_URL", "http://127.0.0.1:9/transcribe")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "synthetic-dashscope")
    monkeypatch.setenv("LLM_PROVIDER", "bailian_deepseek")
    monkeypatch.delenv("LIVE_SEARCH_QWEN_ENABLED", raising=False)

    received_pcm = bytearray()

    class FakeVolcASRSession:
        def __init__(self, _cfg):
            self.events: asyncio.Queue[FunASRServerEvent] = asyncio.Queue()

        async def connect(self) -> None:
            return None

        async def send_pcm(self, chunk: bytes) -> None:
            received_pcm.extend(chunk)

        async def rotate_task(self) -> None:
            await self.events.put(
                FunASRServerEvent(
                    event="result-generated",
                    task_id="synthetic-task",
                    sentence=FunASRSentence(
                        sentence_id=1,
                        text=transcript,
                        begin_ms=0,
                        end_ms=500,
                        sentence_end=True,
                        heartbeat=False,
                        words=(),
                    ),
                )
            )
            await self.events.put(
                FunASRServerEvent(event="task-finished", task_id="synthetic-task")
            )

        async def aclose(self) -> None:
            return None

    async def fake_llm() -> str:
        return "DeepSeek"

    async def fast_sleep(_delay: float) -> None:
        return None

    async def handler(ws):
        assert json.loads(await ws.recv())["enable_subtitle"] is False
        await ws.send('{"event":"ready"}')
        assert json.loads(await ws.recv())["event"] == "text"
        assert json.loads(await ws.recv())["event"] == "close"
        await ws.send(
            json.dumps({"event": "audio", "audio": base64.b64encode(b"\x01\x00" * 1200).decode()})
        )
        await ws.send('{"event":"final","is_final":true,"reason":"TTS_STREAM_FINAL_REASON_CLOSED"}')

    monkeypatch.setattr(provider_smoke_test, "VolcASRSession", FakeVolcASRSession)
    monkeypatch.setattr(provider_smoke_test, "smoke_llm", fake_llm)
    monkeypatch.setattr(provider_smoke_test.asyncio, "sleep", fast_sleep)

    async with serve(handler, "127.0.0.1", 0) as server:
        monkeypatch.setattr(
            seed, "ENDPOINT", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        )
        rc = await provider_smoke_test.main()
        out = capsys.readouterr().out
        assert rc == expected_exit
        assert expected_output in out
        assert len(received_pcm) > 0 and len(received_pcm) % 2 == 0 and any(received_pcm)


@pytest.mark.asyncio
@pytest.mark.parametrize("end", [None, 0.04, 0.6025, 5.0, -0.1, float("nan"), True])
async def test_optional_strict_alignment_still_requires_real_word_timing(monkeypatch, end):
    from services.agent.src.providers.seed_tts3_smoke import synthesize

    configured = settings(monkeypatch)
    pcm = b"\x01\x00" * 960

    async def handler(ws):
        assert json.loads(await ws.recv())["enable_subtitle"] is True
        await ws.send('{"event":"ready"}')
        assert json.loads(await ws.recv())["event"] == "text"
        assert json.loads(await ws.recv())["event"] == "close"
        await ws.send(json.dumps({"event": "audio", "audio": base64.b64encode(pcm).decode()}))
        if end:
            await ws.send(
                json.dumps(
                    {
                        "event": "alignment",
                        "words": [{"word": "fixture", "startTime": 0, "endTime": end}],
                    }
                )
            )
        await ws.send('{"event":"final","is_final":true,"reason":"TTS_STREAM_FINAL_REASON_CLOSED"}')

    async with serve(handler, "127.0.0.1", 0) as server:
        monkeypatch.setattr(
            seed, "ENDPOINT", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        )
        if end == 0.04:
            delivered, frames = await synthesize(configured, "语音测试。", require_alignment=True)
            assert delivered == pcm and frames > 0
        else:
            with pytest.raises(TTSUnavailableError, match="invalid_alignment"):
                await synthesize(configured, "语音测试。", require_alignment=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "intervals,accepted",
    [
        ([("甲", 0, 0.02), ("乙", 0.02, 0.04), ("。", 0.04, 0.04)], True),
        ([("，", 0, 0), ("甲", 0, 0.04), ("?!", 0.04, 0.04)], True),
        ([("甲", 0, 0.04), ("乙", 0.04, 0.04)], False),
        ([("甲", 0, 0.04), ("乙。", 0.04, 0.04)], False),
        ([("。", 0.04, 0.04)], False),
        ([("甲", 0, 0.04), ("。", 0.01, 0.01)], False),
        ([("、", 0.03, 0.03), ("甲", 0.02, 0.04)], False),
        ([("甲", 0, 0.04), ("。", 1, 1)], False),
    ],
)
async def test_readiness_accepts_only_ordered_zero_duration_punctuation(
    monkeypatch, intervals, accepted
):
    from services.agent.src.providers.seed_tts3_smoke import synthesize

    configured = settings(monkeypatch)
    pcm = b"\x01\x00" * 960

    async def handler(ws):
        assert json.loads(await ws.recv())["enable_subtitle"]
        await ws.send('{"event":"ready"}')
        assert json.loads(await ws.recv())["event"] == "text"
        assert json.loads(await ws.recv())["event"] == "close"
        await ws.send(json.dumps({"event": "audio", "audio": base64.b64encode(pcm).decode()}))
        for token, start, end in intervals:
            words = [{"word": token, "startTime": start, "endTime": end}]
            await ws.send(json.dumps({"event": "alignment", "words": words}))
        await ws.send('{"event":"final","is_final":true,"reason":"TTS_STREAM_FINAL_REASON_CLOSED"}')

    async with serve(handler, "127.0.0.1", 0) as server:
        monkeypatch.setattr(
            seed, "ENDPOINT", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        )
        turn = synthesize(configured, "甲乙。", require_alignment=True)
        if accepted:
            delivered, frames = await turn
            assert delivered == pcm and frames > 0
        else:
            with pytest.raises(TTSUnavailableError, match="invalid_alignment"):
                await turn


@pytest.mark.asyncio
async def test_bridge_first_turn_delivers_pcm_and_records_device_end(monkeypatch):
    from services.agent.src.voice_core.aigc_notice import AigcNoticeConfig
    from services.agent.src.voice_core.provider_adapter import ExistingVoiceProviderAdapter
    from services.agent.tests.unit.test_media_session_golden import _device_identity, _Harness
    from services.agent.tests.unit.test_provider_adapter import FakeASR, FakeLLM

    configured = settings(monkeypatch)
    engine = build_tts(configured)
    adapter = ExistingVoiceProviderAdapter(
        asr_session_factory=FakeASR, language_model=FakeLLM(), speech_synthesis=engine
    )
    harness = _Harness(
        _device_identity("offline-seed"),
        adapter,
        aigc_notice_config=AigcNoticeConfig(enabled=False),
    )
    closed = asyncio.Event()

    async def handler(ws):
        assert json.loads(await ws.recv())["event"] == "init"
        await ws.send('{"event":"ready"}')
        assert json.loads(await ws.recv())["event"] == "text"
        await ws.send(
            json.dumps({"event": "audio", "audio": base64.b64encode(bytes(1920)).decode()})
        )
        assert json.loads(await ws.recv())["event"] == "close"
        await ws.send('{"event":"final","is_final":true,"reason":"TTS_STREAM_FINAL_REASON_CLOSED"}')
        closed.set()

    async with serve(handler, "127.0.0.1", 0) as server:
        monkeypatch.setattr(
            seed, "ENDPOINT", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        )
        try:
            await harness.start()
            await harness.registry.open_session(harness.identity)
            await harness.wait_for(lambda: closed.is_set() and harness.count("audio") > 0)
            await harness.settle()
            first = next(message.audio for message in harness.outputs if message.HasField("audio"))
            assert (first.sequence, first.turn_id, first.generation_id, first.frame_samples) == (
                0,
                1,
                1,
                480,
            )
            await harness.playback_ended()
            await harness.wait_for(
                lambda: any(
                    delivery.get("actual_heard") and delivery.get("playback_ended")
                    for delivery in harness.deliveries
                )
            )
        finally:
            await harness.close()
            await engine.aclose()
