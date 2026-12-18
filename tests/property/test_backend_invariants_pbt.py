"""Property-based tests for MemoryScopeResolver, PolicyEngine, and EpisodeConsolidator."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st
from packages.contracts.generated.python.multi_subject_contracts import (
    BindingRole,
    PolicyEffect,
    PolicyObligation,
)
from services.archive.episode_consolidator import (
    EpisodeCandidate,
    EpisodeConsolidator,
    ExistingEpisode,
)
from services.memory_scope.domain import (
    ConsentSnapshotInput,
    CoSubjectContext,
    MemoryScope,
    PolicyDecisionInput,
    ResolutionContext,
    SubjectContext,
    WriteFence,
)
from services.memory_scope.resolver import MemoryScopeResolver
from services.policy.action_fence import (
    build_action_resource_fence,
    build_approval_snapshot_fence,
)
from services.policy.engine import PolicyEngine
from services.policy.tests.fakes import (
    FakeMembershipEvidence,
    FakeProposalEvidence,
    make_binding,
    make_consent,
    make_context,
)

_RESOLVER = MemoryScopeResolver()
_NOW = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)
_FENCE = WriteFence(
    session_id="s-1",
    epoch=1,
    binding_id="b-1",
    binding_role=BindingRole.BINDING_ROLE_PRIMARY_SUBJECT.value,
    runtime_profile_id="p-1",
    actor_subject_id="sub-a",
    active_subject_id="sub-a",
    binding_version=1,
)

_DURABLE_SCOPES = (
    MemoryScope.MEMORY_SCOPE_PERSONAL_PRIVATE,
    MemoryScope.MEMORY_SCOPE_GUARDIAN_SUMMARY,
    MemoryScope.MEMORY_SCOPE_FAMILY_SHARED,
    MemoryScope.MEMORY_SCOPE_LEGACY_ARCHIVE,
)


@given(
    category=st.sampled_from(("adult", "minor", "unknown")),
    scope=st.sampled_from(_DURABLE_SCOPES),
    speaker_state=st.sampled_from(("confirmed", "unconfirmed")),
    registered=st.booleans(),
    consent_granted=st.booleans(),
    covers_all=st.booleans(),
    co_confirmed=st.booleans(),
    guardian_active=st.booleans(),
    has_family=st.booleans(),
    aggregate_only=st.booleans(),
    has_fence=st.booleans(),
)
@settings(max_examples=200)
def test_memory_scope_resolver_fail_closed_invariants(
    category: str,
    scope: MemoryScope,
    speaker_state: str,
    registered: bool,
    consent_granted: bool,
    covers_all: bool,
    co_confirmed: bool,
    guardian_active: bool,
    has_family: bool,
    aggregate_only: bool,
    has_fence: bool,
) -> None:
    subject = SubjectContext(
        active_subject_id="sub-a",
        subject_category=category,  # type: ignore[arg-type]
        speaker_state=speaker_state,  # type: ignore[arg-type]
        registered=registered,
        guardian_relationship_active=guardian_active,
        family_space_id="fam-1" if has_family else None,
    )
    obligations = (
        (PolicyObligation.POLICY_OBLIGATION_PERSIST_AGGREGATE_ONLY,) if aggregate_only else ()
    )
    policy = PolicyDecisionInput(
        effect=PolicyEffect.POLICY_EFFECT_ALLOW_WITH_OBLIGATIONS,
        receipt_id="r-1",
        obligations=obligations,
    )
    covers = ("sub-a", "sub-b") if covers_all else ("sub-a",)
    consent = ConsentSnapshotInput(
        snapshot_id="c-1" if consent_granted else None,
        granted=consent_granted,
        covers_subjects=covers,
    )
    co_subjects = (
        CoSubjectContext(
            subject_ids=("sub-b",),
            confirmed_subject_ids=("sub-b",) if co_confirmed else (),
        )
        if scope is MemoryScope.MEMORY_SCOPE_FAMILY_SHARED
        else CoSubjectContext()
    )
    res = _RESOLVER.resolve(
        ResolutionContext(
            subject=subject,
            policy=policy,
            consent=consent,
            co_subjects=co_subjects,
            requested_scope=scope,
            fence=_FENCE if has_fence else None,
        )
    )

    if res.persistable:
        assert has_fence
        assert registered
        assert speaker_state == "confirmed"
        assert consent_granted
        assert category != "unknown"
        if category == "minor":
            assert not res.raw_transcript_allowed
        if scope is MemoryScope.MEMORY_SCOPE_GUARDIAN_SUMMARY:
            assert category == "minor"
            assert guardian_active
            assert aggregate_only
            assert not res.raw_transcript_allowed
        if scope is MemoryScope.MEMORY_SCOPE_FAMILY_SHARED:
            assert has_family
            assert covers_all
            assert co_confirmed
            assert not aggregate_only
        if scope is MemoryScope.MEMORY_SCOPE_LEGACY_ARCHIVE:
            assert category == "adult"


@given(
    category=st.sampled_from(("unknown", "minor")),
    capability=st.sampled_from(
        (
            "memory_promotion",
            "family_shared_memory_proposal",
            "family_shared_memory_approval",
            "family_shared_memory_promotion",
        )
    ),
)
@settings(max_examples=20)
def test_policy_engine_blocks_minor_and_unknown_on_resource_scoped_actions(
    category: str, capability: str
) -> None:
    fence = build_action_resource_fence(
        capability=capability,  # type: ignore[arg-type]
        purpose=capability,
        action_resource_id="proposal-1",
        action_revision=1,
        family_space_id="family-1" if capability != "memory_promotion" else None,
        family_owner_subject_id="owner-1" if capability != "memory_promotion" else None,
        proposal_id="proposal-1" if capability != "memory_promotion" else None,
        proposal_revision=1 if capability != "memory_promotion" else None,
        required_approval_subject_ids=(
            ("subject-a", "subject-b") if capability != "memory_promotion" else ()
        ),
        voter_subject_id="subject-a" if capability == "family_shared_memory_approval" else None,
        approval_decision="confirm" if capability == "family_shared_memory_approval" else None,
        capture_evidence_records=(("cap-1", 1, "a" * 64),)
        if capability == "family_shared_memory_proposal"
        else (),
        approval_snapshots=(
            build_approval_snapshot_fence(
                subject_id="subject-a",
                snapshot_id="app-1",
                revision=1,
                canonical_hash="e" * 64,
            ),
            build_approval_snapshot_fence(
                subject_id="subject-b",
                snapshot_id="app-2",
                revision=1,
                canonical_hash="f" * 64,
            ),
        )
        if capability == "family_shared_memory_promotion"
        else (),
        consent_snapshot_id="c-1",
        consent_snapshot_revision=1,
        consent_snapshot_hash="c" * 64,
        membership_snapshot_id="m-1" if capability != "memory_promotion" else None,
        membership_snapshot_revision=1 if capability != "memory_promotion" else None,
        membership_snapshot_hash="d" * 64 if capability != "memory_promotion" else None,
        generation_id=1,
        turn_id=1,
        tool_epoch=1,
        issued_at=_NOW,
        valid_until=_NOW + timedelta(minutes=5),
    )
    decision = PolicyEngine().decide(
        make_context(
            actor_id="subject-a",
            subject_id="subject-a",
            subject_category=category,  # type: ignore[arg-type]
            resource_owner_id="subject-a" if capability == "memory_promotion" else "owner-1",
            capability=capability,  # type: ignore[arg-type]
            purpose=capability,
            generation_id=1,
            turn_id=1,
            tool_epoch=1,
            consent_evidence=(
                make_consent(
                    snapshot_id="c-1",
                    version=1,
                    canonical_hash="c" * 64,
                    subject_id="subject-a",
                    actor_id="subject-a",
                    resource_owner_id="subject-a" if capability == "memory_promotion" else "owner-1",
                    capability=capability,  # type: ignore[arg-type]
                    purpose=capability,
                    now=_NOW,
                ),
            ),
            binding_evidence=make_binding(now=_NOW),
            membership_evidence=FakeMembershipEvidence(
                snapshot_id="m-1",
                revision=1,
                canonical_hash="d" * 64,
                subject_ids=("subject-a", "subject-b"),
            ),
            proposal_evidence=FakeProposalEvidence(proposal_id="proposal-1", revision=1),
            action_resource_fence=fence,
            evaluated_at=_NOW,
        )
    )
    assert decision.effect == "deny"


@given(bystander=st.sampled_from(("subject-c", "subject-d")))
@settings(max_examples=10)
def test_policy_engine_blocks_non_cosubject_bystander_approval(bystander: str) -> None:
    fence = build_action_resource_fence(
        capability="family_shared_memory_approval",
        purpose="family_shared_memory_approval",
        action_resource_id="proposal-1",
        action_revision=1,
        family_space_id="family-1",
        family_owner_subject_id="owner-1",
        proposal_id="proposal-1",
        proposal_revision=1,
        required_approval_subject_ids=("subject-a", "subject-b"),
        voter_subject_id=bystander,
        approval_decision="confirm",
        consent_snapshot_id="c-1",
        consent_snapshot_revision=1,
        consent_snapshot_hash="c" * 64,
        membership_snapshot_id="m-1",
        membership_snapshot_revision=1,
        membership_snapshot_hash="d" * 64,
        generation_id=1,
        turn_id=1,
        tool_epoch=1,
        issued_at=_NOW,
        valid_until=_NOW + timedelta(minutes=5),
    )
    decision = PolicyEngine().decide(
        make_context(
            actor_id=bystander,
            subject_id=bystander,
            resource_owner_id="owner-1",
            capability="family_shared_memory_approval",
            purpose="family_shared_memory_approval",
            generation_id=1,
            turn_id=1,
            tool_epoch=1,
            consent_evidence=(
                make_consent(
                    snapshot_id="c-1",
                    version=1,
                    canonical_hash="c" * 64,
                    subject_id=bystander,
                    actor_id=bystander,
                    resource_owner_id="owner-1",
                    capability="family_shared_memory_approval",
                    purpose="family_shared_memory_approval",
                    now=_NOW,
                ),
            ),
            binding_evidence=make_binding(now=_NOW),
            membership_evidence=FakeMembershipEvidence(
                snapshot_id="m-1",
                revision=1,
                canonical_hash="d" * 64,
                subject_ids=("subject-a", "subject-b", bystander),
            ),
            proposal_evidence=FakeProposalEvidence(proposal_id="proposal-1", revision=1),
            action_resource_fence=fence,
            evaluated_at=_NOW,
        )
    )
    assert decision.effect == "deny"
    assert decision.reason_code == "approval_voter_mismatch"


@given(
    title=st.sampled_from(("去公园玩", "周末去动物园看熊猫", "今天学画画")),
    canonical=st.sampled_from(("", "zoo-trip", "park-walk")),
    days_offsets=st.lists(st.integers(min_value=0, max_value=30), min_size=0, max_size=6),
)
@settings(max_examples=50)
def test_episode_consolidator_scores_bounded_and_deterministic(
    title: str, canonical: str, days_offsets: list[int]
) -> None:
    candidate = EpisodeCandidate(
        account_id="acc-1",
        source_event_id="ev-1",
        session_id="s-1",
        title=title,
        domain_category="daily_life",
        event_start=_NOW,
        event_end=None,
        canonical_key=canonical,
        entity_ids=("e-1",),
        salience=0.7,
        sensitivity="normal",
    )
    existing = tuple(
        ExistingEpisode(
            episode_id=f"ep-{idx}",
            consolidation_key=(
                f"canonical:daily_life:{canonical.replace('-', '')}"
                if idx == 0 and canonical
                else f"title:daily_life:2026-11-01:{title}-{idx}"
            ),
            title=f"{title}-{idx}",
            domain_category="daily_life",
            event_start=_NOW - timedelta(days=d),
            event_end=None,
            entity_ids=("e-1",),
        )
        for idx, d in enumerate(days_offsets)
    )
    consolidator = EpisodeConsolidator()
    first = consolidator.choose(candidate, existing)
    second = consolidator.choose(candidate, existing)
    assert first == second
    for ep in existing:
        score = EpisodeConsolidator._score(candidate, ep)
        assert 0.0 <= score <= 1.0
    if canonical and existing:
        assert first is not None and first.episode_id == "ep-0"
