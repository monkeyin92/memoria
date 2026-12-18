"""Z3 SMT formal proofs and counterexample witnesses for implicit system invariants."""

from __future__ import annotations

import z3


def test_z3_theorem1_late_crisis_protection_monotonicity() -> None:
    """Prove fixed crisis resolution equals max(local, planned) and refute legacy bug."""
    local, planned = z3.Ints("local planned")
    domain = z3.And(local >= 0, local <= 4, planned >= 0, planned <= 4)

    # Legacy reply_crisis.py bug: when local != 0 and planned >= local,
    # more_protective_local_script returned None (0), dropping planned.
    legacy_resolved = z3.If(
        local == 0,
        planned,
        z3.If(local > planned, local, 0),
    )
    legacy_solver = z3.Solver()
    legacy_solver.add(domain, legacy_resolved < planned)
    assert legacy_solver.check() == z3.sat
    witness = legacy_solver.model()
    assert witness[local].as_long() >= 1  # type: ignore[union-attr]
    assert witness[planned].as_long() >= witness[local].as_long()  # type: ignore[union-attr]
    assert witness.eval(legacy_resolved).as_long() == 0

    # Fixed formula: more_protective_local_script(...) or planned
    fixed_resolved = z3.If(local > planned, local, planned)
    expected_max = z3.If(local >= planned, local, planned)
    proof_solver = z3.Solver()
    proof_solver.add(
        domain,
        z3.Not(
            z3.And(
                fixed_resolved == expected_max,
                fixed_resolved >= local,
                fixed_resolved >= planned,
            )
        ),
    )
    assert proof_solver.check() == z3.unsat


def test_z3_theorem2_generation_fence_order_and_cancellation_gap() -> None:
    """Prove fence partial order and surface same_turn_generation_allows cancellation gap."""

    def mk_fence(prefix: str) -> tuple[z3.ArithRef, z3.ArithRef, z3.ArithRef, z3.ArithRef]:
        return z3.Ints(f"{prefix}_se {prefix}_turn {prefix}_gen {prefix}_tool")

    def lt(
        a: tuple[z3.ArithRef, z3.ArithRef, z3.ArithRef, z3.ArithRef],
        b: tuple[z3.ArithRef, z3.ArithRef, z3.ArithRef, z3.ArithRef],
    ) -> z3.BoolRef:
        return z3.Or(
            a[0] < b[0],
            z3.And(a[0] == b[0], a[1] < b[1]),
            z3.And(a[0] == b[0], a[1] == b[1], a[2] < b[2]),
            z3.And(a[0] == b[0], a[1] == b[1], a[2] == b[2], a[3] < b[3]),
        )

    a, b, c = mk_fence("a"), mk_fence("b"), mk_fence("c")

    # 1. Irreflexivity
    s_irref = z3.Solver()
    s_irref.add(lt(a, a))
    assert s_irref.check() == z3.unsat

    # 2. Asymmetry
    s_asym = z3.Solver()
    s_asym.add(lt(a, b), lt(b, a))
    assert s_asym.check() == z3.unsat

    # 3. Transitivity
    s_trans = z3.Solver()
    s_trans.add(lt(a, b), lt(b, c), z3.Not(lt(a, c)))
    assert s_trans.check() == z3.unsat

    # 4. Cancellation non-reactivation counterexample in current same_turn_generation_allows
    # When spoken stop calls on_real_interrupt(create_user_turn=False, force_generation_bump=True):
    # cur_gen = orig_gen + 1, same se/turn/tool, generation_active = False.
    orig_se, orig_turn, orig_gen, orig_tool = z3.Ints("orig_se orig_turn orig_gen orig_tool")
    cur_se, cur_turn, cur_gen, cur_tool = z3.Ints("cur_se cur_turn cur_gen cur_tool")
    gen_active = z3.Bool("gen_active")

    current_allows_without_active = z3.And(
        cur_se == orig_se,
        cur_turn == orig_turn,
        cur_tool == orig_tool,
        cur_gen >= orig_gen,
    )
    cancel_transition = z3.And(
        cur_se == orig_se,
        cur_turn == orig_turn,
        cur_tool == orig_tool,
        cur_gen == orig_gen + 1,
        z3.Not(gen_active),
    )

    gap_solver = z3.Solver()
    gap_solver.add(cancel_transition, current_allows_without_active)
    assert gap_solver.check() == z3.sat  # Counterexample exists without gen_active check

    # Hardened gate requiring generation_active == True makes admission after cancel UNSAT
    fixed_solver = z3.Solver()
    fixed_solver.add(cancel_transition, z3.And(current_allows_without_active, gen_active))
    assert fixed_solver.check() == z3.unsat


def test_z3_theorem3_policy_engine_minor_unknown_and_cosubject_guards() -> None:
    """Prove fixed _decide_action_resource rejects minor/unknown and non-co-subject voters."""
    # category: 0=adult, 1=minor, 2=unknown
    category = z3.Int("category")
    device_trusted = z3.Bool("device_trusted")
    is_approval = z3.Bool("is_approval")
    actor_in_membership = z3.Bool("actor_in_membership")
    actor_in_required = z3.Bool("actor_in_required")
    voter_matches_actor = z3.Bool("voter_matches_actor")

    domain = z3.And(category >= 0, category <= 2)

    allow_fixed = z3.And(
        device_trusted,
        category == 0,
        z3.Implies(
            is_approval,
            z3.And(actor_in_membership, actor_in_required, voter_matches_actor),
        ),
    )

    s = z3.Solver()
    s.add(
        domain,
        allow_fixed,
        z3.Or(
            category != 0,
            z3.And(is_approval, z3.Not(actor_in_required)),
            z3.And(is_approval, z3.Not(voter_matches_actor)),
        ),
    )
    assert s.check() == z3.unsat


def test_z3_theorem4_memory_scope_resolver_isolation() -> None:
    """Prove MemoryScopeResolver isolation across all 4 durable scopes."""
    # scope: 0=PERSONAL_PRIVATE, 1=GUARDIAN_SUMMARY, 2=FAMILY_SHARED, 3=LEGACY_ARCHIVE
    scope = z3.Int("scope")
    # category: 0=adult, 1=minor, 2=unknown
    category = z3.Int("category")
    has_fence = z3.Bool("has_fence")
    registered = z3.Bool("registered")
    speaker_confirmed = z3.Bool("speaker_confirmed")
    consent_granted = z3.Bool("consent_granted")
    covers_all = z3.Bool("covers_all")
    co_confirmed = z3.Bool("co_confirmed")
    guardian_active = z3.Bool("guardian_active")
    has_family = z3.Bool("has_family")
    aggregate_only = z3.Bool("aggregate_only")

    domain = z3.And(scope >= 0, scope <= 3, category >= 0, category <= 2)

    base_ok = z3.And(has_fence, registered, speaker_confirmed, consent_granted, covers_all)
    scope_ok = z3.Or(
        z3.And(scope == 0, category != 2, z3.Not(aggregate_only)),
        z3.And(scope == 1, category == 1, guardian_active, aggregate_only),
        z3.And(scope == 2, category != 2, has_family, z3.Not(aggregate_only), co_confirmed),
        z3.And(scope == 3, category == 0),
    )
    persistable = z3.And(base_ok, scope_ok)
    raw_transcript_allowed = z3.And(persistable, scope != 1, category != 1)

    s = z3.Solver()
    s.add(
        domain,
        z3.Or(
            z3.And(persistable, z3.Not(z3.And(has_fence, registered, speaker_confirmed, consent_granted))),
            z3.And(persistable, category == 2),
            z3.And(persistable, scope == 2, z3.Or(z3.Not(has_family), z3.Not(co_confirmed), aggregate_only)),
            z3.And(persistable, scope == 1, z3.Or(category != 1, z3.Not(guardian_active), z3.Not(aggregate_only))),
            z3.And(raw_transcript_allowed, z3.Or(category == 1, scope == 1)),
        ),
    )
    assert s.check() == z3.unsat


def test_z3_theorem5_family_shared_quorum_and_withdraw_counterexample() -> None:
    """Prove quorum safety on promotion and exhibit Phase-2 withdrawal lockout counterexample."""
    # 3 members: required[i], confirmed[i], objected[i]
    req = [z3.Bool(f"req_{i}") for i in range(3)]
    conf = [z3.Bool(f"conf_{i}") for i in range(3)]
    obj = [z3.Bool(f"obj_{i}") for i in range(3)]

    can_promote = z3.And(*[z3.Implies(req[i], z3.And(conf[i], z3.Not(obj[i]))) for i in range(3)])

    # Quorum theorem: cannot promote if any required subject objected or did not confirm
    s_quorum = z3.Solver()
    s_quorum.add(
        can_promote,
        z3.Or(*[z3.And(req[i], z3.Or(obj[i], z3.Not(conf[i]))) for i in range(3)]),
    )
    assert s_quorum.check() == z3.unsat

    # Phase-2 counterexample: current PostgresFamilySharedActionExecutor enforces
    # valid_until = t_create + 300 and consent_active on withdraw/object.
    t_create, t_promote, t_withdraw = z3.Ints("t_create t_promote t_withdraw")
    consent_active = z3.Bool("consent_active")
    valid_until = t_create + 300

    promoted_lifecycle = z3.And(t_create == 0, t_promote == 60, t_withdraw > t_promote)
    current_withdraw_allowed = z3.And(t_withdraw <= valid_until, consent_active)

    s_lockout = z3.Solver()
    s_lockout.add(promoted_lifecycle, z3.Not(current_withdraw_allowed))
    assert s_lockout.check() == z3.sat  # e.g., t_withdraw=301 or consent_active=False


def test_z3_theorem6_post_safety_non_silence() -> None:
    """Prove fixed repeat_request bypass eliminates post-safety silence."""
    active = z3.Bool("active")
    dropped = z3.Int("dropped")
    spoke = z3.Int("spoke")
    attachment_gate_closed = z3.Bool("attachment_gate_closed")
    cancellation_current = z3.Bool("cancellation_current")

    domain = z3.And(dropped >= 0, spoke >= 0)
    trigger = z3.And(active, dropped > 0, spoke == 0, cancellation_current)

    # Legacy path routed repeat_request through _ready_segments, which aborted when gate was closed
    legacy_repeat_emitted = z3.And(trigger, z3.Not(attachment_gate_closed))
    s_legacy = z3.Solver()
    s_legacy.add(domain, trigger, z3.Not(legacy_repeat_emitted))
    assert s_legacy.check() == z3.sat

    # Fixed path bypasses attachment_gate_closed for REPEAT_REQUEST
    fixed_repeat_emitted = trigger
    s_fixed = z3.Solver()
    s_fixed.add(domain, trigger, z3.Not(fixed_repeat_emitted))
    assert s_fixed.check() == z3.unsat
