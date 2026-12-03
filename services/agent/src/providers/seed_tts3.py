"""Project-key Seed TTS 3.0 JSON transport. Each synthesis owns its socket."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import quote
from uuid import uuid4
from weakref import WeakKeyDictionary

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus

from services.agent.src.contracts.ids import GenerationFence
from services.agent.src.providers.doubao_tts import DoubaoTTS, DoubaoTTSConfig
from services.agent.src.providers.doubao_tts_support import DoubaoAuthLatch, SynthesizeResult
from services.agent.src.providers.provider_errors import (
    DEFAULT_API_CONNECT_OPTIONS,
    APIConnectOptions,
    TTSUnavailableError,
)
from services.agent.src.providers.tts_stream import AudioEmitter, SynthesizedAudio, SynthesizeStream

MODEL = "doubao-seed-tts-3.0"
ENDPOINT = "wss://voice.cn-beijing.volces.com/api/v3/text-to-speech"
SAMPLE_RATE = 24000
_CATEGORIES = frozenset(
    {
        "authentication_error",
        "authorization_error",
        "payment_required",
        "validation_error",
        "rate_limit_error",
        "not_found",
        "invalid_request",
        "internal_error",
    }
)
_HTTP = {
    401: "authentication_error",
    402: "payment_required",
    403: "authorization_error",
    404: "not_found",
    429: "rate_limit_error",
}
logger = logging.getLogger(__name__)
_wire_logger = logging.Logger("seed_tts3.wire")
_wire_logger.disabled = True


class _ProtocolError(Exception):
    def __init__(self, category: str) -> None:
        self.category = category


class _Connect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


@dataclass(frozen=True)
class SeedConfig:
    api_key: str = field(repr=False)
    voices: dict[str, str] = field(repr=False)

    @classmethod
    def parse(cls, key: str, mapping: str) -> SeedConfig:
        if not key.strip():
            raise ValueError("DOUBAO_TTS3_API_KEY is required")
        try:
            voices = json.loads(mapping)
        except ValueError:
            voices = None
        if (
            not isinstance(voices, dict)
            or not voices
            or not all(
                isinstance(value, str) and value.strip() == value and value not in {"", ".", ".."}
                for pair in voices.items()
                for value in pair
            )
        ):
            raise ValueError("DOUBAO_TTS3_VOICE_MAP requires an approved voice mapping")
        return cls(key.strip(), voices)


class SeedStream(SynthesizeStream):
    def __init__(
        self,
        key: str,
        voice: str,
        rate: float,
        pitch: int,
        instruction: str | None,
        options: APIConnectOptions,
        require_alignment: bool,
    ) -> None:
        self._key = key
        self._voice = voice
        self._settings: dict[str, object] = {"speed": rate, "pitch": pitch}
        if instruction:
            self._settings["instructions"] = [instruction]
        self._batch_pending = False
        self._discarded = False
        self._closing_input = False
        self._flushed = asyncio.Event()
        self._require_alignment = require_alignment
        super().__init__(conn_options=options)

    def push_text(self, token: str) -> None:
        if token and not self._input_ended and not self._discarded:
            self._num_segments = 1
            self._pushed_text += token
            self._batch_pending = True
            self._input_ch.send_nowait(token)

    def flush(self) -> None:
        if self._batch_pending and not self._input_ended:
            self._batch_pending = False
            self._input_ch.send_nowait(self._FlushSentinel())

    def end_input(self) -> None:
        self._input_ended = True
        self._input_ch.close()

    def cancel(self) -> None:
        self._discarded = True
        super().cancel()

    async def aclose(self) -> None:
        self._discarded = True
        await super().aclose()

    async def __anext__(self) -> SynthesizedAudio:
        if self._discarded:
            raise StopAsyncIteration
        audio = await super().__anext__()
        if self._discarded:
            raise StopAsyncIteration
        return audio

    async def _send(self, ws: ClientConnection) -> None:
        async for item in self._input_ch:
            if isinstance(item, str):
                await ws.send(json.dumps({"event": "text", "content": item}))
            else:
                self._flushed.clear()
                await ws.send('{"event":"flush"}')
                await self._flushed.wait()
        self._closing_input = True
        await ws.send('{"event":"close"}')

    async def _event(self, ws: ClientConnection) -> dict[str, object]:
        raw = await ws.recv()
        if not isinstance(raw, str):
            raise _ProtocolError("invalid_event")
        message = json.loads(raw)
        if not isinstance(message, dict):
            raise _ProtocolError("invalid_event")
        if message.get("event") == "error":
            detail = message.get("error")
            category = detail.get("type") if isinstance(detail, dict) else None
            raise _ProtocolError(
                category
                if isinstance(category, str) and category in _CATEGORIES
                else "provider_error"
            )
        return message

    async def _receive(self, ws: ClientConnection, emitter: AudioEmitter) -> None:
        bytes_received = 0
        word_end = 0.0
        last_boundary = 0.0
        while True:
            async with asyncio.timeout(20):
                event = await self._event(ws)
            if event.get("event") == "audio" and isinstance(event.get("audio"), str):
                encoded = event["audio"]
                assert isinstance(encoded, str)
                pcm = base64.b64decode(encoded, validate=True)
                bytes_received += len(pcm)
                emitter.push(pcm)
            elif event.get("event") == "alignment" and self._require_alignment:
                words = event.get("words")
                if not isinstance(words, list):
                    raise _ProtocolError("invalid_alignment")
                for word in words:
                    if (
                        not isinstance(word, dict)
                        or not isinstance(word.get("word"), str)
                        or not word["word"].strip()
                    ):
                        raise _ProtocolError("invalid_alignment")
                    start, end = word.get("startTime"), word.get("endTime")
                    if (
                        not isinstance(start, (int, float))
                        or isinstance(start, bool)
                        or not isinstance(end, (int, float))
                        or isinstance(end, bool)
                        or not math.isfinite(start)
                        or not math.isfinite(end)
                        or not last_boundary <= start <= end
                    ):
                        raise _ProtocolError("invalid_alignment")
                    if start < end:
                        word_end = end
                    elif not all(
                        unicodedata.category(char).startswith("P") for char in word["word"]
                    ):
                        raise _ProtocolError("invalid_alignment")
                    last_boundary = end
            elif event.get("event") == "final" and event.get("is_final") is True:
                if event.get("reason") == "TTS_STREAM_FINAL_REASON_FLUSHED":
                    self._flushed.set()
                elif (
                    event.get("reason") == "TTS_STREAM_FINAL_REASON_CLOSED" and self._closing_input
                ):
                    if bytes_received % 2 or (self._pushed_text.strip() and not bytes_received):
                        raise _ProtocolError("invalid_pcm")
                    pcm_seconds = bytes_received / (2 * SAMPLE_RATE)
                    if self._require_alignment and (
                        not word_end
                        or abs(word_end - pcm_seconds) > 0.3
                        or last_boundary - pcm_seconds > 0.3
                    ):
                        raise _ProtocolError("invalid_alignment")
                    return
                else:
                    raise _ProtocolError("unexpected_final")
            else:
                raise _ProtocolError("unexpected_event")

    async def _run(self, output_emitter: AudioEmitter) -> None:
        rid = uuid4().hex
        output_emitter.initialize(
            request_id=rid,
            sample_rate=SAMPLE_RATE,
            num_channels=1,
            mime_type="audio/pcm",
            stream=True,
            frame_size_ms=20,
        )
        output_emitter.start_segment(segment_id=rid)
        category = "connection_error"
        status: int | None = None
        try:
            async with (
                asyncio.timeout(180),
                _Connect(
                    f"{ENDPOINT}/{quote(self._voice, safe='')}/streaming-input",
                    additional_headers={"X-Api-Key": self._key},
                    logger=_wire_logger,
                    open_timeout=self._conn_options.timeout,
                    close_timeout=1,
                ) as ws,
            ):
                await ws.send(
                    json.dumps(
                        {
                            "event": "init",
                            "model_id": MODEL,
                            "output_format": {"format": "pcm", "sample_rate": SAMPLE_RATE},
                            "voice_settings": self._settings,
                            "enable_subtitle": self._require_alignment,
                        }
                    )
                )
                async with asyncio.timeout(self._conn_options.timeout):
                    if (await self._event(ws)).get("event") != "ready":
                        raise _ProtocolError("expected_ready")
                sender = asyncio.create_task(self._send(ws))
                receiver = asyncio.create_task(self._receive(ws, output_emitter))
                try:
                    await asyncio.gather(sender, receiver)
                finally:
                    sender.cancel()
                    receiver.cancel()
                    await asyncio.gather(sender, receiver, return_exceptions=True)
            return
        except InvalidStatus as exc:
            observed = exc.response.status_code
            status = observed if observed in _HTTP else None
            category = _HTTP.get(observed, "handshake_failed")
        except _ProtocolError as exc:
            category = exc.category
        except (ValueError, TypeError):
            category = "invalid_event"
        except Exception:
            pass
        logger.warning("Seed TTS failed category=%s http_status=%s", category, status or "unknown")
        raise TTSUnavailableError(category)


class SeedTTS:
    """Resolve the signed logical voice, then translate only an explicit project mapping."""

    model = MODEL
    provider = "volcengine_doubao"

    def __init__(self, config: SeedConfig, policy: DoubaoTTSConfig) -> None:
        self._config = config
        if policy.speaker not in config.voices:
            raise ValueError("baseline voice missing from DOUBAO_TTS3_VOICE_MAP")
        self._policy = DoubaoTTS(policy, auth_latch=DoubaoAuthLatch())
        self.apply_voice_profile = self._policy.apply_voice_profile
        self.apply_speech_plan = self._policy.apply_speech_plan
        self.use_baseline_voice = self._policy.use_baseline_voice
        self._fence: GenerationFence | None = None
        self._active: WeakKeyDictionary[SeedStream, GenerationFence | None] = WeakKeyDictionary()

    @property
    def pool(self) -> SeedTTS:
        return self

    @property
    def current_voice(self) -> str:
        return self._policy.current_voice

    @property
    def current_model(self) -> str:
        return self._policy.current_model

    @property
    def current_voice_profile_id(self) -> str:
        return self._policy.current_voice_profile_id

    @property
    def current_voice_kind(self) -> str:
        return self._policy.current_voice_kind

    def bind_fence(self, fence: GenerationFence) -> None:
        self._fence = fence
        self._policy.bind_fence(fence)

    def stream(
        self,
        *,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
        require_alignment: bool = False,
    ) -> SeedStream:
        voice = self._config.voices.get(self.current_voice)
        if not voice:
            raise TTSUnavailableError("voice_mapping_missing")
        stream = SeedStream(
            self._config.api_key,
            voice,
            self._policy.current_rate,
            self._policy.current_pitch,
            self._policy.current_instruction,
            conn_options,
            require_alignment,
        )
        self._active[stream] = self._fence
        return stream

    async def discard_active_connection(self, fence: GenerationFence) -> None:
        for stream, owner in tuple(self._active.items()):
            if owner == fence:
                await stream.aclose()

    async def aclose(self) -> None:
        for stream in tuple(self._active):
            await stream.aclose()
        await self._policy.aclose()

    async def synthesize_stream_text(
        self, texts: list[str], *, fence: GenerationFence, cancel_event: asyncio.Event | None = None
    ) -> SynthesizeResult:
        if cancel_event is not None and cancel_event.is_set():
            return SynthesizeResult(b"", (), uuid4().hex, "degraded", True)
        self.bind_fence(fence)
        stream = self.stream()

        async def cancel_when_set() -> None:
            if cancel_event is not None:
                await cancel_event.wait()
                await stream.aclose()

        watcher = asyncio.create_task(cancel_when_set())
        try:
            for text in texts:
                stream.push_text(text)
            stream.end_input()
            pcm = b"".join([event.frame.data async for event in stream])
            discarded = cancel_event is not None and cancel_event.is_set()
            return SynthesizeResult(
                b"" if discarded else pcm, (), uuid4().hex, "degraded", discarded
            )
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            await stream.aclose()
