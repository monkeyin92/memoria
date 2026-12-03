"""Production session bootstrap shared by StreamCore runtime and providers."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from services.agent.src.agent_voice_profile import (
    _apply_cached_voice_profile,
    align_tts_voice_to_policy,
)
from services.agent.src.archive_sink import ArchiveSink, ArchiveSinkConfig
from services.agent.src.asr_text_debug_log import AsrTextDebugSubjects
from services.agent.src.conversation_close_wiring import (
    install_conversation_close_semantic_resolver,
)
from services.agent.src.daily_chat import DailyChatClient, build_daily_chat_client
from services.agent.src.duplex_runtime import DuplexRuntime
from services.agent.src.generation_output_policy import frozen_companion_clone_permitted
from services.agent.src.live_lookup_wiring import install_live_lookup_semantic_resolver
from services.agent.src.mode_policy_client import (
    ModePolicyClient,
    ModePolicyClientConfig,
    RuntimeSessionTerminated,
)
from services.agent.src.observability.metrics import GLOBAL_METRICS
from services.agent.src.orchestration.handlers import (
    LanguageModelRequest,
    SpeechSynthesisHandler,
)
from services.agent.src.orchestration.speaker_verify import (
    SpeakerVerifier,
    should_enable_legacy_speaker_verifier,
)
from services.agent.src.providers.asr_failover import build_asr_session_factory
from services.agent.src.providers.fixed_safety_audio import (
    catalog_for_settings,
    wrap_fixed_safety_tts,
)
from services.agent.src.providers.funasr_stt import FunASRConfig
from services.agent.src.providers.handlers import (
    build_language_model_handler,
    build_realtime_search_resolver,
)
from services.agent.src.providers.tts_factory import (
    build_clone_tts,
    build_tts,
    close_tts,
    tts_provider_label,
    validate_seed_settings,
    wants_clone_tts,
    warm_tts,
)
from services.agent.src.reply_pipeline import ReplyPipeline
from services.agent.src.response_planner_client import (
    ResponsePlannerClient,
    ResponsePlannerClientConfig,
)
from services.agent.src.runtime_profile import VerifiedRuntimeProfile
from services.agent.src.session_recap_llm import summary_model_config_from_settings
from services.agent.src.session_recap_sink import HttpSessionRecapConfig, SessionRecapSink
from services.agent.src.tutor_session import production_system_prompt
from services.agent.src.voice_core.media_protocol import (
    DEVICE_POST_PLAYBACK_HOLDOFF_S,
    SessionIdentity,
    device_barge_in_enabled,
)
from services.agent.src.voice_core.media_session import MediaSessionResources
from services.agent.src.voice_core.provider_adapter import (
    ExistingVoiceProviderAdapter,
    ExistingVoiceProviderConfig,
)
from services.agent.src.voice_profile_client import (
    VoiceProfileClient,
    VoiceProfileClientConfig,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _SessionLanguageModel:
    pipeline: ReplyPipeline
    closeables: tuple[object, ...]
    delegation_enabled: bool = False
    closed: bool = False

    def stream(self, request: LanguageModelRequest) -> Any:
        return self.pipeline.stream(request)

    async def prepare_committed_turn(self, text: str) -> Any:
        return await self.pipeline.prepare_committed_turn(text)

    def fixed_safety_planned(self, fence: Any) -> bool:
        return self.pipeline.fixed_safety_planned(fence)

    def warm_committed_turn(self, text: str) -> None:
        self.pipeline.warm_committed_turn(text)

    def start_committed_turn_plan(self, text: str) -> None:
        self.pipeline.start_committed_turn_plan(text)

    def discard_speculative_reply(self, reason: str) -> None:
        self.pipeline.discard_speculative_reply(reason)

    @property
    def supports_delegation(self) -> bool:
        return self.delegation_enabled

    async def start_delegation(self, text: str, fence: Any) -> str | None:
        if not self.delegation_enabled:
            return None
        return await self.pipeline.resolve_media_delegation(text, fence)

    @staticmethod
    def accept_output_intent(intent: Any) -> Any:
        # MediaSession owns source execution; this seam only exposes admission.
        return intent

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        for component in self.closeables:
            close = getattr(component, "aclose", None) or getattr(component, "close", None)
            if not callable(close):
                continue
            try:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                logger.error(
                    "media Agent component shutdown failed component=%s",
                    type(component).__name__,
                    exc_info=True,
                )


@dataclass(slots=True)
class ProductionMediaSessionFactory:
    settings: Any
    llm_factory: Any
    archive_sink: ArchiveSink | None = None
    session_recap_sink: SessionRecapSink | None = None
    daily_chat_client: DailyChatClient | None = None
    # One factory per process: the failover breaker must be shared across
    # sessions, not recreated for every device connection.
    _asr_session_factory: Any = field(default=None, init=False, repr=False)

    async def __call__(self, identity: SessionIdentity) -> MediaSessionResources:
        if not identity.session_id:
            raise ValueError("production media session requires a session id")
        asr_text_debug_subjects = AsrTextDebugSubjects.from_env()
        tts = build_tts(self.settings)
        runtime: DuplexRuntime | None = None
        owned: list[object] = []
        try:
            await warm_tts(tts)
            language_model = build_language_model_handler(
                settings=self.settings,
                llm_factory=self.llm_factory,
            )
            owned.append(language_model)
            realtime_search_resolver = build_realtime_search_resolver(settings=self.settings)
            if realtime_search_resolver is not None:
                owned.append(realtime_search_resolver)
            runtime = self._new_runtime(
                identity.session_id,
                tts,
                device_id=identity.device_id or None,
                identity=identity,
            )
            live_lookup_classifier = install_live_lookup_semantic_resolver(runtime, self.settings)
            if live_lookup_classifier is not None:
                owned.append(live_lookup_classifier)
            close_intent_classifier = install_conversation_close_semantic_resolver(
                runtime,
                self.settings,
            )
            if close_intent_classifier is not None:
                owned.append(close_intent_classifier)
            mode_policy_client = await self._bind_mode_policy(runtime)
            owned.append(mode_policy_client)
            tts = await self._maybe_use_cosyvoice_clone_tts(runtime, tts)

            async def _refresh_profile() -> VerifiedRuntimeProfile | None:
                policy = await mode_policy_client.fetch(session_id=runtime.session_id)
                expected_profile_version = (
                    runtime.orchestrator.runtime_profiles.expected_device_profile_version
                )
                if expected_profile_version is not None and (
                    policy.runtime_profile_version != expected_profile_version
                ):
                    raise RuntimeError(
                        "device RuntimeProfile version changed; reconnect at a safe session boundary"
                    )
                return policy.runtime_profile

            runtime.set_runtime_profile_refresher(_refresh_profile)
            response_planner_client = self._response_planner_client()
            owned.append(response_planner_client)
            voice_profile_client = await self._bind_voice_profile(runtime, tts)
            if voice_profile_client is not None:
                owned.append(voice_profile_client)
            align_tts_voice_to_policy(
                tts,
                runtime.mode_policy,
                personal_voice_permitted=runtime.profile_permits(
                    runtime.fence, capability="voice_clone_use"
                )
                or frozen_companion_clone_permitted(runtime.mode_policy),
            )
            await self._bind_archive(runtime)
            self._configure_runtime(runtime, tts)
            await runtime.orchestrator.ready()
            warmer = getattr(language_model, "prewarm", None)
            pipeline = ReplyPipeline(
                instructions=production_system_prompt(runtime),
                runtime=runtime,
                voice_profile_client=voice_profile_client,
                response_planner_client=response_planner_client,
                realtime_search_resolver=realtime_search_resolver,
                realtime_search_model=(
                    str(
                        getattr(
                            realtime_search_resolver,
                            "model",
                            getattr(self.settings, "qwen_deep_model", "qwen-plus"),
                        )
                    )
                    if realtime_search_resolver is not None
                    else None
                ),
                language_model=language_model,
                fast_model_warmer=warmer if callable(warmer) else None,
                llm_provider=self.settings.llm_provider,
                llm_model=self.settings.llm_fast_model,
                tts_provider=tts_provider_label(self.settings),
                tts_model=self.settings.doubao_tts_resource_id,
                speculative_reply=bool(getattr(self.settings, "speculative_reply_enabled", True)),
                speculative_speech=bool(getattr(self.settings, "speculative_speech_enabled", True)),
            )
            runtime.set_response_plan_rebinder(pipeline.rebind_response_plan)
            handler = _SessionLanguageModel(
                pipeline,
                tuple(reversed(owned)),
                delegation_enabled=realtime_search_resolver is not None,
            )
            asr_config = FunASRConfig.from_env()
            if self._asr_session_factory is None:
                self._asr_session_factory = build_asr_session_factory(
                    asr_provider=self.settings.asr_provider,
                    funasr_config=asr_config,
                    metrics=GLOBAL_METRICS,
                )
            provider = ExistingVoiceProviderAdapter(
                asr_session_factory=self._asr_session_factory,
                language_model=handler,
                speech_synthesis=cast(SpeechSynthesisHandler, tts),
                config=ExistingVoiceProviderConfig(
                    sample_rate=asr_config.sample_rate,
                    output_sample_rate=int(self.settings.doubao_tts_sample_rate),
                ),
                metrics=GLOBAL_METRICS,
                owns_speech_synthesis=True,
                owns_language_model=True,
                asr_text_debug_subjects=asr_text_debug_subjects,
            )
            return MediaSessionResources(runtime=runtime, provider=provider)
        except Exception:
            if runtime is not None:
                with contextlib.suppress(Exception):
                    await runtime.close()
            close_tts = getattr(tts, "aclose", None)
            if callable(close_tts):
                with contextlib.suppress(Exception):
                    await close_tts()
            for component in reversed(owned):
                close = getattr(component, "aclose", None) or getattr(component, "close", None)
                if callable(close):
                    with contextlib.suppress(Exception):
                        result = close()
                        if asyncio.iscoroutine(result):
                            await result
            raise

    def _new_runtime(
        self,
        session_id: str,
        tts: Any,
        *,
        device_id: str | None = None,
        identity: SessionIdentity | None = None,
    ) -> DuplexRuntime:
        settings = self.settings
        device_session = identity is not None and identity.client_type == "device"
        runtime = DuplexRuntime.create(
            session_id=session_id,
            device_id=device_id,
            tts=tts,
            input_guard_enabled=True,
            barge_in_enabled=(
                device_barge_in_enabled(identity)
                if identity is not None and identity.client_type == "device"
                else True
            ),
            capture_release_holdoff_s=(
                DEVICE_POST_PLAYBACK_HOLDOFF_S if device_session else 0.0
            ),
            use_paralinguistic_tags=False,
            speaker_verifier=SpeakerVerifier(
                enabled=should_enable_legacy_speaker_verifier(settings, offline=False),
                enroll_speech_ms=settings.speaker_enroll_speech_ms,
                enroll_timeout_ms=settings.speaker_enroll_timeout_ms,
                accept_threshold=settings.speaker_accept_threshold,
                min_verify_speech_ms=settings.speaker_min_verify_speech_ms,
            ),
        )
        if identity is not None and identity.client_type == "device":
            gate = runtime.orchestrator.runtime_profiles
            gate.expected_actor_id = identity.account_id
            gate.expected_binding_id = identity.binding_id
            gate.expected_binding_version = identity.binding_version
            gate.expected_active_subject_id = identity.subject_id
            # Device authority always pins the runtime subject: an empty
            # subject_id means the signed profile must carry no subject
            # (unknown_safe), never that subject validation is skipped.
            gate.expected_subject_fence_enabled = True
            gate.expected_device_profile_version = identity.runtime_profile_version
        return runtime

    async def _bind_mode_policy(self, runtime: DuplexRuntime) -> ModePolicyClient:
        settings = self.settings
        token = settings.internal_token("interaction_policy")
        if not token:
            raise RuntimeError("production media Agent requires interaction policy authority")
        client = ModePolicyClient(
            ModePolicyClientConfig(
                endpoint=settings.interaction_policy_url,
                internal_token=token,
                timeout_s=settings.interaction_policy_timeout_s,
            )
        )
        try:
            policy = await client.fetch(session_id=runtime.session_id)
        except RuntimeSessionTerminated:
            await client.aclose()
            raise
        expected_profile_version = (
            runtime.orchestrator.runtime_profiles.expected_device_profile_version
        )
        if expected_profile_version is not None and (
            policy.runtime_profile_version != expected_profile_version
        ):
            await client.aclose()
            raise RuntimeError("device ticket RuntimeProfile version does not match authority")
        runtime.set_mode_policy(policy)
        if not policy.allows_conversation():
            await client.aclose()
            raise RuntimeError("interaction policy does not authorize the media session")
        return client

    def _response_planner_client(self) -> ResponsePlannerClient:
        settings = self.settings
        token = settings.internal_token("response_plan")
        if not token:
            raise RuntimeError("production media Agent requires response plan authority")
        return ResponsePlannerClient(
            ResponsePlannerClientConfig(
                endpoint=settings.response_plan_url,
                internal_token=token,
                timeout_s=settings.response_plan_timeout_s,
            )
        )


    async def _bind_voice_profile(
        self,
        runtime: DuplexRuntime,
        tts: Any,
    ) -> VoiceProfileClient | None:
        settings = self.settings
        token = settings.internal_token("voice_resolution")
        if not (settings.voice_profile_enabled and token):
            return None
        client = VoiceProfileClient(
            VoiceProfileClientConfig(
                endpoint=settings.voice_profile_url,
                internal_token=token,
                timeout_s=settings.voice_profile_timeout_s,
            )
        )
        runtime.set_voice_profile_refresher(lambda: client.refresh(session_id=runtime.session_id))
        await client.refresh(session_id=runtime.session_id)
        _apply_cached_voice_profile(
            tts_plugin=tts,
            client=client,
            session_id=runtime.session_id,
            mode=runtime.mode_policy.mode,
            policy=runtime.mode_policy,
        )
        return client

    async def _maybe_use_cosyvoice_clone_tts(self, runtime: DuplexRuntime, tts: Any) -> Any:
        # The mode policy that names the clone voice arrives only once the
        # runtime is bound, so the runtime synthesizer is replaced here.
        if not wants_clone_tts(runtime.mode_policy):
            return tts
        await close_tts(tts)
        clone_tts = wrap_fixed_safety_tts(build_clone_tts(), self.settings)
        runtime.tts = clone_tts
        await warm_tts(clone_tts)
        return clone_tts

    async def _bind_archive(self, runtime: DuplexRuntime) -> None:
        sink = self.archive_sink
        if sink is None:
            return

        async def publish(event: dict[str, Any]) -> None:
            await sink.publish(event)

        async def publish_owner_turn(
            event: dict[str, Any],
            pcm: bytes,
            sample_rate: int,
        ) -> None:
            await sink.publish_owner_turn(event, pcm=pcm, sample_rate=sample_rate)

        runtime.set_evidence_publisher(publish)
        runtime.set_owner_turn_publisher(publish_owner_turn)

    def _configure_runtime(self, runtime: DuplexRuntime, tts: Any) -> None:
        trace = getattr(tts, "set_trace_callback", None)
        if callable(trace):
            trace(
                lambda name, status, detail: runtime.mark_audio_event(
                    name,
                    status=status,
                    detail=detail,
                )
            )
        runtime.mark_audio_event("agent_runtime_created")

    async def aclose(self) -> None:
        if self.archive_sink is not None:
            await self.archive_sink.close()
        if self.session_recap_sink is not None:
            await self.session_recap_sink.aclose()
        if self.daily_chat_client is not None:
            await self.daily_chat_client.aclose()


def build_production_media_session_factory(settings: Any) -> ProductionMediaSessionFactory:
    """Build the deployable StreamCore session factory from the established Agent stack."""

    from services.agent.src.providers.openai_chat import OpenAIChatModel

    validate_seed_settings(settings)
    archive_sink: ArchiveSink | None = None
    if settings.archive_sink_enabled:
        token = settings.internal_token("archive_write")
        spool_key = settings.archive_spool_key.get_secret_value()
        if not token or not spool_key:
            raise RuntimeError("production media Agent requires archive credentials")
        archive_sink = ArchiveSink(
            ArchiveSinkConfig(
                endpoint=settings.archive_session_events_url,
                internal_token=token,
                spool_path=Path(settings.archive_spool_path),
                spool_key=spool_key,
                spool_max_bytes=settings.archive_spool_max_bytes,
            ),
            metrics=GLOBAL_METRICS,
        )
    session_recap_sink: SessionRecapSink | None = None
    if bool(getattr(settings, "session_recap_enabled", True)):
        token = settings.internal_token("archive_write")
        if token:
            session_recap_sink = SessionRecapSink.from_config(
                HttpSessionRecapConfig(
                    endpoint=str(getattr(
                        settings,
                        "session_recap_url",
                        "http://control-api:8000/v1/internal/child-memory/session-recap",
                    )),
                    internal_token=token,
                    timeout_s=float(
                        getattr(settings, "deepseek_summary_timeout_s", 30.0)
                    )
                    + 5.0,
                ),
                summary_model=summary_model_config_from_settings(settings),
            )
    # Load and validate the fixed-safety clips once at startup. A bad hash
    # degrades those turns to live TTS with an alert; the image gate still
    # rejects a build that shipped no clips at all.
    catalog = catalog_for_settings(settings)
    logger.info(
        "fixed safety audio catalog loaded playable=%d total=%d",
        sum(1 for template in catalog.templates if template.playable),
        len(catalog.templates),
    )
    factory = ProductionMediaSessionFactory(
        settings=settings,
        llm_factory=OpenAIChatModel,
        archive_sink=archive_sink,
        session_recap_sink=session_recap_sink,
        daily_chat_client=build_daily_chat_client(settings),
    )
    # Resolve the ASR configuration at startup so a missing backup endpoint or
    # credential fails the deploy instead of every device session.
    factory._asr_session_factory = build_asr_session_factory(
        asr_provider=settings.asr_provider,
        funasr_config=FunASRConfig.from_env(),
        metrics=GLOBAL_METRICS,
    )
    return factory


__all__ = ["ProductionMediaSessionFactory", "build_production_media_session_factory"]
