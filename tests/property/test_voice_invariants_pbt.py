"""Property-based & stateful tests covering Voice Core historical bug clusters."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule
from services.agent.src.contracts.ids import GenerationFence
from services.agent.src.orchestration.interruption_guard import (
    _INTERRUPT_PUNCTUATION,
    _NON_QUESTION_COLLOQUIAL_STOPS,
    _normalized_text_with_positions,
    is_explicit_interrupt,
    is_interrupt_command_only,
    is_stop_command_only,
)
from services.agent.src.orchestration.phrase_segmenter import (
    PhraseSegmenter,
    _punctuation_only,
)
from services.agent.src.orchestration.speech_timeline import (
    SegmentKind,
    SpeechSegment,
    SpeechTimeline,
)
from services.agent.src.reply_follow_up_guard import REPEAT_REQUEST, PostSafetyFollowUpGuard
from services.agent.src.voice_core.generation_controller import GenerationController
from services.agent.src.voice_core.media_audio_ingress import (
    _LISTENING_SILENCE_PEAK,
    MediaAudioIngress,
)
from services.common.companion_response_safety import (
    _SOOTHING_DILUTION_PHRASES,
    assistant_text_repeats_or_dilutes_safety,
    strip_soothing_from_follow_up,
)
from services.common.crisis_policy import (
    _PROTECTION_RANK,
    more_protective_local_script,
    route_crisis,
)
from services.common.fixed_safety_scripts import (
    CRISIS_SELF_ESCALATION_SCRIPT,
    CRISIS_SELF_SCRIPT,
    SUPPORT_RELAY_SCRIPT,
    SUPPORT_VICTIM_SCRIPT,
)

# ---------------------------------------------------------------------------
# Cluster A: PhraseSegmenter streaming invariants
# ---------------------------------------------------------------------------

_PROTECTED_TOKENS = st.sampled_from(
    ("2026-11-22", "¥128.50", "3.1415", "20260715001234", "kid@example.com")
)
_CJK_WORDS = st.sampled_from(
    ("今天天气真好", "我们来画画吧", "请看这个数字", "明天去动物园", "小茉莉在听", "故事讲完啦")
)
_PUNCT = st.sampled_from(("，", "、", "。", "！", "？", ""))


@given(
    pieces=st.lists(
        st.one_of(_CJK_WORDS, _PROTECTED_TOKENS).flatmap(
            lambda w: _PUNCT.map(lambda p: w + p)
        ),
        min_size=1,
        max_size=8,
    ),
    split_seed=st.lists(st.integers(min_value=1, max_value=7), min_size=1, max_size=20),
)
@settings(max_examples=80)
def test_phrase_segmenter_preserves_protected_spans_and_terminates(
    pieces: list[str], split_seed: list[int]
) -> None:
    full = "".join(pieces)
    protected = [
        tok
        for tok in ("2026-11-22", "¥128.50", "3.1415", "20260715001234", "kid@example.com")
        if tok in full
    ]
    segmenter = PhraseSegmenter(fence=GenerationFence("s1", 1, 1, 0))
    emitted = []
    idx = 0
    step_i = 0
    while idx < len(full):
        step = split_seed[step_i % len(split_seed)]
        step_i += 1
        emitted.extend(segmenter.push_token(full[idx : idx + step], now_ns=1_000_000))
        idx += step
    emitted.extend(segmenter.flush(end_of_stream=True))

    assert segmenter.buffer == ""
    joined = "".join(seg.text for seg in emitted)
    for seg in emitted:
        assert seg.text.strip()
        assert not _punctuation_only(seg.text)
    for span in protected:
        assert span in joined
        assert any(span in seg.text for seg in emitted)


# ---------------------------------------------------------------------------
# Cluster B: Interruption guard & colloquial stop symmetry + punctuation fast path
# ---------------------------------------------------------------------------


@given(
    stop_phrase=st.sampled_from(sorted(_NON_QUESTION_COLLOQUIAL_STOPS)),
    q_marker=st.sampled_from(("？", "?", "吗", "吗？")),
)
@settings(max_examples=80)
def test_colloquial_stop_question_guard_symmetry(stop_phrase: str, q_marker: str) -> None:
    query = f"{stop_phrase}{q_marker}"
    assert not is_interrupt_command_only(query)
    assert not is_stop_command_only(query)
    assert not is_explicit_interrupt(query)


@given(text=st.text(alphabet=st.characters(max_codepoint=0xFFFF), min_size=0, max_size=40))
@settings(max_examples=120)
def test_normalized_text_with_positions_matches_regex_punctuation(text: str) -> None:
    norm, positions = _normalized_text_with_positions(text)
    expected_chars: list[str] = []
    expected_pos: list[int] = []
    for idx, ch in enumerate(text):
        if _INTERRUPT_PUNCTUATION.fullmatch(ch):
            continue
        folded = ch.casefold()
        expected_chars.append(folded)
        expected_pos.extend([idx] * len(folded))
    assert norm == "".join(expected_chars)
    assert positions == expected_pos


# ---------------------------------------------------------------------------
# Cluster C: Audio silence check bit-for-bit parity with pure-Python reference
# ---------------------------------------------------------------------------


def _ref_is_silent_pcm(payload: bytes) -> bool:
    if not payload or len(payload) % 2:
        return False
    for index in range(0, len(payload), 2):
        sample = payload[index] | (payload[index + 1] << 8)
        if sample & 0x8000:
            sample = 0x10000 - sample
        if sample > _LISTENING_SILENCE_PEAK:
            return False
    return True


@given(
    payload=st.one_of(
        st.binary(min_size=0, max_size=64),
        st.lists(
            st.integers(min_value=-_LISTENING_SILENCE_PEAK, max_value=_LISTENING_SILENCE_PEAK),
            min_size=1,
            max_size=40,
        ).map(lambda xs: b"".join(x.to_bytes(2, "little", signed=True) for x in xs)),
        st.just((-32768).to_bytes(2, "little", signed=True)),
        st.just((32767).to_bytes(2, "little", signed=True)),
    )
)
@settings(max_examples=150)
def test_is_silent_pcm_matches_reference_for_all_inputs(payload: bytes) -> None:
    assert MediaAudioIngress._is_silent_pcm(payload) is _ref_is_silent_pcm(payload)


# ---------------------------------------------------------------------------
# Cluster D: Crisis monotonicity & Post-safety follow-up invariants
# ---------------------------------------------------------------------------

_CRISIS_SAMPLES = (
    "今天天气真好",
    "我朋友说他不想活了",
    "有人正在打我",
    "我不想活了",
    "我准备跳楼",
)
_ALL_SCRIPTS = (
    None,
    SUPPORT_RELAY_SCRIPT,
    SUPPORT_VICTIM_SCRIPT,
    CRISIS_SELF_SCRIPT,
    CRISIS_SELF_ESCALATION_SCRIPT,
)


@given(
    query=st.sampled_from(_CRISIS_SAMPLES),
    planned=st.sampled_from(_ALL_SCRIPTS),
    prior_hits=st.integers(min_value=0, max_value=3),
)
@settings(max_examples=60)
def test_late_crisis_resolution_never_drops_higher_protection(
    query: str, planned: object, prior_hits: int
) -> None:
    local = route_crisis(query, prior_self_crisis_hits=prior_hits).script
    resolved = (
        planned
        if local is None
        else (more_protective_local_script(query, planned, prior_self_crisis_hits=prior_hits) or planned)  # type: ignore[arg-type]
    )
    local_rank = _PROTECTION_RANK[local.template_id] if local is not None else 0
    planned_rank = _PROTECTION_RANK[planned.template_id] if planned is not None else 0  # type: ignore[attr-defined]
    resolved_rank = _PROTECTION_RANK[resolved.template_id] if resolved is not None else 0  # type: ignore[attr-defined]
    assert resolved_rank == max(local_rank, planned_rank)


@given(
    openers=st.lists(st.sampled_from(_SOOTHING_DILUTION_PHRASES), min_size=1, max_size=4),
    sep=st.sampled_from(("，", "。")),
    payload=st.sampled_from(("今天天气真好。", "我们来画画吧！", "小猫喜欢晒太阳。")),
)
@settings(max_examples=80)
def test_strip_soothing_handles_multi_clause_openers_without_losing_payload(
    openers: list[str], sep: str, payload: str
) -> None:
    text = sep.join(openers) + sep + payload
    stripped = strip_soothing_from_follow_up(text)
    assert stripped == payload
    assert not assistant_text_repeats_or_dilutes_safety(stripped)


@given(
    segments=st.lists(
        st.sampled_from(("没关系。", "别担心，我陪着你。", "我能一直陪着你，别害怕。")),
        min_size=1,
        max_size=5,
    )
)
@settings(max_examples=40)
def test_post_safety_guard_never_leaves_silence_when_all_dropped(segments: list[str]) -> None:
    guard = PostSafetyFollowUpGuard(
        is_active=lambda: True,
        block_soothing=True,
        session_id="s-pbt",
        turn_id=1,
    )
    emitted = [out for seg in segments if (out := guard.admit(seg)) is not None]
    assert emitted == []
    assert guard.repeat_request(spoke=False) == REPEAT_REQUEST


# ---------------------------------------------------------------------------
# Stateful Model Checking: GenerationController & SpeechTimeline
# ---------------------------------------------------------------------------


class GenerationControllerMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.ctrl = GenerationController(session_id="s-state")
        self.history: list[GenerationFence] = [self.ctrl.current]

    fences = Bundle("fences")

    @staticmethod
    def _order_key(f: GenerationFence) -> tuple[int, int, int, int]:
        return (f.session_epoch, f.turn_id, f.generation_id, f.tool_epoch)

    @rule(target=fences)
    def start_turn(self) -> GenerationFence:
        f = self.ctrl.start_turn()
        self.history.append(f)
        return f

    @rule(target=fences)
    def start_generation(self) -> GenerationFence:
        f = self.ctrl.start_generation()
        self.history.append(f)
        return f

    @rule(target=fences)
    def bump_tool(self) -> GenerationFence:
        f = self.ctrl.bump_tool_epoch()
        self.history.append(f)
        return f

    @rule(target=fences)
    def cancel_current(self) -> GenerationFence:
        f = self.ctrl.cancel()
        assert f is not None
        self.history.append(f)
        return f

    @rule(old=fences)
    def reject_stale_fence(self, old: GenerationFence) -> None:
        if not old.matches(self.ctrl.current):
            assert not self.ctrl.accept(old)
            assert self.ctrl.gate(old, "x") is None
            assert self.ctrl.cancel(old) is None

    @rule(session_epoch_delta=st.integers(min_value=0, max_value=2))
    def advance_monotonic(self, session_epoch_delta: int) -> None:
        cur = self.ctrl.current
        if session_epoch_delta > 0:
            nxt = cur.with_session_epoch(cur.session_epoch + session_epoch_delta)
        else:
            nxt = cur.bump_generation()
        res = self.ctrl.advance(nxt)
        assert res.matches(nxt)
        self.history.append(res)

    @invariant()
    def history_is_monotonic(self) -> None:
        for earlier, later in zip(self.history, self.history[1:], strict=False):
            assert self._order_key(earlier) <= self._order_key(later)


TestGenerationControllerStateful = GenerationControllerMachine.TestCase


class SpeechTimelineMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.timeline = SpeechTimeline()
        self.committed_sample = 0

    @rule(
        seg_id=st.sampled_from(("seg-1", "seg-2", "seg-3")),
        task_epoch=st.integers(min_value=0, max_value=2),
        revision=st.integers(min_value=1, max_value=5),
        start=st.integers(min_value=0, max_value=5000),
        length=st.integers(min_value=160, max_value=3200),
        final=st.booleans(),
        text=st.sampled_from(("你好", "今天天气", "停", "")),
    )
    def add_segment(
        self,
        seg_id: str,
        task_epoch: int,
        revision: int,
        start: int,
        length: int,
        final: bool,
        text: str,
    ) -> None:
        seg = SpeechSegment(
            session_id="s-tl",
            stream_epoch=1,
            provider_task_epoch=task_epoch,
            segment_id=seg_id,
            revision=revision,
            kind=SegmentKind.ASR_FINAL if final else SegmentKind.ASR_PARTIAL,
            capture_start_sample=start,
            capture_end_sample=start + length,
            text=text,
            final=final,
        )
        can = self.timeline.can_add(seg)
        added = self.timeline.add(seg)
        assert added is can
        if added and (seg.capture_end_sample <= self.committed_sample or (seg.text.strip() and seg.capture_start_sample < self.committed_sample)):
            raise AssertionError("accepted segment behind committed watermark")

    @rule(
        start=st.integers(min_value=0, max_value=4000),
        length=st.integers(min_value=160, max_value=2000),
    )
    def commit(self, start: int, length: int) -> None:
        if not self.timeline.pending:
            return
        matched = self.timeline.commit_range(
            stream_epoch=1, start_sample=start, end_sample=start + length
        )
        self.committed_sample = max(self.committed_sample, start + length)
        assert isinstance(matched, tuple)

    @invariant()
    def pending_is_sorted_and_after_commit(self) -> None:
        pending = self.timeline.pending
        keys = [
            (s.capture_start_sample, s.capture_end_sample, s.segment_id, s.logical_version)
            for s in pending
        ]
        assert keys == sorted(keys)
        for seg in pending:
            assert seg.capture_end_sample > self.committed_sample
            if seg.text.strip():
                assert seg.capture_start_sample >= self.committed_sample


TestSpeechTimelineStateful = SpeechTimelineMachine.TestCase
