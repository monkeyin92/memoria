"""A spoken 「停」 while a device reply plays (field 2026-09-29, ESP32 story).

The device negotiated ``interrupt_assist`` with signed
``allowed_barge_in=["button","keyword"]``: firmware and Edge suppress every
playback-window vad.start, so the uplink carries audio and cloud-ASR finals but
no VAD edge.  Three 「停」 finals then did nothing until the owner tapped the
screen.  These scenarios drive the real registry/runtime over the public gRPC
stream with a reply that keeps playing until it is stopped.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest
from services.agent.src.contracts.ids import GenerationFence
from services.agent.src.duplex_runtime import DuplexRuntime
from services.agent.src.orchestration.state_machine import ConversationState
from services.agent.src.prompts import FAREWELL_STANDBY_PHRASE
from services.agent.src.voice_core import media_session_projection
from services.agent.src.voice_core.generated.memoria.media.v1 import media_pb2
from services.agent.src.voice_core.media_protocol import (
    DEVICE_POST_PLAYBACK_HOLDOFF_S,
    AudioFrame,
    MediaEnvelope,
    SessionIdentity,
)
from services.agent.src.voice_core.media_session import MediaReplyChunk
from services.agent.src.voice_core.playback_text import CONTENT_BARGE_IN_CAUSE
from services.agent.src.voice_core.speech_timeline import ASRResult
from services.agent.tests.unit.media_session_support import (
    _accept_media_asr_decision,
    _accept_media_asr_final,
    _feed_playback_window_finals,
    _user_turn_texts,
    _wait_until,
)
from services.agent.tests.unit.test_media_session_golden import (
    _REPLY_PCM,
    _h5_identity,
    _Harness,
    _is_action,
    _proto_identity,
    _ScriptedProvider,
)

_STORY_OPENING = "从前有一座山，山里有一座庙。"


class _LongStoryProvider(_ScriptedProvider):
    """A story reply that keeps the floor until it is cancelled.

    The first phrase streams at once; the rest waits, so the reply stays
    audible for as long as the scenario needs.  Frames may also carry a
    scripted partial result.
    """

    def __init__(self, opening: str = _STORY_OPENING, *, story_call: int = 1) -> None:
        super().__init__()
        self.opening = opening
        self.story_call = story_call
        self.partials: dict[int, tuple[str, int]] = {}
        self.release = asyncio.Event()
        self.first_frame_gate: asyncio.Event | None = None
        self.gate_call: int | None = None

    async def ingest_audio(
        self,
        identity: SessionIdentity,
        frame: AudioFrame,
    ) -> Sequence[ASRResult]:
        scripted = self.partials.pop(frame.sequence, None)
        if scripted is None:
            return await super().ingest_audio(identity, frame)
        self.audio_calls.append(frame.sequence)
        text, start_sample = scripted
        return (
            ASRResult(
                task_epoch=1,
                sentence_id=f"partial-{frame.sequence}",
                revision=1,
                capture_start_sample=start_sample,
                capture_end_sample=frame.capture_end_sample,
                text=text,
                is_final=False,
                confidence=0.9,
                stream_epoch=frame.identity.stream_epoch,
            ),
        )

    def generate_reply(
        self,
        _identity: SessionIdentity,
        _user_text: str,
        _fence: GenerationFence,
    ) -> AsyncIterator[MediaReplyChunk]:
        self.reply_calls += 1
        opening = self.opening if self.reply_calls == self.story_call else "好的。"
        release = self.release if self.reply_calls == self.story_call else None
        gate = self.first_frame_gate if self.reply_calls == self.gate_call else None

        async def chunks() -> AsyncIterator[MediaReplyChunk]:
            if gate is not None:
                await gate.wait()
            yield MediaReplyChunk(
                pcm_s16le=_REPLY_PCM,
                source_start_sample=0,
                text=opening,
                first=True,
                final=release is None,
            )
            if release is None:
                return
            await release.wait()
            yield MediaReplyChunk(
                pcm_s16le=_REPLY_PCM,
                source_start_sample=160,
                text="庙里有一个老和尚。",
                final=True,
            )

        return chunks()


class _PlaybackWindowStoryProvider(_LongStoryProvider):
    """Expose the stale-task failure as an assistant-echo-shaped final."""

    def __init__(self, opening: str = "意气风发。") -> None:
        super().__init__(opening=opening)
        self.playback_reset_applied = False
        self.playback_reset_calls: list[int] = []
        self.playback_reset_floor_calls: list[int] = []
        self.playback_window_audio_start_sample = 8_950_720
        self.playback_window_audio_end_sample = 9_340_160
        self.playback_window_end_sample = 9_259_200
        self.playback_window_rms = 784.834
        self.playback_window_peak_abs = 12_344
        self.playback_window_all_zero = False
        self.asr_texts: list[str] = []

    async def ingest_audio(
        self,
        identity: SessionIdentity,
        frame: AudioFrame,
    ) -> Sequence[ASRResult]:
        scripted = self.finals.pop(frame.sequence, None)
        if scripted is None:
            return await super().ingest_audio(identity, frame)
        self.audio_calls.append(frame.sequence)
        text, start_sample = scripted
        if self.reply_calls > 0 and not self.playback_reset_applied:
            text = self.opening
        self.asr_texts.append(text)
        return (
            ASRResult(
                task_epoch=1,
                sentence_id=f"playback-window-{frame.sequence}",
                revision=1,
                capture_start_sample=start_sample,
                capture_end_sample=frame.capture_end_sample,
                text=text,
                is_final=True,
                confidence=0.99,
                stream_epoch=identity.stream_epoch,
            ),
        )

    async def reset_asr_after_playback(
        self,
        identity: SessionIdentity,
        *,
        playback_end_sample: int,
        playback_floor_sample: int,
    ) -> None:
        self.playback_reset_calls.append(playback_end_sample)
        self.playback_reset_floor_calls.append(playback_floor_sample)
        await super().reset_asr_after_playback(
            identity,
            playback_end_sample=playback_end_sample,
            playback_floor_sample=playback_floor_sample,
        )
        self.playback_reset_applied = True


def _device_identity(session_id: str) -> SessionIdentity:
    return SessionIdentity(
        session_id,
        account_id="account",
        device_id="device",
        client_type="device",
        subject_id="owner",
        binding_id="binding",
        binding_version=1,
        runtime_profile_version=1,
        audio_mode="interrupt_assist",
    )


class _StoryHarness(_Harness):
    """Production device runtime: input guard, interrupt_assist, no owner proof."""

    def __init__(self, identity: SessionIdentity, provider: _LongStoryProvider) -> None:
        super().__init__(identity, provider)
        self.story = provider
        if identity.client_type == "device":
            self.runtime = DuplexRuntime.create(
                session_id=identity.session_id,
                input_guard_enabled=True,
                barge_in_enabled=True,
                capture_release_holdoff_s=DEVICE_POST_PLAYBACK_HOLDOFF_S,
            )

    @property
    def context(self) -> Any:
        return self.registry.session_state(self.identity.session_id)

    def cancel_effects(self) -> list[Any]:
        return [
            message.realtime_effect
            for message in self.outputs
            if message.WhichOneof("event") == "realtime_effect"
            and message.realtime_effect.effect_kind
            == media_pb2.REALTIME_EFFECT_KIND_CANCEL_GENERATION
        ]

    def closed(self) -> bool:
        return (
            self.count("state", lambda state: state.state == media_pb2.CONVERSATION_STATE_CLOSED)
            > 0
        )

    def deliveries_for(self, fence: GenerationFence) -> list[dict[str, Any]]:
        return [
            delivery
            for delivery in self.deliveries
            if delivery["turn_id"] == fence.turn_id
            and delivery["generation_id"] == fence.generation_id
        ]

    async def reconnect(self) -> None:
        """The device's WSS was closed: it returns on the next stream epoch.

        Its uplink sample clock restarts at 0 (firmware ResetSessionState),
        exactly as ``stream_epoch=2034 sample=0`` in the 2026-09-29 log.
        """

        await self._requests.put(None)
        if self._reader is not None:
            await asyncio.wait_for(self._reader, timeout=2)
        self.identity = dataclasses.replace(
            self.identity, stream_epoch=self.identity.stream_epoch + 1
        )
        self.wire_identity = _proto_identity(self.identity)
        self._requests = asyncio.Queue()
        self._reader = asyncio.create_task(self._read(), name="story-reader-reconnected")
        accepted = self.count("accepted")
        await self.send(
            media_pb2.MediaToCore(
                hello=media_pb2.SessionHello(
                    identity=self.wire_identity,
                    interaction_authority=media_pb2.INTERACTION_AUTHORITY_PYTHON_AUTHORITATIVE,
                )
            )
        )
        await self.wait_for(lambda: self.count("accepted") == accepted + 1)
        self.sample = 0
        self._audio_sequence = 0

    async def screen_tap(self, *, wake_sample: int = 0) -> None:
        """The child taps the screen after a reconnect, as the firmware reports it."""

        resume = MediaEnvelope.create(
            type="listening.resume",
            event_id="listening-resume",
            session_id=self.identity.session_id,
            stream_epoch=self.identity.stream_epoch,
            sequence=1,
            payload={"wake_sample": wake_sample},
        )
        await self.send(
            media_pb2.MediaToCore(
                device=media_pb2.DeviceEvent(
                    identity=self.wire_identity,
                    event_type="listening.resume",
                    json_payload=resume.encode(),
                )
            )
        )

    async def start_story(self) -> GenerationFence:
        """The owner asks for a story; its first phrase is on the speaker."""

        await self.utterance("给我讲个故事", frames=25)
        await self.wait_for(lambda: self.count("audio") >= 1)
        assert self.runtime.assistant_speaking
        assert self.runtime.orchestrator.state is ConversationState.SPEAKING
        return self.runtime.fence

    async def assert_story_still_playing(self, story: GenerationFence) -> None:
        await asyncio.sleep(0.05)
        await self.settle()
        assert self.cancel_effects() == []
        assert self.runtime.fence.matches(story)
        assert self.runtime.orchestrator.state is ConversationState.SPEAKING
        reply_task = self.context.output.reply_task
        assert reply_task is not None and not reply_task.done()
        assert story not in self.story.cancelled

    def assert_story_stopped_session_open(self, story: GenerationFence) -> None:
        [effect] = self.cancel_effects()
        assert (effect.turn_id, effect.generation_id) == (
            story.turn_id,
            story.generation_id + 1,
        )
        assert effect.source_event_id == "voice_stop_command"
        # playback.flush made the device wait for the replacement generation's audio. A stop is followed by
        # no reply, so that generation must be cancelled too, or the device stays in SPEAKING (its mic state, its
        # screen) until the next reply or the 30 s silence close, and the child's next sentence is lost
        # (2026-10-01 soak: 5 of 5 stops). It must be a CANCEL: the edge has already cancelled this fence and
        # fails the whole Voice Core stream ("cancelled generation cannot be reactivated") for a COMPLETE, which
        # tore the device session down for 7 s in 20261001-stop-terminal-v1.
        replacement_events = [
            message.generation
            for message in self.outputs
            if message.WhichOneof("event") == "generation"
            and message.generation.generation_id == story.generation_id + 1
        ]
        if self.identity.client_type == "device":
            [terminal_generation] = replacement_events
            assert terminal_generation.action == media_pb2.GENERATION_ACTION_CANCEL
            assert terminal_generation.turn_id == story.turn_id
            assert terminal_generation.reason == "voice_stop_command"
        else:
            assert replacement_events == []  # only the firmware waits for the replacement's audio
        assert story in self.story.cancelled
        terminal = [d for d in self.deliveries_for(story) if d["terminal_event"]]
        assert [d["terminal_event"] for d in terminal] == ["preempted"]
        assert self.runtime.fence.generation_id == story.generation_id + 1
        assert self.runtime.orchestrator.state is ConversationState.LISTENING
        assert not self.runtime.assistant_speaking
        assert self.phases[-1]["to"] == "listening"
        # A stop is a control turn: no LLM turn, no second reply, no close.
        assert self.story.reply_calls == 1
        assert _user_turn_texts(self.context) == ["给我讲个故事"]
        assert not self.closed()
        assert not self.context.standby_requested and not self.context.closed


async def _run_story(
    identity: SessionIdentity,
    script: Any,
    *,
    opening: str = _STORY_OPENING,
    story_call: int = 1,
    gate_call: int | None = None,
) -> None:
    provider = _LongStoryProvider(opening, story_call=story_call)
    if gate_call is not None:
        provider.gate_call = gate_call
        provider.first_frame_gate = asyncio.Event()
    harness = _StoryHarness(identity, provider)
    await harness.start()
    try:
        await script(harness)
    finally:
        provider.release.set()
        await harness.close()


@pytest.mark.asyncio
async def test_device_stop_word_without_vad_stops_the_story_and_keeps_listening() -> None:
    """Field 2026-09-29 session ef14272f: FunASR finals 「停」 x3, nothing happened."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        # No VAD edge during playback: only uplink audio carrying the final.
        await harness.audio_frames(15, final_text="停")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)

        # The conversation continues: the next question gets its own reply.
        await harness.utterance("换一个故事吧", frames=25)
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context) == ["给我讲个故事", "换一个故事吧"]
        assert not harness.closed()

    await _run_story(_device_identity("stop-word-story"), script)


@pytest.mark.asyncio
async def test_a_stop_that_needed_no_device_flush_cancels_no_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The terminal belongs to the replacement the flush installed: without a flush there is none."""

    async def script(harness: _StoryHarness) -> None:
        monkeypatch.setattr(
            type(harness.registry),
            "_device_playback_flush_required",
            staticmethod(lambda _context, _fence: False),
        )
        story = await harness.start_story()
        await harness.audio_frames(15, final_text="停")
        await harness.wait_for(
            lambda: harness.runtime.fence.generation_id == story.generation_id + 1
        )
        await harness.settle()
        assert harness.cancel_effects() == []
        assert not [
            message
            for message in harness.outputs
            if message.WhichOneof("event") == "generation"
            and message.generation.generation_id == story.generation_id + 1
        ]

    await _run_story(_device_identity("stop-without-flush"), script)


@pytest.mark.asyncio
async def test_device_stop_word_commits_without_earlier_playback_candidates() -> None:
    """Field 2026-09-29 session d239d158: 「……停」 merged, routed as chat, held."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        # Uplink speech during the story that no endpoint may ever pick up:
        # without owner proof it is a held candidate, not a user turn.
        await harness.audio_frames(20, final_text="嗯")
        await harness.audio_frames(15, final_text="停")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)

    await _run_story(_device_identity("stop-word-after-candidate"), script)


@pytest.mark.asyncio
async def test_device_stop_waits_for_its_final_not_the_partial() -> None:
    """A partial 「等等」 may still grow into a question; only the final stops."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        harness.story.partials[harness._audio_sequence + 9] = ("等等", harness.sample)
        await harness.audio_frames(10)
        await harness.assert_story_still_playing(story)
        await harness.audio_frames(10, final_text="等等")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)

    await _run_story(_device_identity("stop-word-partial"), script)


@pytest.mark.asyncio
async def test_device_repeated_stop_word_stops_the_story() -> None:
    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(15, final_text="停停")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)

    await _run_story(_device_identity("stop-word-repeated"), script)


@pytest.mark.asyncio
async def test_device_wait_partial_does_not_stop_but_its_question_final_does() -> None:
    """A partial 「等一下」 may still grow into a question; the final stops and is answered."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        harness.story.partials[harness._audio_sequence + 9] = ("等一下", harness.sample)
        await harness.audio_frames(10)
        await harness.assert_story_still_playing(story)
        await harness.audio_frames(10, final_text="等一下我想问下周三")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert len(harness.cancel_effects()) == 1
        assert _user_turn_texts(harness.context) == ["给我讲个故事", "等一下我想问下周三"]
        assert not harness.closed()

    await _run_story(_device_identity("stop-word-grows"), script)


@pytest.mark.asyncio
async def test_device_stop_is_allowed_when_the_playing_line_has_no_stop_character() -> None:
    """A stop against a line without 「停」 is the owner's command, not echo."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(15, final_text="停")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)

    await _run_story(
        _device_identity("stop-word-clean-line"),
        script,
        opening="小兔子跑到河边，大声喊。",
    )


@pytest.mark.asyncio
async def test_device_story_saying_stop_does_not_interrupt_itself() -> None:
    """The reply's own 「停！」 on the open microphone is echo, not a command."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(15, final_text="停！")
        await harness.assert_story_still_playing(story)
        assert harness.context.pending.turn_endpoint_sample is None

    await _run_story(
        _device_identity("stop-word-echo"),
        script,
        opening="小兔子跑到河边，大喊一声：停！",
    )


@pytest.mark.asyncio
async def test_device_plain_question_during_story_stops_and_is_answered() -> None:
    """Four or more spoken characters are a question even with no stop marker."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text="我们下午几点出发")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        [effect] = harness.cancel_effects()
        assert effect.turn_id == story.turn_id
        assert _user_turn_texts(harness.context) == ["给我讲个故事", "我们下午几点出发"]
        assert not harness.closed()

    await _run_story(_device_identity("plain-question-barge-in"), script)


@pytest.mark.asyncio
async def test_device_question_mid_story_stops_the_reply_and_answers_it() -> None:
    """Soak 2026-10-29 t017: a whole new question was refused as ``not_stop_word``."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        question = "等一下，我想问另一个问题，云是怎么变出来的？"
        old_frame = harness.last("audio")
        question_start = harness.sample
        await harness.audio_frames(30, final_text=question)
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        [effect] = harness.cancel_effects()
        assert effect.turn_id == story.turn_id
        assert _user_turn_texts(harness.context) == ["给我讲个故事", question]
        assert harness.story.playback_reset_samples == []
        assert not harness.closed()
        await harness.wait_for(lambda: harness.last("audio").generation_id > story.generation_id)
        first_answer = harness.runtime.fence
        answer_frame = harness.last("audio")
        duplicate = ASRResult(
            stream_epoch=harness.context.stream_epoch, task_epoch=1, sentence_id="late-terminal",
            revision=2, capture_start_sample=question_start, capture_end_sample=harness.sample,
            text=question, is_final=True,
        )
        await harness.registry.accept_asr_result(harness.identity.session_id, duplicate)
        await harness._report_playback(media_pb2.PLAYBACK_EVENT_TYPE_PROGRESS, old_frame)
        await harness._report_playback(media_pb2.PLAYBACK_EVENT_TYPE_ENDED, answer_frame)
        await harness.settle()
        assert harness.runtime.fence == first_answer
        assert len(harness.cancel_effects()) == 1
        assert harness.deliveries_for(story)[-1]["terminal_event"] == "preempted"
        terminal = harness.deliveries_for(first_answer)[-1]
        assert terminal["actual_heard"] and terminal["playback_ended"]
        await harness.utterance("为什么水会结成冰？", frames=25)
        await harness.wait_for(lambda: harness.story.reply_calls == 3)

    await _run_story(_device_identity("content-barge-in-question"), script)


@pytest.mark.asyncio
async def test_new_question_can_interrupt_the_first_replacement_while_it_plays() -> None:
    async def scenario(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        harness.story.story_call = 2
        await harness.audio_frames(30, final_text="云是怎么形成的？")
        await harness.wait_for(lambda: harness.last("audio").turn_id > story.turn_id)
        first_answer = harness.runtime.fence
        await harness.audio_frames(30, final_text="我还想问，为什么水会结成冰？")
        await harness.wait_for(lambda: harness.last("audio").turn_id > first_answer.turn_id)
        assert [effect.turn_id for effect in harness.cancel_effects()] == [story.turn_id, first_answer.turn_id]
        assert harness.deliveries_for(first_answer)[-1]["terminal_event"] == "preempted"

    await _run_story(_device_identity("new-question-during-replacement"), scenario)


@pytest.mark.asyncio
async def test_device_question_starting_before_the_first_frame_still_barges() -> None:
    """A question already under way when the reply starts may still stop it.

    Product line: a content question begun before the first frame is allowed to
    barge.  Only a tail that ends at the reply's edge is refused.
    """

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        await harness.audio_frames(20, final_text="云是怎么变出来的？")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        await harness.audio_frames(20)
        harness.story.first_frame_gate.set()
        await harness.wait_for(
            lambda: harness.context.output.playback_started is not None
        )
        started = harness.context.output.playback_started[1]
        reply = harness.runtime.fence

        # The question began 0.1 s before the first frame and is still being
        # spoken 2 s into the reply.
        await harness.audio_frames(100)
        harness.provider.finals[harness._audio_sequence] = (
            "为什么天是蓝的",
            started - 1_600,
        )
        await harness.audio_frames(1)
        await harness.wait_for(lambda: harness.story.reply_calls == 3)
        assert not harness.runtime.fence.matches(reply)
        assert not harness.closed()

    await _run_story(_device_identity("pre-first-frame-question"), script, gate_call=2)


@pytest.mark.asyncio
async def test_device_final_recorded_before_the_reply_started_does_not_barge() -> None:
    """Soak 2026-10-30 t017: pre-playback finals cancelled each reply they never heard.

    Five finals decoded from audio the device captured before the reply's first
    frame each stopped it milliseconds later; the replacement reply repeated the
    loop until real speech arrived.
    """

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        await harness.audio_frames(20, final_text="云是怎么变出来的？")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        # The reply is still synthesizing while the uplink keeps moving: t017
        # had 1.9 s between the commit and the first frame.
        await harness.audio_frames(20)
        harness.story.first_frame_gate.set()
        await harness.wait_for(
            lambda: harness.context.output.playback_started is not None
        )
        started = harness.context.output.playback_started[1]
        reply = harness.runtime.fence
        assert harness.runtime.assistant_speaking
        cancels = len(harness.cancel_effects())

        harness.provider.finals[harness._audio_sequence] = (
            "我们下午几点出发",
            started - 3_200,
        )
        await harness.audio_frames(1)
        await asyncio.sleep(0.05)
        await harness.settle()
        assert harness.context.pending.content_barge_in is False
        assert len(harness.cancel_effects()) == cancels
        assert harness.runtime.fence.matches(reply)
        assert harness.story.reply_calls == 2

        # A question heard while the reply plays still stops it and is answered.
        await harness.audio_frames(10, final_text="那我们明天出门要带伞吗")
        await harness.wait_for(lambda: harness.story.reply_calls == 3)
        assert not harness.runtime.fence.matches(reply)
        assert "我们下午几点出发" not in _user_turn_texts(harness.context)
        assert not harness.closed()

    await _run_story(_device_identity("pre-playback-tail"), script, gate_call=2)


@pytest.mark.asyncio
async def test_device_tail_final_inside_a_wordless_pin_does_not_stop_the_reply() -> None:
    """A final that starts inside the turn already handled is that turn's tail.

    The pin holds no words, so the rule that lets a later question take it must
    not reach audio the turn already covered: this would otherwise stop the
    reply on a re-finalization of its own input.
    """

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(5)
        turn_start = harness.sample
        await harness.vad_start(turn_start)
        await harness.audio_frames(5)  # noise: the ASR hears no words
        await harness.vad_end(harness.sample)
        pending = harness.context.pending
        assert pending.turn_start_sample == turn_start
        assert pending.turn_endpoint_sample == harness.sample
        await _accept_media_asr_final(
            harness.registry,
            harness.identity,
            sentence_id="tail-final",
            start_sample=turn_start + 800,
            end_sample=turn_start + 2_400,
            text="云是怎么变出来的？",
        )
        await harness.assert_story_still_playing(story)
        assert harness.context.pending.content_barge_in is False
        assert harness.story.reply_calls == 1

    await _run_story(_device_identity("tail-final-overlap"), script)


@pytest.mark.asyncio
async def test_device_question_growing_past_the_answered_turn_stops_the_reply() -> None:
    """Soak 2026-10-30 t019: one ASR segment kept growing over the reply.

    Its head lay inside the range the playing reply already answered, so every
    revision was refused as that turn's tail even though the rest was the
    owner's new question, and the reply played to its end.
    """

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(5)
        turn_start = harness.sample
        pending = harness.context.pending
        # Field t019: the turn the reply answers has a VAD end but no ASR
        # endpoint yet, and the ASR keeps re-emitting one segment from inside it.
        pending.turn_start_sample = turn_start
        pending.turn_end_sample = turn_start + 1_500
        assert pending.turn_endpoint_sample is None
        question = "等一下，我想问另一个问题，云是怎么变出来的？"
        await _accept_media_asr_final(
            harness.registry,
            harness.identity,
            sentence_id="growing-final",
            start_sample=turn_start + 800,
            end_sample=turn_start + 33_000,
            text=question,
        )
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        [effect] = harness.cancel_effects()
        assert effect.turn_id == story.turn_id
        assert _user_turn_texts(harness.context) == ["给我讲个故事", question]
        assert not harness.closed()

    await _run_story(_device_identity("growing-question-barge"), script)


@pytest.mark.asyncio
async def test_device_question_starting_before_its_vad_edge_still_stops_the_reply() -> None:
    """Live speech may begin a little before the VAD edge detects it.

    The open turn holds fresh user speech, so a question final that starts
    before the VAD start is still the owner's new question and must stop the
    reply (soak turn 18: the ASR began 0.15 s before its VAD start).
    """

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(5)
        turn_start = harness.sample
        await harness.vad_start(turn_start)
        assert harness.runtime.floor.fresh_user_speech is True
        question = "我们下午几点出发"
        await _accept_media_asr_final(
            harness.registry,
            harness.identity,
            sentence_id="early-final",
            start_sample=turn_start - 320,
            end_sample=turn_start + 6_400,
            text=question,
        )
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        [effect] = harness.cancel_effects()
        assert effect.turn_id == story.turn_id
        assert _user_turn_texts(harness.context) == ["给我讲个故事", question]
        assert not harness.closed()

    await _run_story(_device_identity("question-before-vad-edge"), script)


@pytest.mark.asyncio
async def test_device_question_replaces_a_wordless_pin_at_the_turn_start() -> None:
    """Soak 2026-10-30 t019: a wordless VAD pinned its own start.

    The owner's question then arrived after that pin and was refused as
    ``endpoint_already_pinned`` until the ASR tail timeout discarded the turn,
    so the story played on.  A pin whose range holds no words has nothing to
    lose: the content question takes it over, as a stop word already does.
    """

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(5)
        await harness.vad_start(harness.sample)
        pending = harness.context.pending
        pending.turn_endpoint_sample = pending.turn_start_sample
        question = "等一下，我想问另一个问题，云是怎么变出来的？"
        await harness.audio_frames(30, final_text=question)
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        [effect] = harness.cancel_effects()
        assert effect.turn_id == story.turn_id
        assert _user_turn_texts(harness.context) == ["给我讲个故事", question]
        assert not harness.closed()

    await _run_story(_device_identity("wordless-pin-question"), script)


@pytest.mark.asyncio
async def test_device_backchannel_mid_story_does_not_stop() -> None:
    """Soak 2026-10-29 t018: 「嗯。」 is agreement, not a new question."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(15, final_text="嗯。")
        await harness.assert_story_still_playing(story)
        assert harness.context.pending.turn_endpoint_sample is None
        assert harness.story.reply_calls == 1
        assert _user_turn_texts(harness.context) == ["给我讲个故事"]

    await _run_story(_device_identity("content-barge-in-backchannel"), script)


@pytest.mark.asyncio
async def test_device_playback_echo_plus_backchannel_does_not_stop_the_story() -> None:
    """A final made of the playing line plus 「嗯」 stays on the reply side."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        harness.runtime.input_guard.enabled = False
        echo_start_sample = harness.sample
        await harness.audio_frames(
            15,
            final_text="从前有一座山，山里有一座庙，嗯。",
        )
        assert (echo_start_sample, harness.sample) == (8_000, 12_800)
        await harness.assert_story_still_playing(story)
        assert harness.context.pending.turn_endpoint_sample is None
        assert harness.story.reply_calls == 1

        question_start_sample = harness.sample
        await harness.audio_frames(
            15,
            final_text="嗯，等一下，我想问云是怎么变出来的？",
        )
        assert (question_start_sample, harness.sample) == (12_800, 17_600)
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context)[-1] == "嗯，等一下，我想问云是怎么变出来的？"

    await _run_story(
        _device_identity("content-barge-in-echo-backchannel"),
        script,
        opening="从前有一座山，山里有一座庙，庙里有一个老和尚。",
    )


@pytest.mark.asyncio
async def test_interrupt_assist_nonzero_playback_echo_resets_before_next_user_turn() -> None:
    """A t037-shaped echo window must not keep the next final on the reply task."""

    provider = _PlaybackWindowStoryProvider()
    harness = _StoryHarness(_device_identity("interrupt-assist-quiet-window"), provider)
    await harness.start()
    try:
        await harness.start_story()
        provider.release.set()
        await harness.wait_for(lambda: harness.context.output.provider_complete)
        await harness.playback_ended()
        assert provider.playback_window_audio_start_sample == 8_950_720
        assert provider.playback_window_audio_end_sample == 9_340_160
        assert provider.playback_window_end_sample == 9_259_200
        assert provider.playback_window_rms == pytest.approx(784.834)
        assert provider.playback_window_peak_abs == 12_344
        assert provider.playback_window_all_zero is False
        playback_boundary = harness.context.last_playback_end_sample
        assert playback_boundary is not None
        assert provider.playback_reset_calls == [playback_boundary - 12_800]
        assert provider.playback_reset_floor_calls == [playback_boundary]
        assert provider.playback_reset_applied is True

        await harness.audio_frames(150)  # 3.0 s after playback ended
        await harness.utterance("我想喝水了", frames=25)
        await harness.wait_for(lambda: provider.reply_calls == 2)

        assert _user_turn_texts(harness.context) == ["给我讲个故事", "我想喝水了"]
        assert provider.asr_texts[-1] == "我想喝水了"
        assert (
            harness.runtime.orchestrator.metrics.get(
                "guarded_user_input_total",
                {"reason": "assistant_echo"},
            )
            == 0
        )
    finally:
        provider.release.set()
        await harness.close()


@pytest.mark.asyncio
async def test_device_garbled_echo_of_the_story_is_not_a_question() -> None:
    """A fuzzy repeat of the announced line (12+ chars) is the reply's own voice."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(15, final_text="从前有一座山，山里有一座庙，庙里有一个小和尚。")
        await harness.assert_story_still_playing(story)
        assert harness.context.pending.turn_endpoint_sample is None
        assert harness.story.reply_calls == 1

    await _run_story(
        _device_identity("content-barge-in-fuzzy-echo"),
        script,
        opening="从前有一座山，山里有一座庙，庙里有一个老和尚。",
    )


@pytest.mark.asyncio
async def test_device_echo_of_the_playing_line_is_not_a_question() -> None:
    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(15, final_text="小兔子跑到河边")
        await harness.assert_story_still_playing(story)
        assert harness.context.pending.turn_endpoint_sample is None

    await _run_story(
        _device_identity("content-barge-in-echo"),
        script,
        opening="小兔子跑到河边，大声喊。",
    )


@pytest.mark.asyncio
async def test_device_misheard_stop_read_as_farewell_cannot_block_the_next_stop() -> None:
    """Simulated trials 2026-09-29: the owner's 「停」 heard as 「行」 mid-story.

    Not a lexical stop, the final went to the semantic close classifier, which
    read it as a farewell and pinned ``media early conversation-close endpoint
    source=semantic_final``.  During playback that turn can only be held, but
    its endpoint stood while the commit resolved the merged playback-window
    text: the owner's clear 「停」 found it in place, was refused, and was
    cleared with the held turn, so the story played on to its end.
    """

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        merged_verdict = asyncio.Event()

        async def close_verdict(text: str) -> bool:
            if "嗯" in text and "行" in text:
                await merged_verdict.wait()  # classifier latency on merged text
            return "行" in text

        harness.runtime.set_conversation_close_semantic_resolver(close_verdict)
        try:
            await harness.audio_frames(20, final_text="嗯")
            await harness.audio_frames(15, final_text="行。")
            assert harness.context.pending.turn_endpoint_sample is None
            await harness.audio_frames(15, final_text="停")
        finally:
            merged_verdict.set()
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)

    await _run_story(_device_identity("misheard-stop-as-farewell"), script)


@pytest.mark.asyncio
async def test_device_stop_word_takes_over_an_endpoint_held_by_a_textless_vad() -> None:
    """Field 2026-10-02 (soak10, DeepSeek): a VAD edge with no words held the stop out.

    The device VAD ended on room noise while the story played.  That empty turn kept
    its endpoint for 3-6 s, until the ASR tail timeout discarded it, and every final
    in between was refused as ``endpoint_already_pinned``: 「停」 never stopped the story.
    The empty turn has nothing to lose, so the stop word takes its endpoint.
    """

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.vad_start(harness.sample)
        await harness.audio_frames(10)  # noise: the ASR hears no words
        await harness.vad_end(harness.sample)
        assert harness.context.pending.turn_endpoint_sample is not None
        provisional = harness.context.projection.provisional
        assert provisional is None or not provisional.text.strip()

        await harness.audio_frames(15, final_text="停")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)

    await _run_story(_device_identity("textless-vad-holds-stop"), script)


@pytest.mark.asyncio
async def test_device_stop_word_takes_over_a_pin_the_turn_outgrew() -> None:
    """Field 2026-10-21 (session 74cdaf88 S1): start moved past the pinned endpoint.

    A VAD end pinned 236480, then the turn reopened at 250880.  ``start < endpoint``
    was false, so the pinned range was never asked whether it held words and the
    recognized stop final (stop_word=True, text_len=2) was refused as
    ``endpoint_already_pinned`` until the ASR tail timeout discarded the turn.
    """

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        pending = harness.context.pending
        pending.turn_endpoint_sample = harness.sample - 8_000
        pending.turn_start_sample = harness.sample
        assert pending.turn_start_sample > pending.turn_endpoint_sample

        await harness.audio_frames(15, final_text="停。")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)

    await _run_story(_device_identity("stale-inverted-pin"), script)


@pytest.mark.asyncio
async def test_device_story_saying_goodbye_does_not_end_itself() -> None:
    """The reply's own 「再见！」 on the open microphone is echo, not a farewell."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(15, final_text="再见！")
        await harness.assert_story_still_playing(story)
        assert harness.context.pending.turn_endpoint_sample is None
        assert not harness.closed()
        # Nothing is pinned, so the owner's real stop still ends the story.
        await harness.audio_frames(15, final_text="停")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)

    await _run_story(
        _device_identity("farewell-echo"),
        script,
        opening="小熊挥挥手，对月亮说：再见！",
    )


@pytest.mark.asyncio
async def test_device_clock_question_during_story_cannot_pin_over_the_stop(
    device_media_session: Any,
) -> None:
    """A stable clock-fact partial during playback is held like its final.

    Its pinned endpoint would refuse the owner's 「停一下」 while the held
    commit ran, exactly like the misread farewell above.
    """

    window = await device_media_session("clock-partial-during-playback")
    for revision in (1, 2):
        await _accept_media_asr_decision(
            window.registry,
            window.identity,
            sentence_id="clock-partial",
            start_sample=16_000,
            end_sample=24_000 + revision,
            text="现在几点了",
            revision=revision,
            is_final=False,
        )
        if revision == 1:
            await asyncio.sleep(0.65)
    assert window.context.pending.turn_endpoint_sample is None

    await _accept_media_asr_final(
        window.registry,
        window.identity,
        sentence_id="owner-stop",
        start_sample=40_000,
        end_sample=46_400,
        text="停一下",
    )
    assert window.context.pending.turn_endpoint_sample == 46_400


@pytest.mark.asyncio
async def test_device_question_begun_before_playback_end_is_answered_without_vad() -> None:
    """Field 2026-09-29 session 6b38ba46, over the public stream.

    The owner starts the next question 0.5 s before the reply's playback ack
    and talks on for 3.5 s.  The device sent no VAD edge (suppressed during
    playback), so only the final itself can endpoint the question.
    """

    async def script(harness: _StoryHarness) -> None:
        await harness.utterance("你好", frames=25)
        await harness.wait_for(lambda: harness.count("audio") >= 1)
        await harness.audio_frames(50)  # the reply plays, echo on the uplink
        owner_start = harness.sample
        await harness.audio_frames(25)
        await harness.playback_ended()
        boundary = harness.context.last_playback_end_sample
        assert boundary is not None and owner_start < boundary
        question = "那我明天出门要带伞吗"
        harness.story.finals[harness._audio_sequence + 174] = (question, owner_start)
        await harness.audio_frames(175)
        await harness.wait_for(lambda: harness.story.reply_calls == 2, timeout=4.0)
        assert _user_turn_texts(harness.context) == ["你好", question]

    await _run_story(_device_identity("question-before-playback-end"), script, story_call=0)


@pytest.mark.asyncio
async def test_device_comma_final_inside_an_open_vad_after_playback_does_not_end_the_turn() -> None:
    """Soak 2026-10-29 t042: a final at a comma, 62 s after playback, ended the turn."""

    async def script(harness: _StoryHarness) -> None:
        await harness.utterance("你好", frames=25)
        await harness.wait_for(lambda: harness.count("audio") >= 1)
        await harness.audio_frames(60)
        await harness.playback_ended()
        await harness.audio_frames(60)
        await harness.vad_start(harness.sample)
        await harness.audio_frames(25, final_text="我又回来啦，")
        await asyncio.sleep(1.5)
        await harness.audio_frames(25, final_text="你还记得我今天画的什么吗？")
        await harness.vad_end(harness.sample)
        await harness.wait_for(lambda: harness.story.reply_calls >= 2, timeout=5.0)
        await asyncio.sleep(1.5)
        assert _user_turn_texts(harness.context) == [
            "你好",
            "我又回来啦， 你还记得我今天画的什么吗？",
        ]

    await _run_story(_device_identity("comma-final-in-open-vad"), script, story_call=0)


@pytest.mark.asyncio
async def test_device_farewell_during_story_still_ends_the_session() -> None:
    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        context = harness.context
        await harness.audio_frames(15, final_text="再见")
        await harness.wait_for(harness.closed)
        assert context.standby_requested
        assert context.standby_reason == "conversation_end_explicit"
        assert harness.cancel_effects() == []
        assert harness.story.reply_calls == 1

    await _run_story(_device_identity("farewell-during-story"), script)


@pytest.mark.asyncio
async def test_device_farewell_after_a_held_candidate_still_ends_the_session() -> None:
    """A farewell during playback commits on its own interval, like a stop.

    Any playback-window candidate held before it (echo, or speech without
    owner authority) merged into 「嗯 再见」, routed as chat and was
    held for missing owner authority: the story played on.
    """

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        context = harness.context
        await harness.audio_frames(20, final_text="嗯")
        await harness.audio_frames(15, final_text="再见")
        await harness.wait_for(harness.closed)
        assert context.standby_requested
        assert context.standby_reason == "conversation_end_explicit"
        assert harness.cancel_effects() == []
        assert harness.story.reply_calls == 1

    await _run_story(_device_identity("farewell-after-candidate"), script)


@pytest.mark.asyncio
async def test_device_farewell_partial_during_story_waits_for_final() -> None:
    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        context = harness.context
        await harness.audio_frames(20, final_text="嗯")
        harness.story.partials[harness._audio_sequence + 9] = ("再见", harness.sample)
        await harness.audio_frames(10)
        assert not harness.closed()
        assert not context.standby_requested
        assert context.pending.conversation_close_endpoint_pinned is None
        await harness.audio_frames(15, final_text="再见")
        await harness.wait_for(harness.closed)
        assert context.standby_reason == "conversation_end_explicit"
        assert harness.story.reply_calls == 1

    await _run_story(_device_identity("farewell-partial-after-candidate"), script)


@pytest.mark.asyncio
async def test_h5_vad_endpointed_stop_word_stops_the_reply() -> None:
    """The commit path itself used to report listening while the reply played on."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.utterance("停一下", frames=15)
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        assert harness.count("generation", _is_action(media_pb2.GENERATION_ACTION_START)) == 1

    await _run_story(_h5_identity("h5-stop-word"), script)


@pytest.mark.asyncio
async def test_h5_reply_echo_of_stop_word_is_not_a_command() -> None:
    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.utterance("停", frames=15)
        await harness.assert_story_still_playing(story)

    await _run_story(
        _h5_identity("h5-stop-word-echo"),
        script,
        opening="小兔子跑到河边，大喊一声：停！",
    )


@pytest.mark.asyncio
async def test_device_stop_after_playback_window_finals_is_its_own_turn(
    device_media_session: Any,
) -> None:
    """Epoch-1955 overlap window: five finals buffered while a reply owned output.

    Merged with that window the stop would read 「AAA BBBB … 停一下」, route
    as chat and be held for missing owner authority.  It commits alone and
    reaches the Router as the stop command it is.
    """

    window = await device_media_session("stop-after-overlap-window")
    await _feed_playback_window_finals(window)
    assert window.context.pending.turn_start_sample == 158_560
    await _accept_media_asr_final(
        window.registry,
        window.identity,
        sentence_id="owner-stop",
        start_sample=400_000,
        end_sample=406_400,
        text="停一下",
    )
    await _wait_until(lambda: window.context.pending.turn_start_sample is None, timeout=2.0)
    metrics = window.context.runtime.orchestrator.metrics
    assert metrics.get("guarded_user_input_total", {"reason": "interrupt_command_only"}) == 1
    assert window.provider.prepared == []
    assert _user_turn_texts(window.context) == []
    assert not window.context.standby_requested


@pytest.mark.asyncio
async def test_device_utterance_after_stop_and_reconnect_is_one_answered_turn() -> None:
    """Field 2026-09-29 session 2eb6ba0f: after the spoken stop the device came back.

    Edge closed the WSS on the flushed generation's ``playback.ended`` and the
    device reconnected on stream epoch 2034, its uplink clock back at 0.  The
    previous epoch's playback boundary (90560) then endpointed the new
    request as a post-playback follow-up.  Sample positions do not cross an
    epoch: the utterance must commit whole at its VAD end and be answered.
    """

    async def script(harness: _StoryHarness) -> None:
        # The greeting plays out, leaving a playback boundary in epoch 1.
        await harness.utterance("你好", frames=25)
        await harness.wait_for(lambda: harness.count("audio") >= 1)
        await harness.playback_ended()
        assert harness.context.last_playback_end_sample is not None
        await harness.utterance("给我讲个故事", frames=25)
        await harness.wait_for(lambda: harness.count("audio") >= 2)
        story = harness.runtime.fence
        await harness.audio_frames(15, final_text="停")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        assert story in harness.story.cancelled

        harness.registry.resume_listening_capture(harness.context, wake_sample=harness.sample, cause="screen_tap")
        assert harness.context.listening_capture_resume_sample == harness.sample
        await harness.reconnect()
        assert harness.context.listening_capture_resume_sample is None
        await harness.screen_tap()
        # Past the old boundary on the new clock; the owner pauses mid-request
        # longer than the follow-up grace while the device VAD stays open.
        await harness.audio_frames(75)
        await harness.vad_start(harness.sample)
        await harness.audio_frames(10, final_text="讲一个")
        await asyncio.sleep(1.5)
        await harness.audio_frames(15, final_text="短一点的故事")
        await harness.vad_end(harness.sample)
        await harness.wait_for(lambda: harness.story.reply_calls == 3)

        turns = _user_turn_texts(harness.context)
        assert turns[:2] == ["你好", "给我讲个故事"]
        assert len(turns) == 3
        assert "讲一个" in turns[2] and "短一点的故事" in turns[2]
        assert not harness.closed()

    await _run_story(_device_identity("stop-then-reconnect"), script, story_call=2)


@pytest.mark.asyncio
async def test_device_question_after_a_spoken_stop_is_answered_without_vad() -> None:
    """Field 2026-10-02 round 10 t005: nothing had played out in that session.

    The greeting was superseded and both replies were cut by a spoken stop,
    so no playback boundary was ever recorded.  The next question's final
    came with no device VAD edge, the post-playback follow-up endpoint
    skipped it (no boundary), nothing endpointed it, and the edge closed the
    session 30 s later.  A spoken stop ends the speaker window too.
    """

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        assert harness.context.last_playback_end_sample is None
        await harness.audio_frames(15, final_text="停")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        # The owner pauses past the 0.8 s echo margin, then asks: no VAD edge.
        await harness.audio_frames(60)
        await harness.audio_frames(25, final_text="换一个故事吧")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context) == ["给我讲个故事", "换一个故事吧"]
        assert not harness.closed()

    await _run_story(_device_identity("question-after-stop-no-vad"), script)


@pytest.mark.asyncio
async def test_device_echo_tail_inside_the_margin_after_a_spoken_stop_is_no_turn() -> None:
    """The speaker can still sound when the stop lands: a final that ends
    inside the echo margin after the stop stays a candidate, never a turn."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(15, final_text="停")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        boundary = harness.context.last_playback_end_sample
        assert boundary is not None
        await harness.audio_frames(20, final_text="山里有一座庙")
        assert harness.sample < boundary
        await asyncio.sleep(1.5)  # past the follow-up endpoint grace
        await harness.settle()
        assert harness.story.reply_calls == 1
        assert _user_turn_texts(harness.context) == ["给我讲个故事"]

    await _run_story(_device_identity("echo-tail-after-stop"), script)


@pytest.mark.asyncio
async def test_device_question_after_a_stop_word_at_the_natural_end_is_answered() -> None:
    """Field 2026-10-02 round 10 t015: 「停」 landed as the reply ended by itself.

    The 「停」 final began inside the 0.8 s echo margin, was split off the
    playback window (``boundary=unvoiced_gap``) and became the pending turn,
    with nothing left to stop.  The next question's final lay wholly after
    the boundary, but the split no longer saw a playback overlap and the
    follow-up endpoint saw a pending turn begun inside the echo window: each
    left the reset to the other, and the question waited for a VAD edge
    that never came.  The stale pre-boundary turn gives way to the question.
    """

    async def script(harness: _StoryHarness) -> None:
        await harness.utterance("你好", frames=25)
        await harness.wait_for(lambda: harness.count("audio") >= 1)
        await harness.audio_frames(20, final_text="嗯")  # a playback-window candidate
        await harness.audio_frames(140)
        await harness.playback_ended()
        boundary = harness.context.last_playback_end_sample
        assert boundary is not None
        stop_start = harness.sample
        await harness.audio_frames(15, final_text="停")
        assert stop_start < boundary and harness.sample < boundary
        assert harness.context.pending.turn_start_sample == stop_start
        await harness.audio_frames(150)  # more than 2.5 s without a word
        await harness.audio_frames(25, final_text="给我讲一个故事吧")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context) == ["你好", "给我讲一个故事吧"]
        assert not harness.closed()

    await _run_story(_device_identity("question-after-stop-at-natural-end"), script, story_call=0)


@pytest.mark.asyncio
async def test_device_speech_begun_inside_the_echo_margin_stays_one_turn_with_vad() -> None:
    """Owner speech that starts just after the reply ended and goes on past
    the boundary is one utterance while the device VAD tracks it: only a
    candidate that overlapped the playback may be cut at the boundary."""

    async def script(harness: _StoryHarness) -> None:
        await harness.utterance("你好", frames=25)
        await harness.wait_for(lambda: harness.count("audio") >= 1)
        await harness.audio_frames(50)
        await harness.playback_ended()
        boundary = harness.context.last_playback_end_sample
        assert boundary is not None
        await harness.vad_start(harness.sample)
        await harness.audio_frames(15, final_text="讲一个")
        assert harness.sample < boundary
        await harness.audio_frames(60)
        await harness.audio_frames(25, final_text="短一点的故事")
        await harness.vad_end(harness.sample)
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        turns = _user_turn_texts(harness.context)
        assert len(turns) == 2
        assert "讲一个" in turns[1] and "短一点的故事" in turns[1]

    await _run_story(_device_identity("speech-inside-echo-margin-with-vad"), script, story_call=0)


class _TaskScriptProvider(_LongStoryProvider):
    """Adapter-shaped results: provider task epochs advance, sentence ids restart.

    FunASR numbers sentences from 1 in every task, so after a VAD-end task
    rotation the next task's first result carries sentence id 1 again.
    """

    def __init__(self, *, story_call: int = 1) -> None:
        super().__init__(story_call=story_call)
        self.by_end: dict[tuple[int, int], ASRResult] = {}

    async def ingest_audio(
        self,
        identity: SessionIdentity,
        frame: AudioFrame,
    ) -> Sequence[ASRResult]:
        scripted = self.by_end.pop((frame.identity.stream_epoch, frame.capture_end_sample), None)
        if scripted is None:
            return await super().ingest_audio(identity, frame)
        self.audio_calls.append(frame.sequence)
        return (scripted,)


class _FarewellStoryProvider(_TaskScriptProvider):
    """Story provider whose output seam speaks only the approved farewell."""

    def __init__(self) -> None:
        super().__init__()
        self.output_texts: list[str] = []

    def generate_output(
        self,
        _identity: SessionIdentity,
        intent: Any,
        _fence: GenerationFence,
        *,
        work_id: str,
        source_start_sample: int,
    ) -> AsyncIterator[MediaReplyChunk]:
        _ = work_id
        text = str(intent.tts_source)
        if text != FAREWELL_STANDBY_PHRASE:
            async def silent() -> AsyncIterator[MediaReplyChunk]:
                for _ in ():
                    yield MediaReplyChunk(
                        pcm_s16le=b"",
                        source_start_sample=0,
                        text="",
                        first=True,
                        final=True,
                    )

            return silent()
        self.output_texts.append(text)

        async def chunks() -> AsyncIterator[MediaReplyChunk]:
            yield MediaReplyChunk(
                pcm_s16le=_REPLY_PCM,
                source_start_sample=source_start_sample,
                text=text,
                first=True,
                final=True,
            )

        return chunks()


async def _frames_to(harness: _StoryHarness, end_sample: int) -> None:
    await harness.audio_frames((end_sample - harness.sample) // 320)


@pytest.mark.asyncio
async def test_device_request_after_reconnect_survives_the_next_task_reusing_its_id() -> None:
    """Field 2026-09-29 session 9c8bee20: a recognized request retired as empty.

    After a spoken stop the device came back on stream epoch 2051.  The
    request's final (FunASR sentence 1, samples 80960-109760) arrived before
    the device VAD end (voiced end 108800).  That VAD end rotated FunASR, and
    the new task's first result, sentence 1 again, erased the pending final
    from the timeline; the endpoint commit found no text and the ASR tail
    timeout discarded the turn as empty.
    """

    request = "讲一个短一点的故事。"
    provider = _TaskScriptProvider(story_call=2)
    harness = _StoryHarness(_device_identity("next-task-sentence-id"), provider)
    await harness.start()
    try:
        await harness.utterance("你好", frames=25)
        await harness.wait_for(lambda: harness.count("audio") >= 1)
        await harness.playback_ended()
        await harness.utterance("给我讲个故事", frames=25)
        await harness.wait_for(lambda: harness.count("audio") >= 2)
        story = harness.runtime.fence
        await harness.audio_frames(15, final_text="停")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        assert story in harness.story.cancelled

        await harness.reconnect()
        await harness.screen_tap()
        epoch = harness.identity.stream_epoch
        # The production endpoint grace, so the next task can answer inside it.
        harness.registry.turn_endpoint_grace_s = 0.9
        await _frames_to(harness, 81_280)
        await harness.vad_start(81_280)
        provider.by_end[(epoch, 120_960)] = ASRResult(
            task_epoch=2,
            sentence_id="1",
            revision=2,
            capture_start_sample=80_960,
            capture_end_sample=109_760,
            text=request,
            is_final=True,
            confidence=0.9,
            stream_epoch=epoch,
        )
        await _frames_to(harness, 123_200)
        # The final is already in; the device VAD end comes after it.
        await harness.send(
            media_pb2.MediaToCore(
                vad=media_pb2.VadEvent(
                    identity=harness.wire_identity,
                    type=media_pb2.VAD_EVENT_SPEECH_END,
                    sample_position=123_200,
                    probability=0.99,
                    rms=0.05,
                    voiced_end_sample=108_800,
                )
            )
        )
        provider.by_end[(epoch, 126_400)] = ASRResult(
            task_epoch=3,
            sentence_id="1",
            revision=1,
            capture_start_sample=124_800,
            capture_end_sample=126_400,
            text="",
            is_final=False,
            stream_epoch=epoch,
        )
        await _frames_to(harness, 126_400)

        await harness.wait_for(lambda: len(_user_turn_texts(harness.context)) == 3, timeout=4.0)
        assert _user_turn_texts(harness.context)[2] == request
    finally:
        provider.release.set()
        await harness.close()


@pytest.mark.asyncio
async def test_device_stop_reusing_a_held_candidates_sentence_id_still_stops() -> None:
    """A stop from a later provider task may reuse a held candidate's id.

    The stop's own interval is committed by evicting the candidates before
    it; by id, that eviction would take the stop final with them.
    """

    provider = _TaskScriptProvider()
    harness = _StoryHarness(_device_identity("stop-reuses-sentence-id"), provider)
    await harness.start()
    try:
        story = await harness.start_story()
        epoch = harness.identity.stream_epoch
        candidate_start = harness.sample
        provider.by_end[(epoch, candidate_start + 20 * 320)] = ASRResult(
            task_epoch=2,
            sentence_id="1",
            revision=1,
            capture_start_sample=candidate_start,
            capture_end_sample=candidate_start + 20 * 320,
            text="嗯",
            is_final=True,
            confidence=0.9,
            stream_epoch=epoch,
        )
        await harness.audio_frames(20)
        stop_start = harness.sample
        provider.by_end[(epoch, stop_start + 15 * 320)] = ASRResult(
            task_epoch=3,
            sentence_id="1",
            revision=1,
            capture_start_sample=stop_start,
            capture_end_sample=stop_start + 15 * 320,
            text="停",
            is_final=True,
            confidence=0.9,
            stream_epoch=epoch,
        )
        await harness.audio_frames(15)
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
    finally:
        provider.release.set()
        await harness.close()


_NIGHT_GREETING = "这么晚还醒着，我在。"
# The four characters of the field result are not logged (privacy); any
# lexical farewell that is not the greeting's own text closes the same way.
_ECHO_READ_AS_FAREWELL = "就这样吧"


class _WakeGreetingProvider(_TaskScriptProvider):
    """Speaks the allowlisted device wake greeting at connect, as on the ESP32."""

    @staticmethod
    def accept_output_intent(intent: Any) -> Any:
        return intent

    def generate_output(
        self,
        _identity: SessionIdentity,
        intent: Any,
        _fence: GenerationFence,
        *,
        work_id: str,
        source_start_sample: int,
    ) -> AsyncIterator[MediaReplyChunk]:
        _ = work_id

        async def chunks() -> AsyncIterator[MediaReplyChunk]:
            yield MediaReplyChunk(
                pcm_s16le=_REPLY_PCM,
                source_start_sample=source_start_sample,
                text=str(intent.tts_source),
                first=True,
                final=True,
            )

        return chunks()


def _window_final(
    epoch: int,
    *,
    sentence_id: str,
    start_sample: int,
    end_sample: int,
    text: str,
    rescue: bool = False,
    task_epoch: int = 2,
) -> ASRResult:
    return ASRResult(
        task_epoch=task_epoch,
        sentence_id=sentence_id,
        revision=1,
        capture_start_sample=start_sample,
        capture_end_sample=end_sample,
        text=text,
        is_final=True,
        confidence=0.9,
        stream_epoch=epoch,
        rescue_synthesized=rescue,
        rescue_rms=4_122 if rescue else None,
        rescue_peak_abs=24_000 if rescue else None,
    )


async def _run_night_greeting(
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    script: Any,
) -> None:
    """The device wakes at night: the greeting plays while the uplink streams."""

    monkeypatch.setattr(
        media_session_projection,
        "device_wake_phrase",
        lambda *_args, **_kwargs: _NIGHT_GREETING,
    )
    provider = _WakeGreetingProvider()
    harness = _StoryHarness(_device_identity(session_id), provider)
    await harness.start()
    try:
        # The first uplink frame opens the media session, which greets.
        await harness.audio_frames(1)
        await harness.wait_for(lambda: harness.count("audio") >= 1)
        assert harness.runtime.assistant_speaking
        assert harness.context.output.assistant_text == _NIGHT_GREETING
        await script(harness, provider)
    finally:
        provider.release.set()
        await harness.close()


async def _end_greeting_playback(harness: _StoryHarness, *, uplink_end: int) -> int:
    """The uplink reaches ``uplink_end``, then the greeting's playback ack."""

    await _frames_to(harness, uplink_end)
    assert harness.runtime.assistant_speaking
    await harness.playback_ended()
    assert not harness.runtime.assistant_speaking
    boundary = harness.context.last_playback_end_sample
    assert boundary is not None
    return int(boundary)


def _assert_session_open(harness: _StoryHarness, context: Any) -> None:
    assert not harness.closed()
    assert not context.standby_requested and not context.closed
    assert context.pending.conversation_close_endpoint_pinned is None
    assert context.pending.turn_endpoint_sample is None


async def _owner_farewell_after(
    harness: _StoryHarness,
    provider: _TaskScriptProvider,
    boundary: int,
) -> None:
    """The owner says 「再见」 on uplink audio wholly past the playback boundary."""

    epoch = harness.identity.stream_epoch
    start = boundary + 3_200
    await _frames_to(harness, start)
    provider.by_end[(epoch, start + 9_600)] = _window_final(
        epoch, sentence_id="3", start_sample=start, end_sample=start + 9_600, text="再见"
    )
    audio_before = harness.count("audio")
    await _frames_to(harness, start + 9_600)
    # The farewell line plays before standby; the device acknowledges it.
    await harness.wait_for(lambda: harness.count("audio") > audio_before)
    await harness.playback_ended()
    await harness.wait_for(harness.closed)


@pytest.mark.asyncio
async def test_device_greeting_echo_rescued_as_farewell_does_not_end_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Field 2026-09-29 session addf5e00: the wake greeting ended its own session.

    With device VAD suppressed, FunASR re-transcribed the greeting's echo as
    「这么晚还。」 and SenseVoice rescued the whole provider task (samples
    17280-81280, wholly inside the playback window) as four characters.
    Overlapping that final, the rescue went to overlap recovery, whose
    lookups resolved just after the playback ack: the audible-playback hold
    no longer applied, the farewell pinned an endpoint, and the commit's
    close classifier read the window's text as a farewell 0.15 s after the
    greeting.  The owner's real farewell after the boundary still ends the
    session at once.
    """

    async def script(harness: _StoryHarness, provider: _WakeGreetingProvider) -> None:
        context = harness.context
        epoch = harness.identity.stream_epoch
        ack_heard = asyncio.Event()

        async def live_lookup_verdict(text: str) -> bool:
            if text == _ECHO_READ_AS_FAREWELL:
                await ack_heard.wait()  # the classifier answers after the ack
            return False

        async def close_verdict(text: str) -> bool:
            return _ECHO_READ_AS_FAREWELL in text

        harness.runtime.set_live_lookup_semantic_resolver(live_lookup_verdict)
        harness.runtime.set_conversation_close_semantic_resolver(close_verdict)
        provider.by_end[(epoch, 69_760)] = _window_final(
            epoch, sentence_id="2", start_sample=53_760, end_sample=69_760, text="这么晚还。"
        )
        provider.by_end[(epoch, 81_280)] = _window_final(
            epoch,
            sentence_id="0",
            start_sample=17_280,
            end_sample=81_280,
            text=_ECHO_READ_AS_FAREWELL,
            rescue=True,
        )
        boundary = await _end_greeting_playback(harness, uplink_end=90_880)
        assert 81_280 < boundary
        ack_heard.set()
        await asyncio.sleep(0.1)
        await harness.settle()
        _assert_session_open(harness, context)
        assert _user_turn_texts(context) == []
        assert provider.reply_calls == 0

        await _owner_farewell_after(harness, provider, boundary)
        assert context.standby_reason == "conversation_end_explicit"
        assert provider.reply_calls == 0

    await _run_night_greeting(monkeypatch, "greeting-echo-rescued-farewell", script)


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["lexical", "semantic"])
async def test_device_greeting_window_farewell_final_after_the_ack_is_held(
    monkeypatch: pytest.MonkeyPatch,
    verdict: str,
) -> None:
    """The same greeting-window interval offered as a final just after the ack.

    Its audio ends before the playback boundary: whatever its text reads, it
    is the greeting's time on the uplink and cannot close the session.
    """

    text = _ECHO_READ_AS_FAREWELL if verdict == "lexical" else "早点睡吧"

    async def script(harness: _StoryHarness, provider: _WakeGreetingProvider) -> None:
        context = harness.context
        epoch = harness.identity.stream_epoch

        async def close_verdict(candidate: str) -> bool:
            return "早点睡" in candidate

        harness.runtime.set_conversation_close_semantic_resolver(close_verdict)
        boundary = await _end_greeting_playback(harness, uplink_end=90_880)
        assert 81_280 < boundary
        provider.by_end[(epoch, 91_200)] = _window_final(
            epoch, sentence_id="2", start_sample=17_280, end_sample=81_280, text=text
        )
        await _frames_to(harness, 91_200)
        await asyncio.sleep(0.1)
        await harness.settle()
        _assert_session_open(harness, context)

    await _run_night_greeting(monkeypatch, f"greeting-window-farewell-{verdict}", script)


@pytest.mark.asyncio
async def test_device_farewell_after_the_greeting_boundary_still_ends_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Owner speech past the playback boundary is no echo: it closes at once."""

    async def script(harness: _StoryHarness, provider: _WakeGreetingProvider) -> None:
        context = harness.context
        boundary = await _end_greeting_playback(harness, uplink_end=90_880)
        await _owner_farewell_after(harness, provider, boundary)
        assert context.standby_reason == "conversation_end_explicit"

    await _run_night_greeting(monkeypatch, "greeting-then-farewell", script)


@pytest.mark.asyncio
async def test_device_rescue_farewell_during_story_is_held() -> None:
    """A rescue spans its whole provider task, the reply's echo included.

    Heard while the reply plays, its farewell text is no owner command; the
    owner's own 「再见」 still ends the session on its own interval.
    """

    provider = _FarewellStoryProvider()
    harness = _StoryHarness(_device_identity("rescue-farewell-during-story"), provider)
    await harness.start()
    try:
        story = await harness.start_story()
        context = harness.context
        epoch = harness.identity.stream_epoch
        rescue_start = harness.sample
        provider.by_end[(epoch, rescue_start + 20 * 320)] = _window_final(
            epoch,
            sentence_id="0",
            start_sample=rescue_start,
            end_sample=rescue_start + 20 * 320,
            text=_ECHO_READ_AS_FAREWELL,
            rescue=True,
            task_epoch=1,
        )
        await harness.audio_frames(20)
        await harness.assert_story_still_playing(story)
        _assert_session_open(harness, context)

        audio_before = harness.count("audio")
        await harness.audio_frames(15, final_text="再见")
        await harness.wait_for(
            lambda: context.output.output_owner is not None
            and str(
                getattr(context.output.output_owner.intent, "tts_source", "")
            )
            == FAREWELL_STANDBY_PHRASE
        )
        assert harness.cancel_effects()
        owner = context.output.output_owner
        assert owner is not None
        assert owner.fence.generation_id > story.generation_id
        assert harness.count("audio") > audio_before
        assert not context.standby_requested
        assert not harness.closed()
        await harness.playback_ended()
        await harness.wait_for(harness.closed)
        assert context.standby_reason == "conversation_end_explicit"
    finally:
        provider.release.set()
        await harness.close()


@pytest.mark.asyncio
async def test_question_content_barge_in_stops_reply_without_waiting_on_close_classifier() -> None:
    """R02 2026-11-21 suite c: clear question barge-in must not wait ~750 ms on close classifier."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        close_called: list[str] = []
        live_lookup_called: list[tuple[str, int]] = []
        plan_called: list[str] = []
        blocked = asyncio.Event()

        async def slow_close_verdict(text: str) -> bool:
            close_called.append(text)
            await blocked.wait()
            return False

        async def live_lookup_verdict(text: str) -> bool:
            live_lookup_called.append((text, harness.runtime.fence.generation_id))
            return False

        def spy_start_plan(_identity: Any, text: str) -> bool:
            plan_called.append(text)
            return True

        prepared_turns: list[str] = []

        async def prepare_like_production(_identity: Any, text: str) -> GenerationFence:
            # Mirrors ReplyPipeline.prepare_turn: both calls must hit the turn-scoped verdict.
            harness.runtime.start_conversation_close_verdict(text)
            assert await harness.runtime.resolve_conversation_close_needed(text) is False
            prepared_turns.append(text)
            return await harness.runtime.on_turn_committed(text, input_modality="audio")

        harness.runtime.set_conversation_close_semantic_resolver(slow_close_verdict)
        harness.runtime.set_live_lookup_semantic_resolver(live_lookup_verdict)
        harness.story.start_committed_turn_plan = spy_start_plan  # type: ignore[attr-defined]
        harness.story.prepare_committed_turn = prepare_like_production  # type: ignore[attr-defined]
        try:
            await harness.audio_frames(
                20,
                final_text="等一下，我想问另一个问题，云是怎么变出来的？",
            )
            await harness.wait_for(lambda: bool(harness.cancel_effects()))
            await harness.wait_for(lambda: harness.story.reply_calls >= 2)
            assert close_called == []
            assert prepared_turns == ["等一下，我想问另一个问题，云是怎么变出来的？"]
            assert all(gen > story.generation_id for _, gen in live_lookup_called)
            assert plan_called == []
            assert harness.runtime.fence.generation_id > story.generation_id
        finally:
            blocked.set()

    await _run_story(_device_identity("fast-question-barge-in"), script)


@pytest.mark.asyncio
async def test_content_barge_in_cancels_replacement_with_content_reason_and_replies() -> None:
    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(
            20, final_text="等一下，我想问另一个问题，云是怎么变出来的？"
        )
        await harness.wait_for(
            lambda: harness.count("audio", lambda frame: frame.turn_id > story.turn_id) > 0
        )
        assert harness.story.reply_calls == 2
        [terminal] = [
            message.generation
            for message in harness.outputs
            if message.WhichOneof("event") == "generation"
            and message.generation.generation_id == story.generation_id + 1
            and message.generation.action == media_pb2.GENERATION_ACTION_CANCEL
        ]
        assert terminal.turn_id == story.turn_id
        assert terminal.reason == CONTENT_BARGE_IN_CAUSE

    await _run_story(_device_identity("content-barge-in-replacement-reason"), script)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("utterance", "cue"),
    [
        ("我们今天聊到这里好吗？", "聊到这里"),
        ("我没什么要问的了，今天就聊到这儿吧。", "聊到这儿"),
        ("不用陪我了，你怎么还在说话？", "不用陪"),
    ],
)
async def test_polite_closing_question_during_story_still_checks_close_classifier(
    utterance: str,
    cue: str,
) -> None:
    """Polite or negated closing utterances over playback must still consult semantic close."""

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        context = harness.context
        close_called: list[str] = []

        async def close_verdict(text: str) -> bool:
            close_called.append(text)
            return cue in text

        harness.runtime.set_conversation_close_semantic_resolver(close_verdict)
        await harness.audio_frames(20, final_text=utterance)
        await harness.wait_for(
            lambda: bool(close_called)
            and (
                harness.closed()
                or context.standby_requested
                or (
                    context.output.output_owner is not None
                    and str(getattr(context.output.output_owner.intent, "tts_source", ""))
                    == FAREWELL_STANDBY_PHRASE
                )
            )
        )
        assert close_called == [utterance]
        assert harness.story.reply_calls == 1

    await _run_story(_device_identity(f"polite-close-{cue}"), script)


@pytest.mark.parametrize(
    ("heard", "spoken", "expected"),
    [
        (
            "霸王龙大概有十二米长。停一下。",
            "霸王龙大概有十二米长，是白垩纪最厉害的肉食恐龙。",
            "停一下。",
        ),
        (
            "霸王龙大概12米长。停一下。",
            "霸王龙大概有十二米长，是白垩纪最厉害的肉食恐龙。",
            "停一下。",
        ),
        (
            "大气层中的气体分子对蓝光散射。安静。",
            "天空呈现蓝色是因为大气层中的气体分子对短波长的蓝光散射作用更强。",
            "安静。",
        ),
        (
            "大熊猫每天都在吃竹子，不要说了。",
            "大熊猫每天大部分时间都在吃竹子，它们圆滚滚的非常可爱。",
            "不要说了。",
        ),
        (
            "长颈鹿的脖子很长。停。",
            "长颈鹿的脖子很长，用来吃高处的树叶。",
            "停。",
        ),
        (
            "大气层中的气体分子对蓝光散射。停。",
            "大气层中的气体分子对蓝光散射，所以天空是蓝色的。",
            "停。",
        ),
        (
            "小土子轻轻地说，安静。",
            "小兔子轻轻地说，咱们去看星星吧。",
            "安静。",
        ),
        # Negative: pure echo (including stop words inside the assistant reply)
        (
            "如果觉得吵可以说安静或者停一下。",
            "如果觉得吵可以说安静或者停一下。",
            None,
        ),
        (
            "小土子轻轻地说，安静。",
            "小兔子轻轻地说，安静地听一会儿。",
            None,
        ),
        (
            "小兔子说太好了",
            "小兔子说，太好了，终于找到萝卜了。",
            None,
        ),
        (
            "森林里非常安静",
            "森林里非常安静，小兔子睡着了。",
            None,
        ),
        # Negative: unaligned user phrase before stop word must not be swallowed
        (
            "森林里的小动物该不该暂停",
            "森林里的小动物藏在草里。",
            None,
        ),
        # Negative: negated long stop must never be chopped into a shorter suffix
        (
            "森林里的小动物不想暂停",
            "森林里的小动物藏在草里。",
            None,
        ),
        (
            "森林里的小动物不能先安静",
            "森林里的小动物藏在草里。",
            None,
        ),
        # Negative: garbled echo + unpunctuated soft stop or degree adverb
        (
            "小土子说太好了",
            "小兔子说，太好了，终于找到萝卜了。",
            None,
        ),
        (
            "生林里非常安静",
            "森林里非常安静，小兔子睡着了。",
            None,
        ),
        # Negative: negated stop or keep-playing request
        (
            "霸王龙大概十二米长不要停",
            "霸王龙大概有十二米长，是白垩纪最厉害的肉食恐龙。",
            None,
        ),
        (
            "大熊猫每天吃竹子不想安静",
            "大熊猫每天大部分时间都在吃竹子，它们圆滚滚的非常可爱。",
            None,
        ),
        # Positive: echoed assistant prefix containing 「继续」 or 「？」 still strips real stop
        (
            "往前继续走。停一下。",
            "往前继续走，直到看见大海。",
            "停一下。",
        ),
        (
            "你看见小兔子了吗？停一下。",
            "你看见小兔子了吗？它躲进森林了。",
            "停一下。",
        ),
        # Positive: complete echo clause followed by appended 「停。」
        (
            "小兔子走进了凉亭。停。",
            "小兔子走进了凉亭。",
            "停。",
        ),
        # Negative: single-char homophone replacement of spoken clause ending (凉亭 -> 凉停)
        (
            "小兔子走进了凉停。",
            "小兔子走进了凉亭。",
            None,
        ),
        # Negative: unpunctuated modal char before stop word must not be absorbed into echo
        (
            "森林里的小动物要安静",
            "森林里的小动物藏在草里。",
            None,
        ),
        # Negative: novel 「？」 or 「继续」 not in assistant speech must never be stripped
        (
            "你看见小兔子了吗？停一下。",
            "你看见小兔子了。它躲进森林了。",
            None,
        ),
        (
            "森林里的小动物，继续暂停",
            "森林里的小动物藏在草里。",
            None,
        ),
        # Positive: echoed sentence ending in negator followed by sentence-delimited stop
        (
            "小兔子摇摇头说不用。停一下。",
            "小兔子摇摇头说不用。它接着往前走。",
            "停一下。",
        ),
        # Negative: unpunctuated same-clause inquiry marker before stop suffix
        (
            "这个故事怎么暂停",
            "这个故事怎么开始呢？",
            None,
        ),
        # Negative: multi-char homophone misrecognition of spoken continuation (听一下 -> 停一下)
        (
            "小兔子竖起耳朵停一下。",
            "小兔子竖起耳朵听一下。",
            None,
        ),
        # Positive: complete echo clause 「听一下。」 followed by appended 「停一下。」
        (
            "小兔子竖起耳朵听一下。停一下。",
            "小兔子竖起耳朵听一下。",
            "停一下。",
        ),
        # Negative: echoed 「不用停」 split artificially across a period
        (
            "小兔子摇摇头说不用。停。",
            "小兔子摇摇头说不用停。",
            None,
        ),
        # Negative: spoken comma after 「不用」 promoted to period by ASR before misheard 「听」->「停」
        (
            "小兔子摆摆手说不用。停！",
            "小兔子摆摆手说不用，听！那是什么声音？",
            None,
        ),
        # Negative: genuine user question or novel inquiry ending with stop word
        (
            "霸王龙大概十二米长为什么这么安静？",
            "霸王龙大概有十二米长，是白垩纪最厉害的肉食恐龙。",
            None,
        ),
        (
            "我想知道大熊猫为什么这么安静",
            "大熊猫每天大部分时间都在吃竹子，它们圆滚滚的非常可爱。",
            None,
        ),
        (
            "等一下，怎么暂停？",
            "你可以让我暂停，也可以继续听故事。",
            None,
        ),
        (
            "怎么暂停",
            "你知道怎么暂停吗？",
            None,
        ),
    ],
)
def test_extract_playback_stop_after_echo_separates_leaked_echo_from_real_questions(
    heard: str,
    spoken: str,
    expected: str | None,
) -> None:
    from services.agent.src.voice_core.playback_text import extract_playback_stop_after_echo

    assert extract_playback_stop_after_echo(heard, spoken) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "heard",
    [
        "霸王龙大概12米长。停一下。",
        "霸王龙大概有十二米长。安静。",
        "霸王龙大概有十二米长，不要说了。",
    ],
)
async def test_echo_prefixed_stop_during_story_stops_silently_without_resuming_reply(
    heard: str,
) -> None:
    """Build 39 FD_HIGH_PERF: echo ahead of a stop word must silence playback, never chat."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text=heard)
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        assert harness.story.reply_calls == 1
        assert _user_turn_texts(harness.context) == ["给我讲个故事"]

    await _run_story(
        _device_identity(f"echo-prefixed-stop-{len(heard)}"),
        script,
        opening="霸王龙大概有十二米长，是白垩纪最厉害的肉食恐龙。",
    )


@pytest.mark.asyncio
async def test_echo_prefixed_stop_still_blocks_echo_of_story_containing_ting() -> None:
    """When the current line itself contains 「停」, echoed 「……停」 must not stop it."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text="小兔子大喊。停。")
        await harness.assert_story_still_playing(story)
        assert harness.story.reply_calls == 1

    await _run_story(
        _device_identity("echo-prefixed-stop-story-ting"),
        script,
        opening="小兔子大喊：停！然后继续往前跑。",
    )


@pytest.mark.asyncio
async def test_novel_inquiry_ending_in_stop_word_still_barges_in_and_answers() -> None:
    """A genuine question ending in 「安静」 must never be stripped into a silent stop."""

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        await harness.audio_frames(20, final_text="我想知道大熊猫为什么这么安静")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context)[-1] == "我想知道大熊猫为什么这么安静"

    await _run_story(
        _device_identity("inquiry-ending-anjing"),
        script,
        opening="大熊猫每天大部分时间都在吃竹子，它们圆滚滚的非常可爱。",
    )


@pytest.mark.asyncio
async def test_long_verbatim_echo_followed_by_short_ting_still_stops_silently() -> None:
    """Long exact echo + short 「停。」 must not be dropped by whole-text fuzzy echo."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text="大气层中的气体分子对蓝光散射。停。")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        assert harness.story.reply_calls == 1

    await _run_story(
        _device_identity("long-echo-short-ting"),
        script,
        opening="大气层中的气体分子对蓝光散射，所以天空是蓝色的。",
    )


@pytest.mark.asyncio
async def test_typo_echo_of_story_continuing_with_anjing_does_not_stop_story() -> None:
    """「小土子轻轻地说，安静。」 echoing 「小兔子轻轻地说，安静地听一会儿」 stays echo."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text="小土子轻轻地说，安静。")
        await harness.assert_story_still_playing(story)
        assert harness.story.reply_calls == 1

    await _run_story(
        _device_identity("typo-echo-anjing-continuation"),
        script,
        opening="小兔子轻轻地说，安静地听一会儿。",
    )


@pytest.mark.asyncio
async def test_unaligned_user_question_or_negated_stop_over_story_is_not_swallowed() -> None:
    """「森林里的小动物该不该暂停」 must answer as chat, never silence as a stop."""

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        await harness.audio_frames(20, final_text="森林里的小动物该不该暂停")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context)[-1] == "森林里的小动物该不该暂停"

    await _run_story(
        _device_identity("unaligned-user-question-zanting"),
        script,
        opening="森林里的小动物藏在草里。",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("revised_text", "expect_story_reply"),
    [
        ("停一下我想问云是怎么变出来的", True),
        ("停一下我想问明天的天气", False),
    ],
)
async def test_later_asr_revision_replacing_stop_word_answers_the_full_question(
    revised_text: str,
    expect_story_reply: bool,
) -> None:
    """Revision 2 extending 「停一下」 into a question must not be overridden."""

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        start = harness.sample
        await harness.audio_frames(15)
        end = harness.sample
        context = harness.context
        rev1 = ASRResult(
            stream_epoch=context.stream_epoch,
            task_epoch=1,
            sentence_id="77",
            revision=1,
            text="停一下",
            is_final=True,
            capture_start_sample=start,
            capture_end_sample=end,
            confidence=0.95,
        )
        rev2 = ASRResult(
            stream_epoch=context.stream_epoch,
            task_epoch=1,
            sentence_id="77",
            revision=2,
            text=revised_text,
            is_final=True,
            capture_start_sample=start,
            capture_end_sample=end,
            confidence=0.95,
        )
        await harness.registry.accept_asr_result(context.identity.session_id, rev1)
        await harness.registry.accept_asr_result(context.identity.session_id, rev2)
        await harness.wait_for(lambda: _user_turn_texts(context)[-1] == revised_text)
        if expect_story_reply:
            await harness.wait_for(lambda: harness.story.reply_calls == 2)
        else:
            await harness.wait_for(
                lambda: (
                    context.output.reply_task is None or context.output.reply_task.done()
                )
            )

    await _run_story(_device_identity(f"stop-revision-{len(revised_text)}"), script)


@pytest.mark.asyncio
async def test_punctuation_only_revision_on_pinned_echo_stop_still_stops_silently() -> None:
    """Revision 2 adding only 「。」 to 「……安静」 must still execute a silent stop."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        start = harness.sample
        await harness.audio_frames(15)
        end = harness.sample
        context = harness.context
        rev1 = ASRResult(
            stream_epoch=context.stream_epoch,
            task_epoch=1,
            sentence_id="78",
            revision=1,
            text="霸王龙大概有十二米长。安静",
            is_final=True,
            capture_start_sample=start,
            capture_end_sample=end,
            confidence=0.95,
        )
        rev2 = ASRResult(
            stream_epoch=context.stream_epoch,
            task_epoch=1,
            sentence_id="78",
            revision=2,
            text="霸王龙大概有十二米长。安静。",
            is_final=True,
            capture_start_sample=start,
            capture_end_sample=end,
            confidence=0.95,
        )
        await harness.registry.accept_asr_result(context.identity.session_id, rev1)
        await harness.registry.accept_asr_result(context.identity.session_id, rev2)
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        assert harness.story.reply_calls == 1
        assert _user_turn_texts(context) == ["给我讲个故事"]

    await _run_story(
        _device_identity("stop-revision-punct"),
        script,
        opening="霸王龙大概有十二米长，是白垩纪最厉害的肉食恐龙。",
    )


@pytest.mark.asyncio
async def test_user_negation_correction_over_similar_story_line_is_not_dropped_as_echo() -> None:
    """Inserting 「不」 into the played sentence is a real correction, never fuzzy echo."""

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        await harness.audio_frames(20, final_text="这只小熊不喜欢吃蜂蜜。")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context)[-1] == "这只小熊不喜欢吃蜂蜜。"

    await _run_story(
        _device_identity("negation-correction-not-echo"),
        script,
        opening="这只小熊喜欢吃蜂蜜。",
    )


@pytest.mark.asyncio
async def test_unpunctuated_modal_before_stop_word_enters_chat_instead_of_stopping() -> None:
    """「森林里的小动物要安静」 must not swallow 「要」 into echo and emit voice_stop_command."""

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        await harness.audio_frames(20, final_text="森林里的小动物要安静")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context)[-1] == "森林里的小动物要安静"

    await _run_story(
        _device_identity("modal-before-stop-chat"),
        script,
        opening="森林里的小动物藏在草里。",
    )


@pytest.mark.asyncio
async def test_homophone_stop_replacing_spoken_char_stays_echo_while_appended_stop_silences() -> None:
    """「凉亭」 misheard as 「凉停」 keeps playing; 「凉亭。停。」 silences playback."""

    async def echo_script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text="小兔子走进了凉停。")
        await harness.assert_story_still_playing(story)
        assert harness.story.reply_calls == 1

    await _run_story(
        _device_identity("homophone-ting-echo"),
        echo_script,
        opening="小兔子走进了凉亭。",
    )

    async def stop_script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text="小兔子走进了凉亭。停。")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        assert harness.story.reply_calls == 1

    await _run_story(
        _device_identity("homophone-ting-appended-stop"),
        stop_script,
        opening="小兔子走进了凉亭。",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("opening", "heard"),
    [
        ("往前继续走，直到看见大海。", "往前继续走。停一下。"),
        ("你看见小兔子了吗？它躲进森林了。", "你看见小兔子了吗？停一下。"),
    ],
)
async def test_echoed_keep_playing_or_question_prefix_does_not_veto_trailing_stop(
    opening: str,
    heard: str,
) -> None:
    """「继续」 or 「？」 inside the aligned echo prefix must not block the user's 「停一下。」."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text=heard)
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        assert harness.story.reply_calls == 1
        assert _user_turn_texts(harness.context) == ["给我讲个故事"]

    await _run_story(
        _device_identity(f"echo-prefix-signal-{len(opening)}"),
        script,
        opening=opening,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("opening", "heard"),
    [
        ("小兔子说完以后，停下来休息。", "小兔子说完以后。安静。"),
        ("小兔子停下来看了看，然后继续往前走。", "然后继续往前走。停。"),
    ],
)
async def test_stripped_stop_is_not_blocked_by_unrelated_ting_in_current_line(
    opening: str,
    heard: str,
) -> None:
    """An echo-stripped stop whose own position is not a continuation must stop playback."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text=heard)
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        assert harness.story.reply_calls == 1
        assert _user_turn_texts(harness.context) == ["给我讲个故事"]

    await _run_story(
        _device_identity(f"stripped-stop-line-ting-{len(opening)}"),
        script,
        opening=opening,
    )


@pytest.mark.asyncio
async def test_unpunctuated_same_clause_inquiry_sharing_reply_wording_answers_instead_of_stopping() -> None:
    """「这个故事怎么暂停」 over 「这个故事怎么开始呢？」 is a question, never a silent stop."""

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        await harness.audio_frames(20, final_text="这个故事怎么暂停")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context)[-1] == "这个故事怎么暂停"

    await _run_story(
        _device_identity("unpunctuated-inquiry-zanting"),
        script,
        opening="这个故事怎么开始呢？",
    )


@pytest.mark.asyncio
async def test_misheard_multichar_continuation_tingyixia_stays_echo_while_appended_stop_silences() -> None:
    """「听一下」 misheard as 「停一下」 keeps playing; 「听一下。停一下。」 silences playback."""

    async def echo_script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text="小兔子竖起耳朵停一下。")
        await harness.assert_story_still_playing(story)
        assert harness.story.reply_calls == 1

    await _run_story(
        _device_identity("homophone-tingyixia-echo"),
        echo_script,
        opening="小兔子竖起耳朵听一下。",
    )

    async def stop_script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text="小兔子竖起耳朵听一下。停一下。")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        assert harness.story.reply_calls == 1

    await _run_story(
        _device_identity("homophone-tingyixia-stop"),
        stop_script,
        opening="小兔子竖起耳朵听一下。",
    )


@pytest.mark.asyncio
async def test_validated_stripped_stop_is_not_vetoed_by_earlier_identical_phrase_in_reply() -> None:
    """An echo-stripped 「不要说了。」 must stop playback even when an earlier sentence said it."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text="小熊听见了声音。不要说了。")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        assert harness.story.reply_calls == 1
        assert _user_turn_texts(harness.context) == ["给我讲个故事"]

    await _run_story(
        _device_identity("stripped-stop-earlier-buyaoshuole"),
        script,
        opening="小兔子大喊不要说了。小熊听见了声音。接着他们一起走回家。",
    )


@pytest.mark.asyncio
async def test_echoed_sentence_ending_in_buyong_does_not_block_separate_stop_sentence() -> None:
    """A sentence boundary after echoed 「不用。」 allows the listener's separate 「停一下。」."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text="小兔子摇摇头说不用。停一下。")
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        assert harness.story.reply_calls == 1
        assert _user_turn_texts(harness.context) == ["给我讲个故事"]

    await _run_story(
        _device_identity("echoed-buyong-separate-stop"),
        script,
        opening="小兔子摇摇头说不用。它接着往前走。",
    )


@pytest.mark.asyncio
async def test_spoken_comma_after_buyong_promoted_to_period_does_not_stop_on_misheard_ting() -> None:
    """ASR promoting 「不用，听！」 into 「不用。停！」 must remain echo, never stop playback."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text="小兔子摆摆手说不用。停！")
        await harness.assert_story_still_playing(story)
        assert harness.story.reply_calls == 1

    await _run_story(
        _device_identity("comma-promoted-buyong-misheard-ting"),
        script,
        opening="小兔子摆摆手说不用，听！那是什么声音？",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("opening", "heard"),
    [
        ("大熊猫是咱们中国的国宝，黑白配特别可爱。", "大熊猫是咱们中国的国宝。黑白配 然后呢？"),
        ("阳光里有各种颜色，蓝光散射最明显。", "阳光。哈哈。"),
        ("长颈鹿的脖子特别长，能吃到树顶的叶子。", "长颈鹿。是吗？"),
        ("霸王龙大概有十二米长，是白垩纪最厉害的肉食恐龙。", "霸王龙大概12米长。然后呢？"),
        ("大熊猫是咱们中国的国宝，黑白配特别可爱。", "哈哈。大熊猫是咱们中国的国宝。"),
    ],
)
async def test_leaked_echo_combined_with_backchannel_keeps_story_playing(
    opening: str,
    heard: str,
) -> None:
    """Build 39 Suite B: <echo> + backchannel (哈哈/是吗？/然后呢？) must never false-stop."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text=heard)
        await harness.assert_story_still_playing(story)
        assert harness.story.reply_calls == 1

    await _run_story(
        _device_identity(f"echo-backchannel-{len(heard)}"),
        script,
        opening=opening,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("heard", ["不要说。", "不要说啦。", "不用说了。", "别说啦。"])
async def test_colloquial_buyao_shuo_stop_variants_silence_without_resuming_reply(
    heard: str,
) -> None:
    """Short ASR variants of 「不要说了。」 must silence playback instead of starting a reply."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text=heard)
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        assert harness.story.reply_calls == 1
        assert _user_turn_texts(harness.context) == ["给我讲个故事"]

    await _run_story(
        _device_identity(f"colloquial-stop-{len(heard)}"),
        script,
        opening="大熊猫是咱们中国的国宝，黑白配特别可爱。",
    )


@pytest.mark.asyncio
async def test_negation_correction_ending_with_shima_still_barges_in_and_answers() -> None:
    """「这只小熊不喜欢吃蜂蜜，是吗？」 must barge in and answer, never be dropped as echo."""

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        await harness.audio_frames(20, final_text="这只小熊不喜欢吃蜂蜜，是吗？")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context)[-1] == "这只小熊不喜欢吃蜂蜜，是吗？"

    await _run_story(
        _device_identity("negation-shima-barge-in"),
        script,
        opening="这只小熊喜欢吃蜂蜜，它每天早上都会跑到树林里找甜甜的蜂窝。",
    )


@pytest.mark.asyncio
async def test_antonym_confirmation_question_is_not_dropped_as_fuzzy_echo() -> None:
    """「小鹿的脖子很短，是吗？」 over 「小鹿的脖子很长。」 must answer, never drop as echo."""

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        await harness.audio_frames(20, final_text="小鹿的脖子很短，是吗？")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context)[-1] == "小鹿的脖子很短，是吗？"

    await _run_story(
        _device_identity("antonym-shima-barge-in"),
        script,
        opening="小鹿的脖子很长，能轻松够到高处的嫩叶。",
    )


@pytest.mark.asyncio
async def test_reasking_earlier_question_in_long_story_is_not_swallowed_by_echo_window() -> None:
    """Re-asking a question spoken 200+ chars earlier in a long story must barge in and answer."""

    earlier = "小兔子为什么住在山上？"
    filler = "后来小兔子穿过松树林，跨过小溪流，遇见了采蘑菇的小松鼠和唱歌的百灵鸟，大家一起分享了甜滋滋的浆果和松子。" * 4
    current = "他们终于走到了森林的尽头。"

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        harness.context.output.assistant_text = earlier + filler + current
        await harness.audio_frames(20, final_text=earlier)
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context)[-1] == earlier

    await _run_story(
        _device_identity("reask-earlier-long-story"),
        script,
        opening=current,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("opening", "heard"),
    [
        ("长颈鹿的脖子特别长，能吃到树顶的叶子。", "哈哈镜呢"),
        ("大熊猫是咱们中国的国宝，黑白配特别可爱。", "你不要说吗？"),
        ("大熊猫是咱们中国的国宝，黑白配特别可爱。", "你不用说了吗？"),
        ("大熊猫是咱们中国的国宝，黑白配特别可爱。", "你不用说了吗"),
        ("大熊猫是咱们中国的国宝，黑白配特别可爱。", "你不用说了？"),
        ("小兔子住在山上。", "小兔子住在山上？哈哈。"),
        ("小兔子住在山上。你知道吗？", "小兔子住在山上？哈哈。"),
        ("白雪公主走进了森林。", "白雪公主后来呢？"),
        ("小兔子差点回到家了。", "小兔子回到家了，是吗？"),
    ],
)
async def test_hahajing_and_buyao_shuo_question_barge_in_and_answer(
    opening: str,
    heard: str,
) -> None:
    """「哈哈镜呢」「你不要说吗？」「你不用说了吗？」「小兔子住在山上？哈哈。」 must answer."""

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        await harness.audio_frames(20, final_text=heard)
        await harness.wait_for(lambda: _user_turn_texts(harness.context)[-1] == heard)
        await harness.wait_for(
            lambda: (
                harness.story.reply_calls == 2
                or harness.context.output.reply_task is None
                or harness.context.output.reply_task.done()
            )
        )
        assert _user_turn_texts(harness.context)[-1] == heard

    await _run_story(
        _device_identity(f"barge-protect-{len(heard)}-{abs(hash(heard)) % 1000}"),
        script,
        opening=opening,
    )


@pytest.mark.asyncio
async def test_repeated_current_line_does_not_anchor_echo_window_to_future_question() -> None:
    """Ambiguous repeated line must fall back to current_line instead of pulling future lines."""

    repeated = "他们继续往前走。"
    future_q = "小兔子为什么住在山上？"

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        harness.context.output.assistant_text = repeated + future_q + repeated
        await harness.audio_frames(20, final_text="小兔子为什么住在山上，是吗？")
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context)[-1] == "小兔子为什么住在山上，是吗？"

    await _run_story(
        _device_identity("repeated-line-no-future-anchor"),
        script,
        opening=repeated,
    )


@pytest.mark.asyncio
async def test_statement_echo_with_haha_keeps_playing_unlike_question_with_haha() -> None:
    """Paired control: 「小兔子住在山上。哈哈。」 stays echo while 「小兔子住在山上？哈哈。」 answers."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text="小兔子住在山上。哈哈。")
        await harness.assert_story_still_playing(story)
        assert harness.story.reply_calls == 1

    await _run_story(
        _device_identity("statement-echo-haha-pair"),
        script,
        opening="小兔子住在山上。",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "heard",
    [
        "不要再说了。",
        "不用再讲啦。",
        "别再说了。",
        "先停一下。",
        "停一下",
        "你先停一下！",
        "你先停下来。",
        "暂停一下。",
        "停一停，停一停！",
        "停一停，停下来！",
        "停下来，停一停！",
        "你先，嗯？停一下！",
        "不用讲了，嗯？停一停！",
        "不用再讲了！嗯？",
        "不要说啦，好 吗？",
        "不要说啦，好吗……",
        "啊？别说啦！",
        "啊？别再 说啦！",
        "嗯？不要再说了！",
    ],
)
async def test_symmetric_colloquial_stops_and_filler_qmark_stop_without_resuming(
    heard: str,
) -> None:
    """Symmetric colloquial stops and filler-only question marks must cancel without replying."""

    async def script(harness: _StoryHarness) -> None:
        story = await harness.start_story()
        await harness.audio_frames(20, final_text=heard)
        await harness.wait_for(lambda: bool(harness.cancel_effects()))
        harness.assert_story_stopped_session_open(story)
        await asyncio.sleep(0.15)
        assert harness.story.reply_calls == 1

    await _run_story(
        _device_identity(f"colloquial-stop-sym-{len(heard)}-{abs(hash(heard)) % 1000}"),
        script,
        opening="大熊猫是咱们中国的国宝，黑白配特别可爱。",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "heard",
    [
        "你先停一下",
        "你先停一下？",
        "你不要再说了？",
        "你不要再说了吗？",
        "不用讲了吗，好吧",
        "不用讲了吗？可以吗？",
        "暂停一下？",
        "暂停一下啊？",
        "谁不用讲了？",
        "“不用讲了”是什么意思？",
    ],
)
async def test_question_colloquial_stops_barge_in_and_produce_second_reply(
    heard: str,
) -> None:
    """Question-phrased colloquial stops must actually answer (reply_calls == 2)."""

    async def script(harness: _StoryHarness) -> None:
        await harness.start_story()
        await harness.audio_frames(20, final_text=heard)
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        assert _user_turn_texts(harness.context)[-1] == heard

    await _run_story(
        _device_identity(f"colloquial-q-reply-{len(heard)}-{abs(hash(heard)) % 1000}"),
        script,
        opening="大熊猫是咱们中国的国宝，黑白配特别可爱。",
    )


def test_topic_switch_inquiry_keeps_semantic_close_fast_path() -> None:
    from services.agent.src.voice_core.playback_text import (
        content_barge_in_skips_semantic_close,
    )

    assert content_barge_in_skips_semantic_close("别再说大熊猫了，告诉我恐龙吃什么？") is True
