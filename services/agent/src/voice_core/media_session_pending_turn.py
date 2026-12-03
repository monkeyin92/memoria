"""Mutable state of the one candidate user turn a Media Voice session holds."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

from services.agent.src.contracts.ids import GenerationFence
from services.agent.src.voice_core.playback_text import _compact, resolve_playback_stop_text
from services.agent.src.voice_core.speech_end_denoise import SpeechEndDenoiseLatch
from services.agent.src.voice_core.speech_timeline import ASRResult

if TYPE_CHECKING:
    from services.agent.src.voice_core.media_session_state import MediaVoiceSessionState

# Who pinned the endpoint of a pending turn that has no accepted text yet:
# the device VAD end, or the playback-followup boundary.
EndpointPinSource = Literal["vad_end", "playback_followup"]
PROTECTED_RETIREMENTS = frozenset({"protected_playback_control", "protected_playback_echo", "stale_protected_input"})


class _VerdictRuntime(Protocol):
    def begin_turn_verdicts(self) -> None: ...


def open_turn_verdict_scope(pending: PendingTurn, runtime: _VerdictRuntime) -> None:
    """Open this turn's classifier scope once; the turn's reply joins it after the commit."""

    if pending.verdict_scope_open:
        return
    pending.verdict_scope_open = True
    runtime.begin_turn_verdicts()


@dataclass(frozen=True, slots=True)
class ProtectedInput:
    fence: GenerationFence
    stream_epoch: int
    start: int
    end: int
    text: str
    reason: str | None
    stop_text: str | None = None

    @classmethod
    def observe(cls, context: MediaVoiceSessionState, endpoint: int, playing_line: str) -> None:
        pending = context.pending
        start = pending.turn_start_sample
        if start is None:
            return
        text = context.runtime.speech_timeline.projected_text(
            stream_epoch=context.stream_epoch, start_sample=start, end_sample=endpoint
        )
        prior = pending.protected_input
        same_input = prior is not None and (prior.stream_epoch, prior.start, prior.end, prior.text) == (
            context.stream_epoch, start, endpoint, text
        )
        if same_input and prior and (prior.reason or not prior.fence.matches(context.runtime.fence)):
            return
        reason = None
        pinned = pending.playback_stop_final
        if (
            pinned is not None and pinned.stream_epoch == context.stream_epoch
            and start <= pinned.capture_start_sample < pinned.capture_end_sample <= endpoint
            and pending.playback_stop_text
            and resolve_playback_stop_text(text, playback_text=context.output.assistant_text) == pending.playback_stop_text
        ):
            reason = "protected_playback_control"
        elif (
            text and _compact(text) == _compact(playing_line)
            and context.runtime.playback_guarded_reason(text, duration_ms=(endpoint - start) // 16)
            == "assistant_echo"
        ):
            reason = "protected_playback_echo"
        if not same_input or reason:
            pending.protected_input = cls(
                context.runtime.fence, context.stream_epoch, start, endpoint, text, reason,
                pending.playback_stop_text if reason == "protected_playback_control" else None,
            )

    def discard_reason(self, context: MediaVoiceSessionState, start: int, end: int,
                       text: str) -> str | None:
        if (context.stream_epoch, start, end) != (self.stream_epoch, self.start, self.end):
            return None
        if text != self.text and text != self.stop_text:
            return None
        current = context.runtime.fence
        if not self.fence.matches(current) and (
            self.reason is not None or self.fence.turn_id != current.turn_id
            or self.fence.session_epoch != current.session_epoch or self.fence.session_id != current.session_id
        ):
            return "stale_protected_input"
        return self.reason

    def still_pending(self, context: MediaVoiceSessionState) -> bool:
        pending = context.pending
        return (
            pending.protected_input is self and context.stream_epoch == self.stream_epoch
            and pending.turn_start_sample == self.start and pending.turn_endpoint_sample == self.end
            and (pending.turn_end_sample or 0) <= self.end
        )


@dataclass(slots=True)
class PendingTurn:
    """The pending turn's range, endpoint timers, pins and forced texts.

    ``reset`` clears the turn when it commits, is discarded or the stream
    rotates. The reopen-evidence and evidence-less-hold fields belong to the
    same turn but are cleared by their own owners, so ``reset`` leaves them.
    """

    admitted_input_stream_epoch: int | None = None
    # Only accepted VAD owns this latch; ASR admission/turn ranges do not prove
    # that speech is still in progress.
    active_vad_stream_epoch: int | None = None
    active_vad_start_sample: int | None = None
    # Independent wall-clock bound for one accepted user utterance.  This is
    # deliberately separate from owner-silence timing: a stuck VAD stream
    # must eventually fail closed even while the owner is still speaking.
    max_user_speech_task: asyncio.Task[None] | None = None
    max_user_speech_deadline: float | None = None
    committed_asr_keys: OrderedDict[tuple[int, str, int, int], None] = field(
        default_factory=OrderedDict
    )
    turn_start_sample: int | None = None
    # One classifier scope per turn: opened by the turn's first speech, kept through its reply.
    verdict_scope_open: bool = False
    turn_input_fence: GenerationFence | None = None
    turn_end_sample: int | None = None
    turn_endpoint_sample: int | None = None
    # Voiced samples the device VAD reported across this turn's segments; ``None`` until a device VAD end.
    device_voiced_samples: int | None = None
    # Only set while ``turn_endpoint_sample`` came from a source that a later
    # final of the turn's own speech may take back (see media_session_commit).
    empty_turn_endpoint_pin: EndpointPinSource | None = None
    child_speech_ended_mono: float | None = None
    speech_end_denoise_latch: SpeechEndDenoiseLatch | None = None
    turn_retire_sample: int | None = None
    turn_endpoint_grace_deadline: float | None = None
    turn_endpoint_tail_deadline: float | None = None
    turn_endpoint_timeout_handle: asyncio.TimerHandle | None = None
    # Commits the stable partial when the provider final is late (media_session_final_fallback).
    final_missing_fallback_handle: asyncio.TimerHandle | None = None
    # The endpoint whose absolute tail was already restarted for words past it (logged once).
    tail_restarted_endpoint: int | None = None
    # Armed by the first final with no device VAD end: the commit waits at most this long for that signal.
    final_vad_end_wait_handle: asyncio.TimerHandle | None = None
    # The endpoint the final wait committed at; a later device VAD end must not move it.
    final_vad_endpoint_pinned: int | None = None
    # A turn that already has text, reopened by a later vad.start: the
    # text-covered endpoint to fall back to, the transcript end it had, and
    # the bounded window for the new speech to produce any text of its own.
    reopen_evidence_endpoint: int | None = None
    reopen_evidence_turn_end: int | None = None
    reopen_evidence_turn_start: int | None = None
    reopen_evidence_handle: asyncio.TimerHandle | None = None
    # When admitted output first waited behind the floor; bounds how long a
    # pending turn with no text evidence (room-noise VAD) may keep holding it.
    evidence_less_hold_since: float | None = None
    evidence_less_hold_handle: asyncio.TimerHandle | None = None
    # Observed while a reply owned output; not proof of acoustic echo.
    pending_turn_playback_overlap: bool = False
    # Closed candidate input may not re-enter through ASR, rescue, or VAD.
    pending_turn_onset_floor: int | None = None
    # Endpoint pinned by the playback-followup path; a later guarded final may
    # advance it while the utterance keeps producing post-boundary finals.
    playback_followup_endpoint_sample: int | None = None
    # The stop phrase whose interval endpointed this turn.  The commit uses it
    # to keep the stop a control turn and to release it from the fixed-safety
    # hold; a text-based peel alone must not decide after the reply was muted.
    playback_stop_text: str | None = None
    playback_stop_final: ASRResult | None = None
    protected_input: ProtectedInput | None = None
    # True when ``playback_stop_text`` was stripped behind an echo prefix whose
    # continuation check already cleared it against the assistant line.
    playback_stop_from_echo_strip: bool = False
    # The utterance that ended the conversation explicitly; the media session
    # speaks the product farewell before standby when it is a farewell.
    conversation_close_text: str | None = None
    # A final heard during playback whose content, not a stop word, endpoints the turn:
    # the commit stops the playing reply before it prepares the answer.
    content_barge_in: bool = False
    # Wall clock when the follow-up pin first landed; bounds incomplete-hold deferrals.
    followup_pin_monotonic: float | None = None
    # The sentence the commit's head start was last started for: a reschedule of the same commit must
    # not start it again (``_warm_endpoint_commit``).
    warmed_commit_text: str | None = None
    turn_commit_retry_task: asyncio.Task[None] | None = None
    turn_commit_retry_attempt: int = 0
    turn_commit_retry_stream_epoch: int | None = None
    turn_commit_retry_endpoint_sample: int | None = None
    pending_partial: ASRResult | None = None
    last_accepted_final: ASRResult | None = None
    clock_fact_partial_text: str | None = None
    clock_fact_partial_stable_since: float | None = None
    # When set, a clock/date final already chose the turn endpoint; later VAD
    # tails must not extend the range or cancel the pending commit task.
    clock_fact_endpoint_pinned: int | None = None
    conversation_close_partial_text: str | None = None
    conversation_close_partial_stable_since: float | None = None
    conversation_close_endpoint_pinned: int | None = None
    conversation_close_semantic_text: str | None = None
    conversation_close_semantic_task: asyncio.Task[None] | None = None
    clock_fact_forced_text: str | None = None
    live_query_forced_text: str | None = None
    live_query_partial_text: str | None = None
    live_query_partial_stable_since: float | None = None
    live_query_endpoint_pinned: int | None = None
    # Set when the forced live-query text was recovered from a
    # CROSS_SENTENCE_OVERLAP rejection: in-range timeline text then belongs
    # to the blocking interval and the forced text must win unconditionally.
    live_query_forced_authoritative: bool = False

    def handled_range(self) -> tuple[int | None, int | None]:
        return self.turn_start_sample, max(self.turn_end_sample or 0, self.turn_endpoint_sample or 0) or None

    def superseded_final(self, result: ASRResult) -> bool:
        latest = self.last_accepted_final
        return bool(
            latest and result.is_final and latest.stream_epoch == result.stream_epoch
            and latest.task_epoch == result.task_epoch and latest.sentence_id == result.sentence_id
            and latest.revision > result.revision and latest.capture_start_sample <= result.capture_start_sample
            and latest.capture_end_sample >= result.capture_end_sample
        )

    def longer_partial(self, result: ASRResult) -> ASRResult | None:
        partial = self.pending_partial
        if (partial is None or (partial.stream_epoch, partial.task_epoch, partial.sentence_id,
                                partial.capture_start_sample) != (result.stream_epoch, result.task_epoch,
                                                                 result.sentence_id, result.capture_start_sample)
                or partial.capture_end_sample <= result.capture_end_sample):
            return None
        prefix, longer = _compact(result.text), _compact(partial.text)
        return partial if prefix and longer.startswith(prefix) and longer != prefix else None

    def revises_playback_stop(self, result: ASRResult) -> bool:
        pinned = self.playback_stop_final
        return bool(
            pinned and self.turn_endpoint_sample == pinned.capture_end_sample
            and pinned.stream_epoch == result.stream_epoch and pinned.task_epoch == result.task_epoch
            and pinned.sentence_id == result.sentence_id and pinned.capture_start_sample == result.capture_start_sample
            and result.revision > pinned.revision and result.capture_end_sample >= pinned.capture_end_sample
        )

    def restart_endpoint_bounds(self, grace_s: float) -> None:
        """Start a moved endpoint's grace and absolute tail bound over.

        A playback follow-up extends its pinned endpoint while the user keeps
        talking. Kept from the first pin, the absolute bound expired
        mid-sentence and put the device on standby with the question
        unanswered (turn_prepare_timeout, 2026-09-28).
        """

        self.turn_endpoint_grace_deadline = time.monotonic() + grace_s
        if self.turn_endpoint_timeout_handle is not None:
            self.turn_endpoint_timeout_handle.cancel()
        self.turn_endpoint_timeout_handle = None
        self.turn_endpoint_tail_deadline = None
        self.cancel_final_missing_fallback()

    def cancel_final_missing_fallback(self) -> None:
        if self.final_missing_fallback_handle is not None:
            self.final_missing_fallback_handle.cancel()
            self.final_missing_fallback_handle = None

    def clear_commit_retry(self) -> None:
        """Drop the retry state; never cancel the retry task that is running."""

        task = self.turn_commit_retry_task
        current_task = asyncio.current_task()
        if task is not None and task is not current_task and not task.done():
            task.cancel()
        self.turn_commit_retry_task = None
        self.turn_commit_retry_attempt = 0
        self.turn_commit_retry_stream_epoch = None
        self.turn_commit_retry_endpoint_sample = None

    def cancel_close_semantic(self) -> None:
        task = self.conversation_close_semantic_task
        if task is not None and not task.done():
            task.cancel()
        self.conversation_close_semantic_task = None
        self.conversation_close_semantic_text = None

    def reset(self) -> None:
        """Clear the turn in place, cancelling its timers and owned tasks.

        The running task (a max-speech or retry task that is itself resetting
        the turn) is never cancelled; the close-semantic task always is.
        """

        self.admitted_input_stream_epoch = None
        self.active_vad_stream_epoch = None
        self.active_vad_start_sample = None
        max_speech_task = self.max_user_speech_task
        self.max_user_speech_task = None
        self.max_user_speech_deadline = None
        if (
            max_speech_task is not None
            and max_speech_task is not asyncio.current_task()
            and not max_speech_task.done()
        ):
            max_speech_task.cancel()
        if self.turn_endpoint_timeout_handle is not None:
            self.turn_endpoint_timeout_handle.cancel()
            self.turn_endpoint_timeout_handle = None
        self.cancel_final_missing_fallback()
        self.tail_restarted_endpoint = None
        if self.final_vad_end_wait_handle is not None:
            self.final_vad_end_wait_handle.cancel()
            self.final_vad_end_wait_handle = None
        self.final_vad_endpoint_pinned = None
        self.clear_commit_retry()
        self.turn_start_sample = None
        self.verdict_scope_open = False
        self.turn_input_fence = None
        self.turn_end_sample = None
        self.turn_endpoint_sample = None
        self.device_voiced_samples = None
        self.empty_turn_endpoint_pin = None
        self.child_speech_ended_mono = None
        self.speech_end_denoise_latch = None
        self.turn_retire_sample = None
        self.turn_endpoint_grace_deadline = None
        self.turn_endpoint_tail_deadline = None
        self.pending_turn_playback_overlap = False
        self.pending_turn_onset_floor = None
        self.playback_followup_endpoint_sample = None
        self.playback_stop_text = None
        self.playback_stop_final = None
        self.protected_input = None
        self.playback_stop_from_echo_strip = False
        self.conversation_close_text = None
        self.content_barge_in = False
        self.followup_pin_monotonic = None
        self.warmed_commit_text = None
        self.committed_asr_keys.clear()
        self.pending_partial = None
        self.last_accepted_final = None
        self.clock_fact_partial_text = None
        self.clock_fact_partial_stable_since = None
        self.clock_fact_endpoint_pinned = None
        self.conversation_close_partial_text = None
        self.conversation_close_partial_stable_since = None
        self.conversation_close_endpoint_pinned = None
        self.cancel_close_semantic()
        self.clock_fact_forced_text = None
        self.live_query_forced_text = None
        self.live_query_partial_text = None
        self.live_query_partial_stable_since = None
        self.live_query_endpoint_pinned = None
        self.live_query_forced_authoritative = False
