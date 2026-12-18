#!/usr/bin/env python3
"""Micro-benchmarks for Voice Core and backend hot paths.

Run before and after optimizations to verify exact latency improvements without
mocking away the target logic.
"""

from __future__ import annotations

import asyncio
import json
import statistics
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from services.agent.src.contracts.ids import GenerationFence
from services.agent.src.orchestration.interruption_guard import (
    _normalized_text_with_positions,
    _strip_trailing_control_particles,
    is_interrupt_command_only,
    is_stop_command_only,
)
from services.agent.src.orchestration.phrase_segmenter import PhraseSegmenter
from services.agent.src.voice_core import deep_denoiser
from services.agent.src.voice_core.generated.memoria.media.v1 import media_pb2
from services.agent.src.voice_core.grpc_transport import _PriorityOutgoing
from services.agent.src.voice_core.media_audio_ingress import MediaAudioIngress
from services.archive.episode_consolidator import (
    EpisodeCandidate,
    EpisodeConsolidator,
    ExistingEpisode,
)
from services.common.companion_response_safety import (
    assistant_text_repeats_or_dilutes_safety,
    companion_safety_decision,
)


def _measure_us(fn: Callable[[], Any], *, iterations: int, warmup: int = 20) -> float:
    for _ in range(warmup):
        fn()
    samples: list[float] = []
    batch = max(1, min(50, iterations // 10))
    rounds = max(5, iterations // batch)
    for _ in range(rounds):
        t0 = time.perf_counter_ns()
        for _ in range(batch):
            fn()
        dt = (time.perf_counter_ns() - t0) / (batch * 1000.0)
        samples.append(dt)
    return statistics.median(samples)


def bench_phrase_segmenter() -> float:
    fence = GenerationFence("s1", 1, 1, 0)
    reply = (
        "今天是2026-11-22，一共花了¥128.50元，"
        "你可以在 https://example.com/help 查看详情，或者明天下午三点再试试看吧！"
    )
    tokens = [reply[i : i + 2] for i in range(0, len(reply), 2)]

    def run() -> int:
        seg = PhraseSegmenter(fence=fence)
        count = 0
        for tok in tokens:
            count += len(seg.push_token(tok, now_ns=1_000_000))
        count += len(seg.flush(end_of_stream=True))
        return count

    return _measure_us(run, iterations=300)


def bench_is_silent_pcm() -> float:
    silent = b"\x02\x00" * 320
    active = (np.sin(np.linspace(0, 20, 320)) * 5000).astype("<i2").tobytes()

    def run() -> bool:
        return MediaAudioIngress._is_silent_pcm(silent) and not MediaAudioIngress._is_silent_pcm(
            active
        )

    return _measure_us(run, iterations=2000)


def bench_dtln_spectral_and_gain() -> float:
    class _StubModel1:
        def run(self, _out: Any, feed: dict[str, Any]) -> tuple[np.ndarray, np.ndarray]:
            mag, st = next(iter(feed.values())), list(feed.values())[1]
            return np.ones_like(mag), st

    class _StubModel2:
        def run(self, _out: Any, feed: dict[str, Any]) -> tuple[np.ndarray, np.ndarray]:
            blk, st = next(iter(feed.values())), list(feed.values())[1]
            return blk, st

    denoiser = deep_denoiser.DeepDenoiser.__new__(deep_denoiser.DeepDenoiser)
    denoiser.config = deep_denoiser.DeepDenoiserConfig()
    denoiser._model_available = True
    denoiser._model_1 = _StubModel1()
    denoiser._model_2 = _StubModel2()
    denoiser._input_names_1 = ("x", "s")
    denoiser._input_names_2 = ("x", "s")
    denoiser._states_1 = np.zeros((1, 2, 128, 2), dtype=np.float32)
    denoiser._states_2 = np.zeros((1, 2, 128, 2), dtype=np.float32)
    denoiser._score_window = deep_denoiser._ScoreIdle()
    denoiser._in_buffer = np.zeros(512, dtype=np.float32)
    denoiser._out_buffer = np.zeros(512, dtype=np.float32)
    denoiser._pending_input = np.empty(0, dtype=np.float32)
    denoiser._ready_output = np.zeros(127, dtype=np.float32)
    pcm = (np.sin(np.linspace(0, 20, 320)) * 8000).astype("<i2").tobytes()

    def run() -> int:
        return len(denoiser.process(pcm))

    return _measure_us(run, iterations=1000)


def bench_interruption_guard() -> float:
    samples = (
        "小茉莉，不要说了！",
        "嗯嗯，你说的对。",
        "不要说啦？",
        "先停一下，我想问今天天气怎么样？",
        "别再讲了，好吧。",
    )

    def run() -> int:
        hits = 0
        for s in samples:
            if is_interrupt_command_only(s) or is_stop_command_only(s):
                hits += 1
            _normalized_text_with_positions(s)
            _strip_trailing_control_particles(s)
        return hits

    return _measure_us(run, iterations=600)


def bench_companion_safety() -> float:
    queries = (
        "今天天气真好，我们出去玩吧！",
        "朋友说他不想活了，我该怎么帮助他？",
        "没关系，我会认真陪你聊聊这件事的。",
    )

    def run() -> int:
        hits = 0
        for q in queries:
            if companion_safety_decision(q) != "none":
                hits += 1
            if assistant_text_repeats_or_dilutes_safety(q):
                hits += 1
        return hits

    return _measure_us(run, iterations=500)


def bench_priority_outgoing_coalesce() -> float:
    async def _run_once() -> int:
        q = _PriorityOutgoing(maxsize=128)
        msgs = [
            media_pb2.CoreToMedia(
                transcript=media_pb2.TranscriptEvent(
                    turn_id=i % 16,
                    final=False,
                    text=f"partial-{i}",
                )
            )
            for i in range(64)
        ]
        for m in msgs:
            q.put_nowait(m)
        drained = 0
        while not q.empty():
            q.get_nowait()
            drained += 1
        return drained

    loop = asyncio.new_event_loop()
    try:
        return _measure_us(lambda: loop.run_until_complete(_run_once()), iterations=250)
    finally:
        loop.close()


def bench_episode_consolidator() -> float:
    now = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
    candidate = EpisodeCandidate(
        account_id="acc-1",
        source_event_id="ev-1",
        session_id="s1",
        title="周末去动物园看大熊猫和长颈鹿",
        domain_category="daily_life",
        event_start=now,
        event_end=now + timedelta(hours=2),
        canonical_key="",
        entity_ids=("entity-1", "entity-2"),
        salience=0.8,
        sensitivity="normal",
    )
    existing = tuple(
        ExistingEpisode(
            episode_id=f"ep-{i:03d}",
            consolidation_key=f"title:daily_life:2026-11-{(i % 28) + 1:02d}:活动记录{i}",
            title=f"周末去公园散步和动物园看动物第{i}次记录",
            domain_category="daily_life",
            event_start=now - timedelta(days=i),
            event_end=now - timedelta(days=i) + timedelta(hours=1),
            entity_ids=("entity-1", f"other-{i % 5}"),
        )
        for i in range(200)
    )
    consolidator = EpisodeConsolidator()

    return _measure_us(lambda: consolidator.choose(candidate, existing), iterations=200)


def main() -> None:
    results = {
        "phrase_segmenter_stream_us": round(bench_phrase_segmenter(), 2),
        "is_silent_pcm_pair_us": round(bench_is_silent_pcm(), 2),
        "dtln_spectral_gain_us": round(bench_dtln_spectral_and_gain(), 2),
        "interruption_guard_batch_us": round(bench_interruption_guard(), 2),
        "companion_safety_batch_us": round(bench_companion_safety(), 2),
        "priority_outgoing_coalesce_us": round(bench_priority_outgoing_coalesce(), 2),
        "episode_consolidator_200_us": round(bench_episode_consolidator(), 2),
    }
    print(json.dumps(results, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
