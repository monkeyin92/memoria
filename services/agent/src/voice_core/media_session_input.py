"""Inbound audio/VAD/KWS coordination for one Media Voice session."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from services.agent.src.contracts.ids import GenerationFence
from services.agent.src.orchestration.conversation_projection import TurnPhase
from services.agent.src.orchestration.interaction_plane import (
    InteractionEvent,
    InteractionSnapshot,
)
from services.agent.src.orchestration.interruption_guard import PlaybackInputDecision
from services.agent.src.voice_core.generated.memoria.media.v1 import media_pb2 as _media_pb2
from services.agent.src.voice_core.interruption import (
    InterruptionPolicy,
    evidence_from_speech_segment,
)
from services.agent.src.voice_core.media_bridge_server import MediaBridgeSession
from services.agent.src.voice_core.media_protocol import (
    AudioFrame,
    SessionIdentity,
    should_pause_asr_for_playback,
)
from services.agent.src.voice_core.media_session_pending_turn import open_turn_verdict_scope
from services.agent.src.voice_core.media_session_state import (
    MediaVoiceSessionState as _MediaVoiceSession,
)
from services.agent.src.voice_core.speech_end_denoise import SpeechEndDenoiseLatch
from services.agent.src.voice_core.speech_timeline import SegmentKind, SpeechSegment
from services.common.speech_end import speech_end_monotonic

if TYPE_CHECKING:
    from services.agent.src.observability.metrics import MetricsRegistry
    from services.agent.src.voice_core.grpc_bridge import MediaBridgeGrpcServer
    from services.agent.src.voice_core.media_audio_ingress import MediaAudioIngress

media_pb2: Any = _media_pb2
logger = logging.getLogger(__name__)

_EMPTY_VAD_RMS = 1e-4
# Opt-in forensic probe for uplink PCM disputes: one line per 25th frame.
_UPLINK_PCM_TRACE = os.getenv("MEMORIA_UPLINK_PCM_TRACE", "").strip().lower() not in {
    "",
    "0",
    "false",
    "off",
}
_UPLINK_PCM_TRACE_EVERY = 25


def _trace_uplink_pcm(session_id: str, frame: AudioFrame) -> None:
    """Report what the runtime actually received, not what a driver meant to send."""

    if frame.sequence % _UPLINK_PCM_TRACE_EVERY:
        return
    samples = memoryview(frame.payload).cast("h")
    rms = (sum(value * value for value in samples) / len(samples)) ** 0.5 if samples else 0.0
    logger.info(
        "media uplink pcm session=%s seq=%d sample=%d frames=%d bytes=%d rms=%.1f",
        session_id,
        frame.sequence,
        frame.capture_start_sample,
        frame.frame_samples,
        len(frame.payload),
        rms,
    )


# How long a turn that already has text may stay reopened by vad.start
# without the new speech producing any text of its own. Field 2026-09-28:
# background sound kept reopening an answered weather question for 17 s.
_REOPEN_EVIDENCE_WINDOW_S = 2.0


def _is_spurious_connect_vad(segment: SpeechSegment, context: _MediaVoiceSession) -> bool:
    """True for connect-time VAD that must not steal the wake-ack idle latch.

    Wake-word tail and the local listening cue can open a sample-0 VAD with
    leftover uplink RMS.  Until the allowlisted greeting has a first frame,
    that epoch must not take the floor.  Real speech after sample 0 still
    skips the greeting so we do not talk over the user.
    """

    if segment.kind is not SegmentKind.VAD:
        return False
    rms = segment.near_end_rms
    empty = rms is not None and rms <= _EMPTY_VAD_RMS
    pending_connect = context.device_wake_ack_pending and segment.capture_start_sample == 0
    if not segment.final:
        return empty or pending_connect
    if context.pending.turn_start_sample is not None:
        return False
    return empty or pending_connect


def _vad_precedes_pending_turn(segment: SpeechSegment, context: _MediaVoiceSession) -> bool:
    floor = context.pending.pending_turn_onset_floor
    if segment.kind is not SegmentKind.VAD:
        return False
    sample = segment.capture_start_sample
    if segment.final and segment.voiced_end_sample is not None:
        sample = segment.voiced_end_sample
    wake = context.listening_capture_resume_sample
    return (wake is not None and sample <= wake) or (floor is not None and sample < floor)


def _vad_end_covered_by_committed_turn(
    segment: SpeechSegment,
    context: _MediaVoiceSession,
    voiced_end_sample: int,
) -> bool:
    if (
        context.pending.active_vad_start_sample is not None
        or context.pending.turn_start_sample is not None
        or segment.stream_epoch != context.stream_epoch
    ):
        return False
    committed = int(getattr(context.asr, "last_committed_sample", 0) or 0)
    if committed <= 0:
        return False
    silent_end = context.ingress.contiguous_silent_end_from(
        stream_epoch=context.stream_epoch,
        sample=committed,
    )
    return voiced_end_sample <= max(committed, silent_end or 0)


class MediaSessionInputMixin:
    """Translate transport input into the existing turn/interaction fences."""

    if TYPE_CHECKING:
        bridge: MediaBridgeGrpcServer
        metrics: MetricsRegistry
        interruption_policy: InterruptionPolicy
        _audio_ingress: MediaAudioIngress
        _sessions: dict[str, _MediaVoiceSession]

        async def open_session(self, identity: SessionIdentity) -> _MediaVoiceSession: ...

        async def _apply_projection_segment(
            self, context: _MediaVoiceSession, segment: SpeechSegment
        ) -> None: ...

        def _schedule_turn_commit(self, context: _MediaVoiceSession) -> None: ...

        def _adaptive_endpoint_grace(
            self, context: _MediaVoiceSession, *, text: str | None = None
        ) -> float: ...

        def _arm_evidence_less_floor_hold(self, context: _MediaVoiceSession) -> None: ...

        def _clear_pending_turn_state(self, context: _MediaVoiceSession) -> None: ...

        def resume_listening_capture(
            self,
            context: _MediaVoiceSession,
            *,
            wake_sample: int,
            cause: str,
        ) -> None: ...

        async def _retire_prepare_retry_before_new_vad(
            self, context: _MediaVoiceSession
        ) -> None: ...

        async def _record_interrupted_timed_spans(
            self, context: _MediaVoiceSession, fence: GenerationFence
        ) -> None: ...

        async def _cancel_reply_task(
            self,
            context: _MediaVoiceSession,
            fence: GenerationFence,
            *,
            reason: str = "cancelled",
            cancel_timeout_s: float = 5.0,
            finalize_audible: bool = True,
        ) -> None: ...

        def _event_versions(
            self, context: _MediaVoiceSession, fence: GenerationFence
        ) -> tuple[int, int]: ...

        def _schedule_aigc_round_closing(
            self, context: _MediaVoiceSession, *, close_reason: str
        ) -> None: ...

        async def _emit_cancel_generation(
            self,
            context: _MediaVoiceSession,
            cancelled: GenerationFence,
            *,
            heard_fence: GenerationFence,
            source_event_id: str,
            payload: dict[str, Any],
            playback_flush_required: bool | None = None,
        ) -> bool: ...

        def _sync_owner_silence_phase(self, context: _MediaVoiceSession, phase: str) -> None: ...

        def _arm_max_user_speech_watchdog(self, context: _MediaVoiceSession) -> None: ...

        def _cancel_max_user_speech_watchdog(self, context: _MediaVoiceSession) -> None: ...

        def _admit_owner_silence_vad(
            self, context: _MediaVoiceSession, start_sample: int
        ) -> None: ...

        @staticmethod
        def _reply_in_flight(context: _MediaVoiceSession) -> bool: ...

        @staticmethod
        def _pending_turn_has_text_evidence(context: _MediaVoiceSession) -> bool: ...

        @staticmethod
        def _asr_covers_endpoint(
            context: _MediaVoiceSession, result_end_sample: int | None, endpoint_sample: int
        ) -> bool: ...

    def _admit_vad_start(self, context: _MediaVoiceSession, segment: SpeechSegment) -> bool:
        """Open accepted speech synchronously, before projection can yield."""

        if context.listening_capture_hold:
            return False
        if _vad_precedes_pending_turn(segment, context):
            return False
        for kind, endpoint in (
            ("clock-fact", context.pending.clock_fact_endpoint_pinned),
            ("conversation-close", context.pending.conversation_close_endpoint_pinned),
            ("live-query", context.pending.live_query_endpoint_pinned),
        ):
            if endpoint is not None:
                logger.info(
                    "media vad_start ignored after %s pin session=%s "
                    "pinned_endpoint=%s vad_start=%s",
                    kind,
                    context.identity.session_id,
                    endpoint,
                    segment.capture_start_sample,
                )
                return False
        if (
            context.pending.live_query_forced_authoritative
            and context.pending.live_query_forced_text
        ):
            logger.info(
                "media vad_start ignored after live-query forced recovery "
                "session=%s endpoint=%s vad_start=%s text_len=%s",
                context.identity.session_id,
                context.pending.turn_endpoint_sample,
                segment.capture_start_sample,
                len(context.pending.live_query_forced_text),
            )
            return False
        pending_endpoint = context.pending.turn_endpoint_sample
        if pending_endpoint is not None and segment.capture_start_sample >= pending_endpoint:
            pause_s = (segment.capture_start_sample - pending_endpoint) / 16_000
            previous_pause = context.observed_within_turn_pause_s
            context.observed_within_turn_pause_s = (
                pause_s if previous_pause is None else previous_pause * 0.7 + pause_s * 0.3
            )
        if context.pending.turn_start_sample is None:
            # One accepted start opens the speaker fence. Resumed VAD keeps
            # that fence, including turns whose range was first created by ASR.
            voice_decision = context.runtime.on_user_voice_started()
            if voice_decision is PlaybackInputDecision.IGNORE:
                return False
            open_turn_verdict_scope(context.pending, context.runtime)
            context.pending.turn_input_fence = context.runtime.fence
        if pending_endpoint is not None and segment.capture_start_sample >= pending_endpoint:
            self._arm_reopen_evidence_window(context, pending_endpoint)
        task = context.turn_endpoint_task
        if task is not None and not task.done():
            task.cancel()
        if context.pending.turn_endpoint_timeout_handle is not None:
            context.pending.turn_endpoint_timeout_handle.cancel()
            context.pending.turn_endpoint_timeout_handle = None
        context.pending.turn_endpoint_sample = None
        context.pending.turn_retire_sample = None
        context.pending.turn_endpoint_grace_deadline = None
        context.pending.turn_endpoint_tail_deadline = None
        context.pending.final_vad_endpoint_pinned = None
        if context.pending.evidence_less_hold_since is not None:
            # Resumed VAD resets the tail timeout above, but may only nudge,
            # never lift, the cap on output waiting behind an empty turn.
            self._arm_evidence_less_floor_hold(context)
        turn_start_sample = min(
            segment.capture_start_sample,
            context.pending.turn_start_sample
            if context.pending.turn_start_sample is not None
            else segment.capture_start_sample,
        )
        context.pending.turn_start_sample = turn_start_sample
        note_vad_start = getattr(context.provider, "note_vad_start", None)
        if callable(note_vad_start):
            note_vad_start(context.identity, turn_start_sample)
        self._admit_owner_silence_vad(context, segment.capture_start_sample)
        logger.info(
            "media vad start admitted session=%s stream_epoch=%s sample=%s "
            "silence_remaining_s=%s grace_active=%s watchdog_armed=%s vad_revision=%s",
            context.identity.session_id,
            context.stream_epoch,
            segment.capture_start_sample,
            context.owner_silence_remaining_s,
            context.owner_silence_grace_deadline is not None,
            context.pending.max_user_speech_task is not None,
            context.owner_silence_activity_revision,
        )
        context.ingress.denoiser.mark_utterance_start()
        return True

    def _arm_reopen_evidence_window(
        self, context: _MediaVoiceSession, endpoint_sample: int
    ) -> None:
        """Bound how long speech without any text may hold an answered turn open.

        A vad.start after a text-covered endpoint reopens the turn, and every
        later one does again, so steady background sound defers the reply
        indefinitely. The window starts at the first such reopen and is never
        extended by later ones: if the new speech has produced no text of its
        own when it closes, the turn commits at the text-covered endpoint.
        """

        if context.pending.reopen_evidence_handle is not None:
            return
        if context.identity.client_type != "device":
            return
        has_text = self._pending_turn_has_text_evidence(context)
        covered = self._asr_covers_endpoint(
            context, context.pending.turn_end_sample, endpoint_sample
        )
        reply_in_flight = self._reply_in_flight(context)
        if not has_text or not covered or reply_in_flight:
            partial = context.pending.pending_partial
            provisional = context.projection.provisional
            reason = (
                "no_text"
                if not has_text
                else "endpoint_uncovered"
                if not covered
                else "reply_in_flight"
            )
            logger.info(
                "media reopen evidence window skipped session=%s stream_epoch=%s "
                "endpoint=%s reason=%s turn_start=%s turn_end=%s "
                "partial_end=%s partial_text_len=%s provisional_end=%s "
                "provisional_text_len=%s finalized_watermark=%s",
                context.identity.session_id,
                context.stream_epoch,
                endpoint_sample,
                reason,
                context.pending.turn_start_sample,
                context.pending.turn_end_sample,
                partial.capture_end_sample if partial is not None else None,
                len(partial.text.strip()) if partial is not None else 0,
                provisional.capture_end_sample if provisional is not None else None,
                len(provisional.text.strip()) if provisional is not None else 0,
                context.ingress.last_finalized_audio_watermark,
            )
            return
        context.pending.reopen_evidence_endpoint = endpoint_sample
        context.pending.reopen_evidence_turn_end = context.pending.turn_end_sample
        context.pending.reopen_evidence_turn_start = context.pending.turn_start_sample
        context.pending.reopen_evidence_handle = asyncio.get_running_loop().call_later(
            _REOPEN_EVIDENCE_WINDOW_S,
            self._expire_reopen_evidence_window,
            context.identity.session_id,
            context.stream_epoch,
            endpoint_sample,
        )
        partial = context.pending.pending_partial
        provisional = context.projection.provisional
        logger.info(
            "media reopen evidence window armed session=%s stream_epoch=%s "
            "endpoint=%s turn_start=%s turn_end=%s partial_end=%s "
            "partial_text_len=%s provisional_end=%s provisional_text_len=%s "
            "window_s=%.1f",
            context.identity.session_id,
            context.stream_epoch,
            endpoint_sample,
            context.pending.turn_start_sample,
            context.pending.turn_end_sample,
            partial.capture_end_sample if partial is not None else None,
            len(partial.text.strip()) if partial is not None else 0,
            provisional.capture_end_sample if provisional is not None else None,
            len(provisional.text.strip()) if provisional is not None else 0,
            _REOPEN_EVIDENCE_WINDOW_S,
        )

    def _expire_reopen_evidence_window(
        self, session_id: str, stream_epoch: int, endpoint_sample: int
    ) -> None:
        context = self._sessions.get(session_id)
        if context is None or context.pending.reopen_evidence_endpoint != endpoint_sample:
            return
        turn_end_at_reopen = context.pending.reopen_evidence_turn_end
        turn_start_at_reopen = context.pending.reopen_evidence_turn_start
        context.pending.reopen_evidence_handle = None
        context.pending.reopen_evidence_endpoint = None
        context.pending.reopen_evidence_turn_end = None
        context.pending.reopen_evidence_turn_start = None
        partial = context.pending.pending_partial
        turn_end_advanced = (context.pending.turn_end_sample or 0) > (turn_end_at_reopen or 0)
        partial_after_endpoint = bool(
            partial is not None
            and partial.text.strip()
            and partial.capture_end_sample > endpoint_sample
        )
        reason = (
            "session_closed"
            if context.closed
            else "standby_requested"
            if context.standby_requested
            else "stream_epoch_changed"
            if context.stream_epoch != stream_epoch
            # The same logical turn: a newer turn must never commit at this
            # older endpoint.
            else "turn_changed"
            if context.pending.turn_start_sample is None
            or context.pending.turn_start_sample != turn_start_at_reopen
            else "turn_end_advanced"
            if turn_end_advanced
            else "partial_after_endpoint"
            if partial_after_endpoint
            else "reply_in_flight"
            if self._reply_in_flight(context)
            else None
        )
        if reason is not None:
            logger.info(
                "media reopen evidence window held session=%s stream_epoch=%s "
                "endpoint=%s reason=%s turn_start=%s expected_turn_start=%s "
                "turn_end=%s expected_turn_end=%s partial_end=%s "
                "partial_text_len=%s",
                session_id,
                context.stream_epoch,
                endpoint_sample,
                reason,
                context.pending.turn_start_sample,
                turn_start_at_reopen,
                context.pending.turn_end_sample,
                turn_end_at_reopen,
                partial.capture_end_sample if partial is not None else None,
                len(partial.text.strip()) if partial is not None else 0,
            )
            return
        # Back to the text-covered endpoint: a VAD end inside the noise would
        # never be covered by ASR, so committing there would stall again.
        if context.pending.turn_endpoint_timeout_handle is not None:
            context.pending.turn_endpoint_timeout_handle.cancel()
            context.pending.turn_endpoint_timeout_handle = None
        context.pending.turn_endpoint_sample = endpoint_sample
        context.pending.child_speech_ended_mono = time.monotonic()
        context.pending.turn_retire_sample = max(
            context.pending.turn_retire_sample or 0, endpoint_sample
        )
        context.pending.turn_endpoint_grace_deadline = time.monotonic()
        context.pending.turn_endpoint_tail_deadline = None
        self._cancel_max_user_speech_watchdog(context)
        logger.info(
            "media reopened turn committing without new text session=%s "
            "stream_epoch=%s endpoint=%s reason=no_new_text window_s=%.1f",
            session_id,
            context.stream_epoch,
            endpoint_sample,
            _REOPEN_EVIDENCE_WINDOW_S,
        )
        self._schedule_turn_commit(context)

    async def on_audio_frame(
        self,
        session: MediaBridgeSession,
        frame: AudioFrame,
    ) -> None:
        # The transport can finish a CLOSED projection before an in-flight
        # callback unwinds.  Reject at this seam before open_session so a
        # late frame cannot resurrect a registry/runtime context.  The
        # speaking watchdog revokes only the uplink, so a stalled reply still
        # gets its CANCEL and CLOSED on the downlink.
        if not session.accepts_uplink():
            return
        current = self._sessions.get(session.identity.session_id)
        if current is not None and (current.closed or current.standby_requested):
            return
        context = await self.open_session(session.identity)
        if context.closed or context.standby_requested or not session.accepts_uplink():
            return
        if _UPLINK_PCM_TRACE:
            _trace_uplink_pcm(session.identity.session_id, frame)
        await self._audio_ingress.accept(context, frame)

    async def on_speech_segment(
        self,
        session: MediaBridgeSession,
        segment: SpeechSegment,
        detected_monotonic_ms: int = 0,
    ) -> None:
        if not session.accepts_uplink():
            return
        current = self._sessions.get(session.identity.session_id)
        if current is not None and (current.closed or current.standby_requested):
            return
        context = await self.open_session(session.identity)
        if context.closed or context.standby_requested or not session.accepts_uplink():
            return
        # Only a tap (``listening.resume``) reopens a held capture; VAD edges
        # are room noise once the microphone is closed.
        if segment.kind is SegmentKind.VAD and context.listening_capture_hold:
            logger.info(
                "media vad ignored during listening capture hold session=%s sample=%s final=%s",
                context.identity.session_id,
                segment.capture_start_sample,
                segment.final,
            )
            return
        if _is_spurious_connect_vad(segment, context):
            logger.info(
                "media empty vad ignored session=%s sample=%s rms=%s final=%s pending_wake_ack=%s",
                context.identity.session_id,
                segment.capture_start_sample,
                segment.near_end_rms,
                segment.final,
                context.device_wake_ack_pending,
            )
            return
        if _vad_precedes_pending_turn(segment, context):
            logger.info(
                "media vad ignored before pending turn boundary session=%s "
                "stream_epoch=%s sample=%s floor=%s wake=%s final=%s",
                context.identity.session_id,
                segment.stream_epoch,
                segment.capture_start_sample,
                context.pending.pending_turn_onset_floor,
                context.listening_capture_resume_sample,
                segment.final,
            )
            return
        if not context.runtime.ingest_media_speech_segment(segment):
            return

        if segment.kind is SegmentKind.VAD and not segment.final:
            # Only an accepted range-stamped VAD may supersede a retrying turn.
            # A replayed/stale start is observational noise and must not discard
            # the still-authoritative provisional projection.
            await self._retire_prepare_retry_before_new_vad(context)
        if (
            context.closed
            or context.standby_requested
            or not session.accepts_input()
            or context.stream_epoch != segment.stream_epoch
            or self._sessions.get(session.identity.session_id) is not context
            or _vad_precedes_pending_turn(segment, context)
            or (segment.kind is SegmentKind.VAD and context.listening_capture_hold)
        ):
            return
        if segment.kind is SegmentKind.VAD:
            if context.runtime.assistant_speaking:
                # VAD is an acoustic observation, never an interrupt by
                # itself.  Project the available evidence into the shared
                # policy and only execute its reversible duck/continue flags;
                # ASR/Router still owns semantic cancellation.
                aec_verified = all(
                    value is not None
                    for value in (
                        segment.near_end_rms,
                        segment.far_end_rms,
                        segment.residual_echo_score,
                    )
                )
                # A VAD edge that will open a new turn has no classification
                # of its own yet: the runtime still holds the previous
                # utterance's decision until ``on_user_voice_started`` resets
                # it below. Never project that stale authority onto this
                # candidate.
                turn_open = context.pending.turn_start_sample is not None
                interruption = self.interruption_policy.evaluate(
                    evidence_from_speech_segment(
                        segment,
                        active_generation_id=max(
                            1,
                            (
                                context.output.playback.current_fence or context.runtime.fence
                            ).generation_id,
                        ),
                        aec_mode=("verified" if aec_verified else "unverified"),
                        aec_verified=aec_verified,
                        speaker_class=(
                            context.runtime.current_speaker_class if turn_open else "uncertain"
                        ),
                        owner_authority_verified=(
                            turn_open
                            and context.runtime.current_speaker_class == "owner"
                            and context.runtime.current_speaker_authority_verified
                        ),
                        speaker_reason_code=(
                            context.runtime.current_speaker_reason_code
                            if turn_open
                            else "classification_pending"
                        ),
                    ),
                    speaker_profile=(
                        "child"
                        if context.runtime.mode_policy.runtime_profile is not None
                        and context.runtime.mode_policy.runtime_profile.profile.subject_category
                        == "minor"
                        else "adult"
                    ),
                    device_conversation=context.identity.client_type == "device",
                )
            else:
                interruption = None
            # Keep interruption evidence and voice admission in one synchronous
            # block: neither stale owner authority nor an expired timer can
            # cross the projection publication await below.
            vad_start_admitted = segment.final or self._admit_vad_start(context, segment)
            await self._apply_projection_segment(context, segment)
            if (
                context.closed
                or context.standby_requested
                or not session.accepts_input()
                or context.stream_epoch != segment.stream_epoch
                or self._sessions.get(session.identity.session_id) is not context
                or _vad_precedes_pending_turn(segment, context)
                or context.listening_capture_hold
            ):
                return
            if segment.final:
                received_at = time.monotonic()
                if (
                    context.pending.active_vad_stream_epoch == segment.stream_epoch
                    and context.pending.active_vad_start_sample is not None
                    and segment.capture_start_sample < context.pending.active_vad_start_sample
                ):
                    # An older endpoint must not stop the watchdog for speech
                    # admitted while this event was awaiting projection.
                    return
                if (
                    context.identity.client_type == "device"
                    and context.runtime.playback_overlap_input_blocked()
                ):
                    # Wake/playback echo must not arm ASR tail timeouts.  The
                    # board emits VAD edges once; dropping vad.end here would
                    # desynchronise the uplink for the rest of the session.
                    logger.info(
                        "media vad_end ignored during playback session=%s endpoint_sample=%s",
                        context.identity.session_id,
                        segment.voiced_end_sample or segment.capture_start_sample,
                    )
                    self._clear_pending_turn_state(context)
                    return
                if context.runtime.formal_speaker_enrollment_active:
                    self._cancel_max_user_speech_watchdog(context)
                    # Drain the PCM pump before snapshotting. Skipping this
                    # left enrollment with a few milliseconds of audio even
                    # when the user spoke a full sentence.
                    await self._audio_ingress._wait_until_idle(context)
                    context.runtime.on_user_voice_stopped()
                    await context.provider.pause_asr_for_playback(context.identity)
                    context.ingress.last_finalized_audio_watermark = max(
                        context.ingress.last_finalized_audio_watermark,
                        context.asr.last_sent_sample,
                    )
                    self._clear_pending_turn_state(context)
                    return
                voiced_end_sample = (
                    segment.voiced_end_sample
                    if segment.voiced_end_sample is not None
                    else segment.capture_start_sample
                )
                if (
                    context.pending.final_vad_endpoint_pinned is not None
                    or _vad_end_covered_by_committed_turn(segment, context, voiced_end_sample)
                ):
                    logger.info(
                        "media vad_end ignored after final-wait commit session=%s "
                        "pinned_endpoint=%s voiced_end=%s",
                        context.identity.session_id,
                        context.pending.final_vad_endpoint_pinned,
                        voiced_end_sample,
                    )
                    return
                # Keep the accepted utterance's absolute deadline across ASR
                # finalization: silence is paused and endpoint-tail timing
                # has not taken ownership yet. A hung provider must stay bounded.
                if not await self._audio_ingress.finalize_speech_segment(
                    context,
                    vad_start_sample=context.pending.turn_start_sample,
                    vad_event_sample=segment.capture_start_sample,
                    voiced_end_sample=segment.voiced_end_sample,
                    finalize_reason="vad_end",
                ):
                    return
                if (
                    context.closed
                    or context.standby_requested
                    or not session.accepts_input()
                    or context.stream_epoch != segment.stream_epoch
                    or self._sessions.get(session.identity.session_id) is not context
                    or _vad_precedes_pending_turn(segment, context)
                    or context.listening_capture_hold
                    or (
                        context.pending.active_vad_start_sample is not None
                        and segment.capture_start_sample < context.pending.active_vad_start_sample
                    )
                ):
                    # Provider finalization is another yield point: a newer
                    # utterance (or terminal/reconnected session) must not be
                    # endpointed by the old VAD when its ASR call returns.
                    return
                if context.pending.clock_fact_endpoint_pinned is not None:
                    logger.info(
                        "media vad_end ignored after clock-fact pin session=%s "
                        "pinned_endpoint=%s voiced_end=%s",
                        context.identity.session_id,
                        context.pending.clock_fact_endpoint_pinned,
                        voiced_end_sample,
                    )
                    return
                if context.pending.conversation_close_endpoint_pinned is not None:
                    logger.info(
                        "media vad_end ignored after conversation-close pin session=%s "
                        "pinned_endpoint=%s voiced_end=%s",
                        context.identity.session_id,
                        context.pending.conversation_close_endpoint_pinned,
                        voiced_end_sample,
                    )
                    return
                if context.pending.live_query_endpoint_pinned is not None:
                    logger.info(
                        "media vad_end ignored after live-query pin session=%s "
                        "pinned_endpoint=%s voiced_end=%s",
                        context.identity.session_id,
                        context.pending.live_query_endpoint_pinned,
                        voiced_end_sample,
                    )
                    return
                if context.pending.final_vad_endpoint_pinned is not None:
                    logger.info(
                        "media vad_end ignored after final-wait commit session=%s "
                        "pinned_endpoint=%s voiced_end=%s",
                        context.identity.session_id,
                        context.pending.final_vad_endpoint_pinned,
                        voiced_end_sample,
                    )
                    return
                if (
                    context.pending.live_query_forced_authoritative
                    and context.pending.live_query_forced_text
                ):
                    logger.info(
                        "media vad_end ignored after live-query forced recovery "
                        "session=%s endpoint=%s voiced_end=%s text_len=%s",
                        context.identity.session_id,
                        context.pending.turn_endpoint_sample,
                        voiced_end_sample,
                        len(context.pending.live_query_forced_text),
                    )
                    return
                segment_start = context.pending.active_vad_start_sample
                if segment.voiced_end_sample is not None and segment_start is not None:
                    context.pending.device_voiced_samples = (
                        context.pending.device_voiced_samples or 0
                    ) + max(0, segment.voiced_end_sample - segment_start)
                # This synchronous handoff follows the post-await fences and
                # pin checks. Only the current endpoint may release the speech
                # watchdog; _schedule_turn_commit below arms the existing tail.
                self._cancel_max_user_speech_watchdog(context)
                previous_endpoint = context.pending.turn_endpoint_sample
                # Late/replayed VAD finals may arrive out of callback order.
                # Never move a pending endpoint backwards, or an older tail
                # event could truncate the logical turn before ASR coverage.
                context.pending.turn_endpoint_sample = max(
                    context.pending.turn_endpoint_sample or 0,
                    voiced_end_sample,
                )
                if context.pending.turn_endpoint_sample != previous_endpoint:
                    if previous_endpoint is not None:
                        # The turn grew past its first endpoint: the sentence changed, so verdicts ask again.
                        context.runtime.begin_turn_verdicts()
                    if context.pending.turn_endpoint_timeout_handle is not None:
                        context.pending.turn_endpoint_timeout_handle.cancel()
                        context.pending.turn_endpoint_timeout_handle = None
                    if context.pending.final_vad_end_wait_handle is not None:
                        context.pending.final_vad_end_wait_handle.cancel()
                        context.pending.final_vad_end_wait_handle = None
                    context.pending.turn_endpoint_tail_deadline = None
                    context.pending.child_speech_ended_mono = speech_end_monotonic(
                        received_at=received_at,
                        event_sample=segment.capture_start_sample,
                        voiced_end_sample=segment.voiced_end_sample,
                    )
                    # Arm the grace when the VAD end arrived, not after the ASR final returns:
                    # finalization then runs inside the grace instead of before it. The grace
                    # measured from the VAD end is unchanged.
                    context.pending.turn_endpoint_grace_deadline = (
                        received_at + self._adaptive_endpoint_grace(context)
                    )
                    score = context.ingress.denoiser.speech_end_score()
                    endpoint = context.pending.turn_endpoint_sample
                    context.pending.speech_end_denoise_latch = (
                        SpeechEndDenoiseLatch(endpoint, score)
                        if score is not None and endpoint is not None
                        else None
                    )
                context.pending.turn_retire_sample = max(
                    context.pending.turn_retire_sample or 0,
                    segment.capture_start_sample,
                )
                if context.pending.turn_start_sample is None:
                    context.pending.turn_start_sample = min(
                        segment.capture_start_sample,
                        context.pending.turn_end_sample
                        if context.pending.turn_end_sample is not None
                        else segment.capture_start_sample,
                    )
                self._schedule_turn_commit(context)
            else:
                if (
                    not vad_start_admitted
                    or context.pending.active_vad_stream_epoch != segment.stream_epoch
                ):
                    return
                interaction = context.runtime.decide_interaction(
                    InteractionSnapshot(
                        event=InteractionEvent.VAD_START,
                        assistant_speaking=context.runtime.assistant_speaking,
                        has_speech_energy=True,
                        turn_phase=context.projection.phase,
                    )
                )
                if interruption is not None:
                    if (
                        interruption.cancel_generation
                        and context.projection.phase is TurnPhase.ACOUSTIC_ONLY
                    ):
                        self.metrics.inc_media_metric("voice_acoustic_only_cancel_blocked_total")
                    interaction = replace(
                        interaction,
                        reason=interruption.reason,
                        duck_output=interruption.duck_output,
                        cancel_generation=False,
                        continue_output=interruption.continue_output,
                        backchannel=interruption.backchannel,
                    )
                if interaction.duck_output and not context.runtime.floor.fixed_safety_audible:
                    context.runtime.publish_assistant_audio("duck", gain=0.0)
                context.runtime.apply_interaction_decision(interaction)
        # Sample ranges remain authoritative for media turn boundaries.
        if segment.kind is SegmentKind.KWS and segment.final:
            interruption = self.interruption_policy.evaluate(
                evidence_from_speech_segment(
                    segment,
                    active_generation_id=(
                        context.output.playback.current_fence or context.runtime.fence
                    ).generation_id,
                    device_monotonic_ms=detected_monotonic_ms or None,
                ),
                asr_text=segment.text,
                local_hard_stop=segment.hard_stop,
                device_conversation=context.identity.client_type == "device",
            )
            # A device hard-stop keyword is produced by the device's own local
            # playback flush (the button.stop path); its firmware fail-closes a
            # playback.flush for that stopped generation and reconnects
            # (2026-09-30, build 12 「停」).
            device_flushed = segment.hard_stop and context.identity.client_type == "device"
            if interruption.cancel_generation and context.runtime.floor.fixed_safety_audible:
                # The bridge refuses a hard-stop keyword's Edge generation
                # cancel before this handler runs, so this script keeps its
                # fence even though the device already flushed its own queue.
                # Ignoring the interrupt leaves both sides' state unchanged.
                logger.info(
                    "media keyword interrupt ignored during fixed safety playback session=%s",
                    context.identity.session_id,
                )
            elif interruption.cancel_generation:
                # Never subtract an Edge wall-clock timestamp from Core's
                # monotonic clock. The only trustworthy local measurement is
                # this handler's own work; end-to-end timing is fail-closed
                # until distributed tracing is available.
                _ = detected_monotonic_ms
                stop_started_ns = time.monotonic_ns()
                previous_fence = context.output.playback.current_fence or context.runtime.fence
                cancelled = (
                    session.fence
                    if not session.fence.matches(previous_fence)
                    else session.generation.cancel(previous_fence)
                )
                if cancelled is not None:
                    if (
                        not previous_fence.matches(cancelled)
                        and context.runtime.floor.interruptible
                    ):
                        await self._record_interrupted_timed_spans(context, previous_fence)
                        heard = context.output.playback.actual_heard_text(previous_fence)
                        interrupted_fence = await context.runtime.on_real_interrupt(
                            cause="media_keyword_interrupt",
                            create_user_turn=False,
                            synchronized_transcript=heard,
                            force_generation_bump=True,
                        )
                        if not interrupted_fence.matches(cancelled):
                            raise ValueError(
                                "Voice Core keyword stop generation diverged from Media Edge"
                            )
                        await context.runtime.on_media_playback_interrupted(
                            interrupted_from=previous_fence,
                            synchronized_transcript=heard,
                        )
                    accepted = await context.runtime.accept_media_generation(
                        cancelled,
                        cause="media_keyword_interrupt",
                    )
                    if accepted:
                        context.output.playback.start(cancelled)
                        context.output.provider_complete = False
                        context.output.output_complete_emitted = False
                        if should_pause_asr_for_playback(context.identity):
                            await context.provider.pause_asr_for_playback(context.identity)
                        await self._cancel_reply_task(
                            context,
                            previous_fence,
                            finalize_audible=False,
                        )
                        await self._emit_cancel_generation(
                            context,
                            cancelled,
                            heard_fence=previous_fence,
                            source_event_id="keyword_interrupt",
                            payload={"reason": "keyword_interrupt"},
                            playback_flush_required=False if device_flushed else None,
                        )
                        self.metrics.observe_voice_latency(
                            "interrupt_core_stop",
                            (time.monotonic_ns() - stop_started_ns) / 1_000_000_000,
                        )
                        self._schedule_aigc_round_closing(
                            context, close_reason="media_keyword_interrupt"
                        )
            fence = context.runtime.fence
            task_epoch, context_version = self._event_versions(context, fence)
            await self.bridge.emit_event(
                context.identity.session_id,
                "keyword.hit",
                {
                    "keyword": segment.text,
                    "confidence": segment.confidence,
                    "hard_stop": segment.hard_stop,
                    "start_sample": segment.capture_start_sample,
                    "end_sample": segment.capture_end_sample,
                },
                turn_id=fence.turn_id,
                generation_id=fence.generation_id,
                tool_epoch=fence.tool_epoch,
                task_epoch=task_epoch,
                context_version=context_version,
            )
