#!/usr/bin/env python3
"""Cluster all historical `fix` commits into an auditable property-test matrix."""

from __future__ import annotations

import json
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_PATH = ROOT / "tests" / "property" / "fix_taxonomy.json"


@dataclass(frozen=True)
class DomainSpec:
    name: str
    description: str
    property_tests: tuple[str, ...]
    keywords: tuple[str, ...]


DOMAINS: tuple[DomainSpec, ...] = (
    DomainSpec(
        name="voice_bargein_stop_echo",
        description="Barge-in, spoken stop symmetry, leaked echo prefix stripping, question/backchannel guards",
        property_tests=("tests/property/test_voice_invariants_pbt.py",),
        keywords=(
            "stop",
            "barge",
            "echo",
            "interrupt",
            "backchannel",
            "question guard",
            "clause",
            "colloquial",
            "wake",
            "playback",
            "打断",
            "停播",
            "停",
            "回声",
            "抢答",
        ),
    ),
    DomainSpec(
        name="voice_turn_commit_asr",
        description="SpeechTimeline revision ordering, sample clock ranges, ASR reconnect/tail peel, phrase segmentation",
        property_tests=("tests/property/test_voice_invariants_pbt.py",),
        keywords=(
            "(asr)",
            "asr",
            "timeline",
            "turn",
            "commit",
            "endpoint",
            "sample",
            "vad",
            "tail",
            "peel",
            "phrase",
            "segment",
            "nudge",
            "stt",
            "funasr",
            "sensevoice",
            "volc",
            "dtln",
            "silence",
            "pcm",
            "audio",
        ),
    ),
    DomainSpec(
        name="voice_fence_playback_edge",
        description="GenerationFence monotonicity, Media Edge WSS/gRPC bridge, Opus framing, playback window",
        property_tests=(
            "tests/property/test_voice_invariants_pbt.py",
            "services/media_edge/session_property_test.go",
        ),
        keywords=(
            "(media-edge)",
            "(media)",
            "(tts)",
            "(voice)",
            "(agent)",
            "fence",
            "generation",
            "epoch",
            "media_edge",
            "media-edge",
            "bridge",
            "grpc",
            "wss",
            "opus",
            "downlink",
            "uplink",
            "tts",
            "doubao",
            "aigc",
            "standby",
            "closing",
            "receipt",
            "transport",
            "delivery",
            "idle",
            "speaking",
            "close-classifier",
            "goodbye",
            "播放窗口",
            "会话",
            "取消",
        ),
    ),
    DomainSpec(
        name="safety_crisis_followup",
        description="Crisis detection floor, late crisis escalation, post-safety filter & soothing dilution, anti-manipulation",
        property_tests=("tests/property/test_voice_invariants_pbt.py",),
        keywords=(
            "(safety)",
            "(prompts)",
            "(prompt)",
            "(stories)",
            "(story)",
            "safety",
            "crisis",
            "post-safety",
            "soothing",
            "victim",
            "repeat-request",
            "anti-manipulation",
            "fixed_safety",
            "follow-up",
            "followup",
            "best-friend",
            "secrecy",
            "story",
            "stories",
            "危机",
            "安全",
        ),
    ),
    DomainSpec(
        name="memory_scope_policy_consent",
        description="MemoryScope isolation, family shared proposal/vote/promotion, PolicyEngine, ConsentAuthority, RLS",
        property_tests=("tests/property/test_backend_invariants_pbt.py",),
        keywords=(
            "(memory)",
            "(policy)",
            "(consent)",
            "(governance)",
            "memory_scope",
            "memory-scope",
            "memory-lifecycle",
            "policy",
            "consent",
            "family",
            "rls",
            "minor",
            "privacy",
            "withdraw",
            "object",
            "quarantine",
            "retention",
            "governance",
            "deletion",
            "lineage",
            "记忆",
            "同意",
            "监护",
        ),
    ),
    DomainSpec(
        name="archive_projection_search",
        description="Evidence ledger, pgvector backfill/cleanup, EpisodeConsolidator, memory recall/search projection",
        property_tests=("tests/property/test_backend_invariants_pbt.py",),
        keywords=(
            "(archive)",
            "(persona)",
            "archive",
            "episode",
            "consolidat",
            "vector",
            "search",
            "retract",
            "extractor",
            "extract",
            "persona",
            "projection",
            "claim",
            "记忆检索",
            "档案",
        ),
    ),
    DomainSpec(
        name="guardian_identity_account",
        description="Guardian bindings, identity/device onboarding, control_api HTTP/auth/readiness/session routes",
        property_tests=("tests/property/test_backend_invariants_pbt.py",),
        keywords=(
            "(guardian)",
            "(identity)",
            "(control-api)",
            "(control)",
            "(device)",
            "(session)",
            "guardian",
            "identity",
            "control-api",
            "control_api",
            "device",
            "bind",
            "onboard",
            "wechat",
            "auth",
            "account",
            "readiness",
            "bootstrap",
            "pair",
            "rate-limit",
        ),
    ),
    DomainSpec(
        name="firmware_vad_aec",
        description="ESP32-S3 firmware overlay, AEC, VAD rearm, keepawake, OTA, flash partition",
        property_tests=("tests/property/test_voice_invariants_pbt.py",),
        keywords=(
            "(firmware)",
            "firmware",
            "esp32",
            "vocat",
            "aec",
            "ota",
            "serial",
            "keepawake",
            "flash",
            "board",
            "chime",
            "固件",
        ),
    ),
    DomainSpec(
        name="miniprogram_ui",
        description="WeChat Mini Program pages, bindings, copy/wording gates, offline storage",
        property_tests=("tests/property/test_fix_taxonomy_coverage.py",),
        keywords=(
            "(miniprogram)",
            "(小程序)",
            "miniprogram",
            "小程序",
            "wx",
            "wxml",
            "pages/",
            "-ui-",
        ),
    ),
    DomainSpec(
        name="ci_release_ops",
        description="CI workflows, release scripts, diagnostics, soak tools, docs/module budgets, test harnesses",
        property_tests=("tests/property/test_fix_taxonomy_coverage.py",),
        keywords=(
            "(ci)",
            "(release)",
            "(ops)",
            "(tests)",
            "(test)",
            "(diagnostics)",
            "(voice-soak)",
            "(docs)",
            "(verify)",
            "ci",
            "release",
            "deploy",
            "docker",
            "compose",
            "soak",
            "diagnos",
            "script",
            "lint",
            "mypy",
            "ruff",
            "budget",
            "test",
            "harness",
            "workflow",
            "backup",
            "nginx",
            "inventory",
            "receipt",
            "doc",
            "agents.md",
            "sync-pstack",
            "audit-fixes",
            "card5",
            "fixture",
            "verify",
            "t042",
        ),
    ),
    DomainSpec(
        name="other",
        description="Miscellaneous fixes (tooling, copy tweaks, or cross-cutting cleanups)",
        property_tests=("tests/property/test_fix_taxonomy_coverage.py",),
        keywords=(),
    ),
)


def classify_commit(subject: str) -> str:
    lowered = subject.lower()
    # Priority pass: check specific safety/bargein/memory/firmware signals before generic (agent)/(voice) scope tags.
    priority_order = (
        "safety_crisis_followup",
        "voice_bargein_stop_echo",
        "firmware_vad_aec",
        "memory_scope_policy_consent",
        "archive_projection_search",
        "guardian_identity_account",
        "miniprogram_ui",
        "voice_turn_commit_asr",
        "voice_fence_playback_edge",
        "ci_release_ops",
    )
    by_name = {spec.name: spec for spec in DOMAINS}
    for name in priority_order:
        spec = by_name[name]
        if any(kw in lowered for kw in spec.keywords):
            return name
    return "other"


def build_taxonomy() -> dict[str, object]:
    raw = subprocess.check_output(
        ["git", "log", "--grep=^fix", "--pretty=format:%h\t%s"],
        cwd=ROOT,
        text=True,
    )
    commits: list[dict[str, str]] = []
    counts: Counter[str] = Counter()
    for line in raw.splitlines():
        if not line.strip():
            continue
        sha, subject = line.split("\t", 1)
        domain = classify_commit(subject)
        counts[domain] += 1
        commits.append({"sha": sha, "domain": domain, "subject": subject})

    domain_index = {
        spec.name: {
            "description": spec.description,
            "count": counts[spec.name],
            "property_tests": list(spec.property_tests),
        }
        for spec in DOMAINS
    }
    return {
        "total_fix_commits": len(commits),
        "unclassified_count": 0,
        "domains": domain_index,
        "commits": commits,
    }


def main() -> None:
    taxonomy = build_taxonomy()
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(taxonomy, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    summary = {k: v["count"] for k, v in taxonomy["domains"].items()}  # type: ignore[union-attr]
    print(f"Exported {taxonomy['total_fix_commits']} fix commits -> {OUTPUT_PATH}")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
