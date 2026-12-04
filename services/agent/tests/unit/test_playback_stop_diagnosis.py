"""Every final heard during device playback says why it did or did not stop the reply.

2026-10-01 voice soak on DeepSeek: the owner's 「别说了」 reached the ASR clearly and a final
followed, yet no stop ran and nothing was logged, because each guard of
``_maybe_pin_playback_stop`` returned silently. These pin the diagnostics, and the
redacted final on the ``not_stop_word`` line, and that the guards decide as before,
except that a stop word takes the endpoint of an earlier turn that holds no words
(soak10: a text-less VAD edge held the stop out for 3-6 s).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from devicetest.build_r02_scenarios import BACKCHANNEL_WORDS, STOP_WORDS
from services.agent.src.contracts.ids import GenerationFence
from services.agent.src.providers.volc_asr import VolcASRConfig, VolcASRSession
from services.agent.src.providers.volc_protocol import VolcTranscript
from services.agent.src.voice_core.asr_stream_supervisor import ASRDecisionReason
from services.agent.src.voice_core.media_session_commit import MediaSessionCommitMixin
from services.agent.src.voice_core.media_session_pending_turn import PendingTurn
from services.agent.src.voice_core.media_session_playback_stop import MediaPlaybackStopMixin
from services.agent.src.voice_core.provider_adapter import ExistingVoiceProviderAdapter
from services.agent.src.voice_core.speech_timeline import ASRResult
from services.agent.tests.unit.test_media_session_playback_stop import _device_identity, _run_story

LOGGER = "services.agent.src.voice_core.media_session_playback_stop"
COMMIT_LOGGER = "services.agent.src.voice_core.media_session_commit"
STORY = "小刺猬回到家，把最后一点果子递给妈妈。妈妈咬了一小口，笑着说，真甜。"


class _Session(MediaPlaybackStopMixin):
    def __init__(self, *, in_flight: bool = True) -> None:
        self.in_flight = in_flight
        self.scoped: list[ASRResult] = []
        self.commits = 0

    def _reply_in_flight(self, context: Any) -> bool:
        return self.in_flight

    def _scope_pending_turn_to(self, context: Any, result: ASRResult) -> None:  # type: ignore[override]
        self.scoped.append(result)

    def _schedule_turn_commit(self, context: Any) -> None:
        self.commits += 1

    def _mark_empty_turn_endpoint_pin(self, context: Any, *, source: str) -> None:
        MediaSessionCommitMixin._mark_empty_turn_endpoint_pin(context, source=source)

    def _pending_turn_holds_no_words(self, context: Any) -> bool:
        return MediaSessionCommitMixin._pending_turn_holds_no_words(context)


class _CommitSession(MediaSessionCommitMixin, _Session):
    def __init__(self, context: Any) -> None:
        _Session.__init__(self)
        self._sessions = {"s1": context}


def _context(
    *,
    endpoint: int | None = None,
    start: int | None = None,
    words: str = "",
    spoken: str = STORY,
    playing: str | None = None,
    **pending: Any,
) -> Any:
    """A device session mid-story; ``words`` is the text the timeline holds in the pinned range."""

    fence = GenerationFence("s1", 1, 1, 0)
    playback = SimpleNamespace(playing_text=lambda _fence: playing) if playing is not None else None
    return SimpleNamespace(
        identity=SimpleNamespace(client_type="device", session_id="s1", stream_epoch=1),
        stream_epoch=1,
        closed=False,
        standby_requested=False,
        pending=PendingTurn(turn_endpoint_sample=endpoint, turn_start_sample=start, **pending),
        output=SimpleNamespace(
            assistant_text=spoken,
            output_owner=GenerationFence("s1", 1, 4, 0),
            playback=playback,
            playback_started=None,
        ),
        runtime=SimpleNamespace(
            assistant_speaking=True,
            fence=fence,
            speech_timeline=SimpleNamespace(projected_text=lambda **_: words),
            playback_guarded_reason=lambda _text, *, duration_ms: None,
        ),
    )


def _final(
    text: str, *, start: int = 160_000, end: int = 176_000, is_final: bool = True
) -> ASRResult:
    return ASRResult(
        task_epoch=1,
        sentence_id="sentence-1",
        revision=1,
        capture_start_sample=start,
        capture_end_sample=end,
        text=text,
        is_final=is_final,
    )


def _lines(caplog: pytest.LogCaptureFixture, prefix: str) -> list[str]:
    return [
        record.getMessage() for record in caplog.records if record.getMessage().startswith(prefix)
    ]


def test_continuing_question_revision_replaces_its_own_stop_endpoint() -> None:
    session, context = _Session(), _context(start=160_000, words="等一下")
    stop = _final("等一下")
    session._maybe_pin_playback_stop(context, stop, source="final")
    question = replace(stop, text="等一下，我想问另一个问题，云是怎么变出来的？",
                       revision=2, capture_end_sample=188_000)
    session._maybe_pin_playback_stop(context, question, source="final",
                                     handled_range=(160_000, 176_000))
    assert context.pending.content_barge_in
    assert context.pending.playback_stop_text is None
    assert context.pending.turn_endpoint_sample == 188_000


@pytest.mark.parametrize(("slug", "text"), STOP_WORDS)
def test_standalone_final_keeps_immediate_endpoint(slug: str, text: str) -> None:
    session, context = _Session(), _context(start=160_000)
    session._maybe_pin_playback_stop(context, _final(text, is_final=False), source="partial")
    assert session.commits == 0
    session._maybe_pin_playback_stop(context, _final(text), source="final")
    assert session.commits == 1 and context.pending.playback_stop_text
    assert context.pending.turn_endpoint_sample == 176_000


@pytest.mark.parametrize(("slug", "text"), (*BACKCHANNEL_WORDS, ("silence", ""), ("old-answer", STORY)))
def test_backchannel_silence_and_old_answer_never_pin_stop(slug: str, text: str) -> None:
    session, context = _Session(), _context(start=160_000)
    session._maybe_pin_playback_stop(context, _final(text), source="final")
    assert session.commits == 0


def test_completed_input_callback_cannot_interrupt_first_replacement() -> None:
    session, context = _Session(), _context(start=160_000)
    context.runtime.speech_timeline.committed_sample = 176_000
    session._maybe_pin_playback_stop(context, _final("云是怎么变出来的？"), source="final")
    assert session.commits == 0
    session._maybe_pin_playback_stop(context, _final("云是怎么变出来的？", start=180_000,
                                                     end=196_000), source="final")
    assert session.commits == 1


def test_longer_live_partial_bounds_the_shorter_stop_final_until_a_revision() -> None:
    session, context = _Session(), _context(start=160_000)
    short = _final("等一下")
    question = replace(short, text="等一下我想问云是怎么变出来的", capture_end_sample=196_000)
    context.pending.pending_partial = replace(question, is_final=False)
    session._maybe_pin_playback_stop(context, short, source="final")
    assert session.commits == 1
    assert 0 < context.pending.turn_endpoint_grace_deadline - time.monotonic() <= 0.25
    session._maybe_pin_playback_stop(context, replace(question, revision=2), source="final")
    assert context.pending.content_barge_in and session.commits == 2


def test_a_longer_stop_with_a_particle_keeps_the_immediate_stop_endpoint() -> None:
    session, context = _Session(), _context(start=160_000)
    short = _final("等一下")
    continuation = replace(short, text="等一下啊", is_final=False)
    before = time.monotonic()
    session._maybe_pin_playback_stop(context, short, source="final", continuation=continuation)
    assert context.pending.playback_stop_text == short.text
    assert context.pending.turn_endpoint_grace_deadline <= before + 0.05


@pytest.mark.asyncio
@pytest.mark.parametrize("revised", [False, True], ids=["last-final", "new-question"])
@pytest.mark.parametrize("same_boundary", [False, True], ids=["shorter-range", "same-range"])
async def test_shortened_final_commits_stop_or_upgrades_to_revised_question_by_deadline(
    revised: bool, same_boundary: bool
) -> None:
    async def scenario(harness):
        playing = await harness.start_story()
        start = harness.sample
        await harness.audio_frames(30)
        partial = _final("等一下，我想问云是怎么形成的", start=start, end=harness.sample, is_final=False)
        final = replace(partial, is_final=True, revision=2, text="等一下",
                        capture_end_sample=harness.sample if same_boundary else start + 6400)
        accept = harness.registry.accept_asr_result
        assert await accept(harness.identity.session_id, partial)
        assert not harness.cancel_effects()
        assert await accept(harness.identity.session_id, final)
        assert harness.context.pending.turn_endpoint_sample == final.capture_end_sample
        if revised:
            assert await accept(harness.identity.session_id, replace(partial, is_final=True, revision=3))
        await harness.wait_for(lambda: len(harness.cancel_effects()) == 1, timeout=0.8)
        if revised:
            await harness.wait_for(lambda: harness.story.reply_calls == 2)
        else:
            harness.assert_story_stopped_session_open(playing)
            assert harness.story.reply_calls == 1

    await _run_story(_device_identity("shrinking-stop-final"), scenario)


@pytest.mark.parametrize("guard", ["echo", "low_information_fragment"])
def test_echo_or_guarded_partial_does_not_delay_independent_stop(guard: str) -> None:
    short = _final("等一下")
    partial = replace(short, is_final=False, text="等一下云是怎么形成的", capture_end_sample=196_000)
    session = _Session()
    context = _context(start=short.capture_start_sample, playing=STORY,
                       spoken=partial.text if guard == "echo" else STORY, pending_partial=partial)
    if guard != "echo":
        context.runtime.playback_guarded_reason = lambda text, **_: guard if text == partial.text else None
    before = time.monotonic()
    session._maybe_pin_playback_stop(
        context, short, source="final", continuation=context.pending.longer_partial(short)
    )
    assert session.commits == 1
    assert context.pending.turn_endpoint_grace_deadline <= before + 0.05


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prefix", "question", "last_end_ms", "intermediate"),
    [
        ("等一下", "等一下，我想问另一个问题，云是怎么变出来的？", 600, ()),
        ("等等", "等等，为什么雨后会有彩虹？", 600, ()),
        ("等一下。", "等一下，我想问另一个问题，云是怎么变出来的？", 600, ()),
        ("等一下", "等一下，我想问另一个问题，云是怎么变出来的？", 4380, ()),
        ("等一下", "等一下，我想问另一个问题，云是怎么变出来的？", 4380,
         (("等一下", 600), ("等一下，我想问", 1200))),
    ],
    ids=["c07", "rainbow", "punctuation", "extended-end", "intermediate-partials"],
)
async def test_short_final_preserves_the_full_question_through_volc_and_the_registry(
    prefix: str, question: str, last_end_ms: int, intermediate: tuple[tuple[str, int], ...]
) -> None:
    async def scenario(harness):
        story = await harness.start_story()
        start = harness.sample
        await harness.audio_frames(last_end_ms // 20)
        provider = VolcASRSession(VolcASRConfig(app_id="", access_token=""))
        provider.task_id = "offline"
        adapter = ExistingVoiceProviderAdapter(lambda: provider, harness.story, harness.story)

        async def accept(text: str, end_ms: int, *, definite: bool = False, last: bool = False) -> bool:
            transcript = VolcTranscript(text, definite, start // 16, start // 16 + end_ms)
            await provider._emit_transcript(transcript, final=last)
            result = adapter._map_asr_event(provider, provider.events.get_nowait(), harness.identity.stream_epoch)
            assert result is not None
            assert result.sentence_id == "1"
            return await harness.registry.accept_asr_result(harness.identity.session_id, result)

        assert await accept(question[:-2], last_end_ms)
        assert await accept(prefix, 600, definite=True)
        await harness.assert_story_still_playing(story)
        for text, end_ms in intermediate:
            assert await accept(text, end_ms) == (end_ms > 600)
        assert await accept(question, last_end_ms, last=True)
        await harness.wait_for(lambda: harness.story.reply_calls == 2)
        [effect] = harness.cancel_effects()
        assert effect.source_event_id == "media_content_barge_in"
        await harness.playback_ended()
        delivery = harness.deliveries_for(harness.runtime.fence)[-1]
        assert delivery["actual_heard"] and delivery["playback_ended"]

    await _run_story(_device_identity("equal-boundary-question"), scenario)


@pytest.mark.asyncio
async def test_higher_final_revision_overtakes_suspended_transcript(monkeypatch, caplog) -> None:
    async def scenario(harness):
        await harness.start_story()
        start = harness.sample
        await harness.audio_frames(30)
        short = _final("等一下", start=start, end=start + 6400)
        question = replace(short, revision=2, capture_end_sample=harness.sample, text="等一下，我想问云是怎么形成的？")
        ready, resume = asyncio.Event(), asyncio.Event()
        bridge = type(harness.registry.bridge)
        emit = bridge.emit_transcript

        async def pause(instance, session_id, segment, **kwargs):
            if segment.text == short.text:
                ready.set()
                await resume.wait()
            return await emit(instance, session_id, segment, **kwargs)

        monkeypatch.setattr(bridge, "emit_transcript", pause)
        monkeypatch.setattr(type(harness.registry), "_schedule_turn_commit", lambda *_: None)
        accept = harness.registry.accept_asr_result
        older = asyncio.create_task(accept(harness.identity.session_id, short))
        try:
            await asyncio.wait_for(ready.wait(), 1)
            assert await accept(harness.identity.session_id, question)
        finally:
            resume.set()
        assert not await older
        assert "stage=transcript reason=interval_conflict" in caplog.text
        assert harness.runtime.speech_timeline.committed_sample < short.capture_end_sample
        assert harness.context.pending.content_barge_in and harness.context.pending.playback_stop_text is None

    await _run_story(_device_identity("final-revision-overtake"), scenario)


@pytest.mark.asyncio
async def test_protected_echo_ownership_expires_without_consuming_new_evidence() -> None:
    from services.agent.src.voice_core.media_session_pending_turn import ProtectedInput

    context = _context(start=160_000, endpoint=176_000, words=STORY)
    context.runtime.playback_guarded_reason = lambda *_args, **_kwargs: "assistant_echo"
    ProtectedInput.observe(context, 176_000, STORY)
    owner = context.pending.protected_input
    assert owner.discard_reason(context, 160_000, 176_000, STORY) == "protected_playback_echo"
    assert owner.discard_reason(context, 160_000, 176_000, "云是怎么变出来的？") is None
    context.runtime.fence = context.runtime.fence.bump_generation()
    assert owner.discard_reason(context, 160_000, 176_000, STORY) == "stale_protected_input"
    assert owner.discard_reason(context, 176_000, 192_000, STORY) is None
    context.stream_epoch += 1
    assert owner.discard_reason(context, 160_000, 176_000, STORY) is None
    context.pending.reset()
    assert context.pending.protected_input is None


def test_a_stop_word_after_an_earlier_pin_says_the_endpoint_was_taken(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The 2026-09-29 note: a misheard 「停」 pinned the endpoint, the real one was refused.
    session, context = _Session(), _context(endpoint=150_000, start=140_000, words="行。")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("别说了。"), source="final")

    [line] = _lines(caplog, "media playback-stop not taken")
    assert "reason=endpoint_already_pinned" in line and "stop_word=True" in line
    assert "endpoint_ms=-625" in line and "别说了" not in line
    assert context.pending.turn_endpoint_sample == 150_000 and session.commits == 0


class _Timer:
    """The tail-timeout handle of the pin that is replaced."""

    def __init__(self) -> None:
        self.is_cancelled = False

    def cancel(self) -> None:
        self.is_cancelled = True

    def cancelled(self) -> bool:
        return self.is_cancelled


def test_a_stop_word_replaces_the_endpoint_of_a_turn_with_no_words(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # soak10 2026-10-02: a VAD edge on room noise pinned an empty turn and the 「别说了」
    # after it was refused as endpoint_already_pinned until the ASR tail timeout.
    session, context = _Session(), _context(endpoint=150_000, start=140_000)
    timer = _Timer()
    context.pending.turn_endpoint_timeout_handle = timer
    context.pending.turn_endpoint_tail_deadline = 1.0
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("别说了。"), source="final")

    assert context.pending.turn_endpoint_sample == 176_000 and session.commits == 1
    assert context.pending.turn_retire_sample == 176_000
    # The replaced pin's tail timer belongs to its endpoint: the new one gets its own bound.
    assert timer.is_cancelled and context.pending.turn_endpoint_timeout_handle is None
    assert context.pending.turn_endpoint_tail_deadline is None
    assert context.pending.turn_endpoint_grace_deadline is not None
    [line] = _lines(caplog, "media early playback-stop endpoint")
    assert "replaced_empty_endpoint=150000" in line and "stop_word=True" in line
    assert "别说了" not in line and not _lines(caplog, "media playback-stop not taken")


@pytest.mark.parametrize(
    ("pin", "start", "words", "final_start"),
    [
        pytest.param({}, 140_000, "行。", 160_000, id="words-in-the-pinned-range"),
        pytest.param({}, 140_000, "", 145_000, id="pin-still-covers-the-final"),
        pytest.param({}, None, "", 160_000, id="no-turn-start"),
        pytest.param({"clock_fact_endpoint_pinned": 150_000}, 140_000, "", 160_000, id="clock-pin"),
        pytest.param(
            {"conversation_close_endpoint_pinned": 150_000}, 140_000, "", 160_000, id="close-pin"
        ),
        pytest.param(
            {"live_query_endpoint_pinned": 150_000}, 140_000, "", 160_000, id="live-query-pin"
        ),
        pytest.param(
            {"clock_fact_forced_text": "现在几点了"}, 140_000, "", 160_000, id="forced-clock-text"
        ),
        pytest.param(
            {"live_query_forced_text": "明天天气怎么样"}, 140_000, "", 160_000, id="forced-lookup"
        ),
    ],
)
def test_a_pin_that_is_a_real_turn_still_refuses_the_stop_word(
    caplog: pytest.LogCaptureFixture,
    pin: dict[str, Any],
    start: int | None,
    words: str,
    final_start: int,
) -> None:
    session = _Session()
    context = _context(endpoint=150_000, start=start, words=words, **pin)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(
            context, _final("别说了。", start=final_start, end=final_start + 16_000), source="final"
        )

    [line] = _lines(caplog, "media playback-stop not taken")
    assert "reason=endpoint_already_pinned" in line
    assert context.pending.turn_endpoint_sample == 150_000 and session.commits == 0


@pytest.mark.parametrize(
    ("start", "endpoint"),
    [
        pytest.param(140_000, 150_000, id="wordless-range"),
        pytest.param(150_000, 150_000, id="pin-at-the-turn-start"),
    ],
)
def test_a_content_question_takes_over_an_empty_pin(
    caplog: pytest.LogCaptureFixture,
    start: int,
    endpoint: int,
) -> None:
    # soak 2026-10-30 t019: a wordless VAD pinned its own start, and the owner's
    # question after it was refused as endpoint_already_pinned until the tail timeout.
    session, context = _Session(), _context(endpoint=endpoint, start=start)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("我们下午几点出发"), source="final")

    assert context.pending.turn_endpoint_sample == 176_000 and session.commits == 1
    assert context.pending.content_barge_in is True
    [line] = _lines(caplog, "media early playback-stop endpoint")
    assert "content_barge_in=True" in line and f"replaced_empty_endpoint={endpoint}" in line
    assert not _lines(caplog, "media playback-stop not taken")


def test_a_content_question_inside_an_empty_pin_is_a_tail_not_a_barge(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The pin has no words, but the final starts inside the range it covers:
    # that is the turn's own tail, not the later question that may take it.
    session, context = _Session(), _context(endpoint=150_000, start=140_000)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(
            context,
            _final("我们下午几点出发", start=145_000, end=161_000),
            source="final",
            handled_range=(140_000, 150_000),
        )

    [line] = _lines(caplog, "media playback-stop not taken")
    assert "reason=overlapping_turn_final" in line and "content_barge_in=True" in line
    assert context.pending.turn_endpoint_sample == 150_000 and session.commits == 0


def test_speech_with_no_content_still_leaves_an_empty_pin_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A backchannel has no question to answer; the pin stays and the log names it.
    session, context = _Session(), _context(endpoint=150_000, start=140_000)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("嗯。"), source="final")

    [line] = _lines(caplog, "media playback-stop not taken")
    assert "reason=endpoint_already_pinned" in line and "stop_word=False" in line
    assert context.pending.turn_endpoint_sample == 150_000 and session.commits == 0


def test_a_stop_word_the_later_guards_refuse_leaves_the_empty_pin_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, context = _Session(), _context(endpoint=150_000, start=140_000, spoken="大喊：停！")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("停"), source="final")
    assert _lines(caplog, "media playback stop ignored as reply echo")
    assert context.pending.turn_endpoint_sample == 150_000 and session.commits == 0

    caplog.clear()
    session, context = _Session(in_flight=False), _context(endpoint=150_000, start=140_000)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("停"), source="final")
    [line] = _lines(caplog, "media playback-stop not taken")
    assert "reason=no_reply_in_flight" in line
    assert context.pending.turn_endpoint_sample == 150_000 and session.commits == 0


def test_the_not_stop_word_line_carries_the_redacted_final(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, context = _Session(), _context()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("现在可。"), source="final")

    [line] = _lines(caplog, "media playback-stop not taken")
    assert "reason=not_stop_word" in line and "stop_word=False" in line and "in_flight=True" in line
    assert "asr_text=4:现在可。" in line and "text_len=4" in line


def test_the_not_stop_word_line_redacts_pii_in_the_final(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, context = _Session(), _context()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("打13812345678"), source="final")

    [line] = _lines(caplog, "media playback-stop not taken")
    assert "reason=not_stop_word" in line and "asr_text=12:打[手机号]" in line
    assert "13812345678" not in line


def test_a_clear_stop_word_still_pins_the_stop(caplog: pytest.LogCaptureFixture) -> None:
    session, context = _Session(), _context()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("别说了。"), source="final")

    assert context.pending.turn_endpoint_sample == 176_000 and session.commits == 1
    assert context.pending.playback_stop_text == "别说了。"
    assert context.pending.content_barge_in is False
    [line] = _lines(caplog, "media early playback-stop endpoint")
    assert "stop_word=True" in line and "echo=False" in line
    assert not _lines(caplog, "media playback-stop not taken")


def test_a_stop_word_the_reply_itself_just_said_is_still_echo(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, context = (
        _Session(),
        _context(
            spoken="小兔子大喊：停！",
            playing="小兔子大喊：停！",
        ),
    )
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("停"), source="final")

    assert context.pending.turn_endpoint_sample is None and session.commits == 0
    [line] = _lines(caplog, "media playback stop ignored as reply echo")
    assert "echo=True" in line


def test_a_stop_word_is_allowed_when_the_current_line_has_no_stop_character(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An earlier 「停」 in the reply must not swallow a later real stop."""

    session, context = (
        _Session(),
        _context(
            spoken="小兔子大喊：停！然后继续跑。",
            playing="然后继续跑。",
        ),
    )
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("停"), source="final")

    assert context.pending.turn_endpoint_sample == 176_000 and session.commits == 1
    [line] = _lines(caplog, "media early playback-stop endpoint")
    assert "stop_word=True" in line and "echo=False" in line
    assert not _lines(caplog, "media playback stop ignored as reply echo")


def test_a_stop_word_is_allowed_when_the_playing_line_is_unknown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, context = _Session(), _context(spoken="小兔子大喊：停！", playing="")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("停"), source="final")

    assert context.pending.turn_endpoint_sample == 176_000 and session.commits == 1
    assert not _lines(caplog, "media playback stop ignored as reply echo")


def test_ordinary_speech_outside_playback_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    session, context = _Session(in_flight=False), _context()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("恐龙都吃什么东西？"), source="final")

    assert not caplog.records
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("停"), source="final")
    [line] = _lines(caplog, "media playback-stop not taken")
    assert "reason=no_reply_in_flight" in line


def test_a_question_heard_during_playback_pins_and_is_not_a_control_turn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, context = _Session(), _context()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(
            context, _final("等一下，我想问另一个问题，云是怎么变出来的？"), source="final"
        )

    assert context.pending.turn_endpoint_sample == 176_000 and session.commits == 1
    assert context.pending.content_barge_in is True
    assert context.pending.playback_stop_text is None
    assert not _lines(caplog, "media playback-stop not taken")


def test_a_question_the_playing_line_already_says_is_echo(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, context = _Session(), _context()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("小刺猬回到家，"), source="final")

    [line] = _lines(caplog, "media playback-stop not taken")
    assert "reason=not_stop_word" in line and "echo=True" in line
    assert context.pending.turn_endpoint_sample is None and session.commits == 0
    assert context.pending.content_barge_in is False


def test_a_backchannel_alone_does_not_pin_the_endpoint(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, context = _Session(), _context()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        session._maybe_pin_playback_stop(context, _final("嗯。"), source="final")

    [line] = _lines(caplog, "media playback-stop not taken")
    assert "reason=not_stop_word" in line
    assert context.pending.turn_endpoint_sample is None and session.commits == 0
    assert context.pending.content_barge_in is False


def test_a_rejected_final_says_whether_it_was_a_stop_word(caplog: pytest.LogCaptureFixture) -> None:
    session = _CommitSession(_context())
    with caplog.at_level(logging.INFO, logger=COMMIT_LOGGER):
        decision = session._reject_accepted_final(
            "s1", _final("别说了。"), ASRDecisionReason.INTERVAL_CONFLICT, stage="transcript"
        )
        session._reject_accepted_final(
            "s1",
            _final("别说", is_final=False),
            ASRDecisionReason.INTERVAL_CONFLICT,
            stage="transcript",
        )

    assert decision.accepted is None and decision.reason is ASRDecisionReason.INTERVAL_CONFLICT
    [line] = _lines(caplog, "media ASR result rejected")
    assert "stage=transcript" in line and "stop_word=True" in line and "别说了" not in line
