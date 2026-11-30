"""Integration tests: inference-routing gate wired into Orchestrator.dispatchable."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.control_plane import Orchestrator
from app.inference_routing import EnforcerConfig, InferenceRoutingEnforcer, REPO_ROOT
from app.launcher import LaunchAttestation, LaunchResult, RuntimeAdapter
from app.models import TaskContract, Verification
from app.specialist_routing import CapabilityIndex, RoutingBlocked


def _enforcer(tmp_path: Path, mode: str) -> InferenceRoutingEnforcer:
    cfg = EnforcerConfig(
        mode=mode,
        fail_closed=True,
        policy_path=REPO_ROOT / "platform/inference-routing.yaml",
        reconciliation_path=REPO_ROOT / "platform/runtime-reconciliation.yaml",
        models_path=REPO_ROOT / "shared/models.yaml",
        aliases_path=REPO_ROOT / "shared/model-aliases.yaml",
        provider_policy_path=REPO_ROOT / "shared/provider-policies.yaml",
        risk_tiers_path=REPO_ROOT / "platform/risk-tiers.yaml",
        decision_log_path=tmp_path / "routing-decisions.jsonl",
        reload_seconds=60,
        allowlist=(),
        emergency_disable=False,
    )
    return InferenceRoutingEnforcer(cfg)


def _propose(orch: Orchestrator, **overrides) -> TaskContract:
    base = dict(
        title="integration probe",
        intent="probe routing gate",
        assignee_profile="noesis-signal",
        required_capability="deep_research",
        acceptance_criteria=["probe complete"],
        verification=Verification(method="probe"),
        idempotency_key="probe-1",
        risk_tier="r0",
        labels=["research"],
    )
    base.update(overrides)
    return orch.propose(**base)


def _override_signal(orch: Orchestrator) -> None:
    """Model a reconciled aligned profile so the gate isolates routing policy."""
    orch.inference_enforcer.set_profile_overrides(
        "noesis-signal",
        {
            "observed_runtime": {
                "source": "policy_fixture",
                "provider_lane": "KIMI_CODE",
                "model_alias_or_id": "kimi-k2.7-code",
                "evidence": "integration-test fixture",
            },
            "repo_declared": {
                "provider_lane": "KIMI_CODE",
                "model_alias_or_id": "kimi-k2.7-code",
                "evidence": "integration-test fixture",
            },
            "resolution": {
                "state": "aligned",
                "rationale": "integration fixture",
                "required_gates": [],
            },
        },
    )


class TestRoutingGateInDispatchable:
    def test_enforce_mode_blocks_dispatch_for_blocked_profile(self, tmp_path):
        orch = Orchestrator(tmp_path / "ledger.jsonl", inference_enforcer=_enforcer(tmp_path, "enforce"))
        task = _propose(orch)
        orch.enqueue(task.task_id)
        decision = orch.dispatchable(task.task_id)
        assert decision.allowed is False
        assert "inference routing denied" in decision.reason
        orch.inference_enforcer.clear_profile_overrides()

    def test_enforce_mode_allows_reconciled_baseline_route(self, tmp_path):
        orch = Orchestrator(tmp_path / "ledger.jsonl", inference_enforcer=_enforcer(tmp_path, "enforce"))
        _override_signal(orch)
        task = _propose(orch)
        orch.enqueue(task.task_id)
        decision = orch.dispatchable(task.task_id)
        assert decision.allowed is True
        orch.inference_enforcer.clear_profile_overrides()

    def test_observe_mode_preserves_dispatch_but_records_decision(self, tmp_path):
        enforcer = _enforcer(tmp_path, "observe")
        orch = Orchestrator(tmp_path / "ledger.jsonl", inference_enforcer=enforcer)
        # Blocked profile would be denied under enforce; observe must not block.
        task = _propose(orch)
        orch.enqueue(task.task_id)
        decision = orch.dispatchable(task.task_id)
        assert decision.allowed is True
        log = tmp_path / "routing-decisions.jsonl"
        assert log.exists()
        assert "observe_deny" in log.read_text()
        orch.inference_enforcer.clear_profile_overrides()

    def test_no_enforcer_preserves_existing_dispatch_semantics(self, tmp_path):
        orch = Orchestrator(tmp_path / "ledger.jsonl")
        task = _propose(orch)
        orch.enqueue(task.task_id)
        decision = orch.dispatchable(task.task_id)
        assert decision.allowed is True

    def test_enforce_denies_secret_data_before_dispatch(self, tmp_path):
        orch = Orchestrator(tmp_path / "ledger.jsonl", inference_enforcer=_enforcer(tmp_path, "enforce"))
        _override_signal(orch)
        task = _propose(orch)
        orch.enqueue(task.task_id)
        orch._inference_routing_context[str(task.task_id)] = {
            "data_classification": "secret",
        }
        decision = orch.dispatchable(task.task_id)
        assert decision.allowed is False
        assert "data_classification_denied" in decision.reason
        orch.inference_enforcer.clear_profile_overrides()


# ---------------------------------------------------------------------------
# Gate-probe regression tests
#
# These tests capture the defects recorded in
# ``workspace/orchestrator/jev-decision-layer/ORCHESTRATOR-GATE-PROBES.md``.
# G1 (missing enforcer) and G4 (epoch freshness) were repaired and unmarked
# first. The G2/G3 enforcement (observe-mode non-authorization; resolved
# lane/model binding to the approved pair) landed in 27225b4, but these two
# regressions predated the G4 epoch-required gate and died with
# ``epoch_required`` before ever reaching the enforcer branch — leaving the
# enforcement code unexercised and the suite carrying permanent xfails.
# The 2026-11-21 repair carries ``expected_epoch`` on each bounded launch so
# the gate reaches the enforcer branch, adds the adjacent mode / mismatch /
# malformed-decision coverage below, and converts the remaining
# known-defect xfails into ordinary passing regression tests. Active
# probabilistic recommendation must remain disabled until the gate-probes
# document disposes otherwise.
# ---------------------------------------------------------------------------


class _BoundedAdapter:
    """Test-only runtime adapter that forces the bounded, approved-pair path."""

    requires_approved_pair = True

    def __init__(self) -> None:
        self.launched: list[dict[str, object]] = []
        self._installed = {
            "noesis-signal",
            "noesis-forge",
            "noesis-sentinel",
            "noesis-skeptic",
            "noesis-cartographer",
            "noesis-steward",
        }

    def profile_installed(self, profile_id: str) -> bool:
        return profile_id in self._installed

    def launch(self, **kwargs: object) -> LaunchResult:
        self.launched.append(dict(kwargs))
        return LaunchResult(
            ok=True,
            requested_profile=str(kwargs["profile_id"]),
            loaded_profile=str(kwargs["profile_id"]),
            command=["hermes", "-p", str(kwargs["profile_id"]), "noop"],
            attestation=LaunchAttestation(
                requested_profile=str(kwargs["profile_id"]),
                loaded_profile=str(kwargs["profile_id"]),
                runtime="hermes-test",
                profile_path=f"/tmp/{kwargs['profile_id']}",
                manifest_sha256="0" * 64,
            ),
            provider=str(kwargs.get("provider")),
            model=str(kwargs.get("model")),
        )


def _bounded_orch(tmp_path: Path, *, enforcer) -> Orchestrator:
    adapter = _BoundedAdapter()
    index = CapabilityIndex.from_repo(adapter=adapter)
    orch = Orchestrator(
        tmp_path / "tasks.jsonl",
        capability_index=index,
        runtime_adapter=adapter,
        inference_enforcer=enforcer,
    )
    orch._test_adapter = adapter
    return orch


def test_gate_regression_missing_enforcer_fails_closed(tmp_path: Path) -> None:
    """A bounded, non-dry-run launch must block when the enforcer is None.

    Today, ``control_plane._assert_spawn_gates`` skips the enforcer
    branch when ``self.inference_enforcer is None`` (``control_plane.py``
    line 479 ``if bounded and self.inference_enforcer is not None``). The
    bounded adapter therefore launches even when policy cannot be
    evaluated. The repair must raise ``RoutingBlocked`` with a typed
    reason such as ``enforcer_unavailable``.
    """
    orch = _bounded_orch(tmp_path, enforcer=None)
    with pytest.raises(RoutingBlocked) as exc:
        orch.route_and_launch(
            title="missing enforcer probe",
            intent="Research sources and produce a cited brief",
            acceptance_criteria=["probe complete"],
            verification=Verification(method="probe"),
            idempotency_key="gate-regression:missing-enforcer",
            approved_provider="KIMI_CODE",
            approved_model="kimi-k2.7-code",
            dry_run=False,
        )
    assert exc.value.code in {"enforcer_unavailable", "inference_denied"}


def test_gate_regression_observe_deny_does_not_authorize(tmp_path: Path) -> None:
    """An observe-mode deny decision must NOT authorize a non-dry-run launch.

    Today, ``_assert_spawn_gates`` checks only ``decision.allowed``; the
    enforcer returns ``allowed=True`` for observe_deny decisions to keep
    dispatch flowing, so the launch passes. The repair must require an
    enforcing-mode ``allow`` decision for a bounded non-dry-run launch.
    """
    enforcer = _enforcer(tmp_path, "observe")
    orch = _bounded_orch(tmp_path, enforcer=enforcer)
    with pytest.raises(RoutingBlocked) as exc:
        orch.route_and_launch(
            title="observe-deny probe",
            intent="Research sources and produce a cited brief",
            acceptance_criteria=["probe complete"],
            verification=Verification(method="probe"),
            idempotency_key="gate-regression:observe-deny",
            approved_provider="KIMI_CODE",
            approved_model="kimi-k2.7-code",
            dry_run=False,
            expected_epoch=0,
        )
    assert exc.value.code in {
        "observe_mode_not_authorizing",
        "inference_not_enforcing",
        "inference_denied",
    }


def test_gate_regression_resolved_pair_must_match(tmp_path: Path) -> None:
    """Policy-resolved lane/model must equal the approved launcher pair.

    ``_assert_spawn_gates`` binds ``decision.resolved_lane`` /
    ``decision.resolved_model`` to the approved pair and raises
    ``RoutingBlocked('unapproved_pair', ...)`` on mismatch. The repo
    policy admits only the ``KIMI_CODE`` lane, so a real-enforcer allow
    resolving a different lane is not constructible (unapproved lanes
    deny before resolution); the regression therefore injects the
    decision the gate consumes through the real bounded
    ``route_and_launch`` path (the launcher is already a test double).
    """
    from app.inference_routing import RoutingDecision

    orch = _stub_orch(
        tmp_path,
        RoutingDecision(
            decision="allow",
            allowed=True,
            reason_code="allowed",
            reason="fixture",
            resolved_lane="POLICY_LANE",
            resolved_model="policy-model",
        ),
    )
    with pytest.raises(RoutingBlocked) as exc:
        orch.route_and_launch(**_launch_kwargs("gate-regression:resolved-mismatch"))
    assert exc.value.code == "unapproved_pair"


def test_gate_regression_normal_call_requires_current_epoch(tmp_path: Path) -> None:
    """A non-dry-run call without ``expected_epoch`` must be rejected.

    Today, ``_assert_spawn_gates`` only checks the epoch when the caller
    supplies it (``control_plane.py`` line 455). The CLI does not forward
    ``expected_epoch`` (see ``specialist_dispatch_cli.py`` line 147-167),
    so the gate silently accepts any current epoch. The repair must
    raise ``RoutingBlocked('epoch_required', ...)`` when ``expected_epoch``
    is omitted on a non-dry-run launch.
    """
    enforcer = _enforcer(tmp_path, "enforce")
    orch = _bounded_orch(tmp_path, enforcer=enforcer)
    with pytest.raises(RoutingBlocked) as exc:
        orch.route_and_launch(
            title="epoch-required probe",
            intent="Research sources and produce a cited brief",
            acceptance_criteria=["probe complete"],
            verification=Verification(method="probe"),
            idempotency_key="gate-regression:epoch-required",
            approved_provider="KIMI_CODE",
            approved_model="kimi-k2.7-code",
            dry_run=False,
            # Intentionally omit expected_epoch
        )
    assert exc.value.code == "epoch_required"


# ---------------------------------------------------------------------------
# Adjacent gate coverage (added 2026-11-21 with the G2/G3 regression repair)
#
# Exercises the real bounded launch path (or the real
# ``_assert_spawn_gates`` seam for malformed-decision injection) across the
# decision/mode combinations and binding-data shapes the gate must handle
# fail-closed. The stub-enforcer cases inject malformed RoutingDecision
# values through the actual gate so a present non-bool/non-str on an
# authoritative field refuses with a typed reason instead of being
# truthiness-coerced (the bool-coerce/replay pitfall documented in
# skills/noesis-control-plane-dev).
# ---------------------------------------------------------------------------


def _aligned_override(
    orch: Orchestrator,
    lane: str = "KIMI_CODE",
    model: str = "kimi-k2.7-code",
) -> None:
    """Model a reconciled aligned profile resolving to the given lane/model."""
    orch.inference_enforcer.set_profile_overrides(
        "noesis-signal",
        {
            "observed_runtime": {"provider_lane": lane, "model_alias_or_id": model},
            "repo_declared": {"provider_lane": lane, "model_alias_or_id": model},
            "resolution": {"state": "aligned", "rationale": "gate test fixture", "required_gates": []},
        },
    )


class _StubEnforcer:
    """Test-only enforcer returning a hand-built decision through the real gate.

    The real repo policy admits only the ``KIMI_CODE`` lane, so allow
    decisions resolving any other pair cannot be produced by the real
    enforcer; this stub injects exactly the decision shape under test.
    """

    def __init__(self, decision) -> None:
        self._decision = decision

    def evaluate(self, _ctx):
        return self._decision

    def hermes_provider_for_lane(self, lane):
        return None

    def set_profile_overrides(self, *_a, **_k):
        return None

    def clear_profile_overrides(self):
        return None


def _launch_kwargs(idempotency_key: str) -> dict:
    return dict(
        title="gate coverage probe",
        intent="Research sources and produce a cited brief",
        acceptance_criteria=["probe complete"],
        verification=Verification(method="probe"),
        idempotency_key=idempotency_key,
        approved_provider="KIMI_CODE",
        approved_model="kimi-k2.7-code",
        dry_run=False,
        expected_epoch=0,
    )


def test_gate_observe_allow_does_not_authorize(tmp_path: Path) -> None:
    """An observe-mode ALLOW decision must not authorize a bounded launch either."""
    enforcer = _enforcer(tmp_path, "observe")
    orch = _bounded_orch(tmp_path, enforcer=enforcer)
    _aligned_override(orch)
    try:
        with pytest.raises(RoutingBlocked) as exc:
            orch.route_and_launch(**_launch_kwargs("gate-regression:observe-allow"))
        assert exc.value.code == "observe_mode_not_authorizing"
    finally:
        orch.inference_enforcer.clear_profile_overrides()


def test_gate_matching_resolved_pair_proceeds(tmp_path: Path) -> None:
    """Enforce-mode allow with resolved pair == approved pair must pass the gate.

    Positive control for the G3 binding: the exact approved pair the
    operator authorized is also the policy-resolved pair, so the launch
    must proceed and the launcher must consume that same pair.
    """
    enforcer = _enforcer(tmp_path, "enforce")
    orch = _bounded_orch(tmp_path, enforcer=enforcer)
    _aligned_override(orch)
    try:
        orch.route_and_launch(**_launch_kwargs("gate-regression:matching-pair"))
        adapter = getattr(orch, "_test_adapter", None)
        assert adapter is not None and len(adapter.launched) == 1
        # The gate binds the policy lane; the launcher consumes the mapped
        # Hermes provider id for that lane (policy lane names are not
        # provider registry ids — see control_plane.launch provider mapping).
        expected_provider = orch.inference_enforcer.hermes_provider_for_lane("KIMI_CODE")
        assert expected_provider
        assert adapter.launched[0]["provider"] == expected_provider
        assert adapter.launched[0]["model"] == "kimi-k2.7-code"
    finally:
        orch.inference_enforcer.clear_profile_overrides()


def test_gate_lane_only_mismatch_blocks(tmp_path: Path) -> None:
    """Policy-resolved lane differing from the approved lane must block.

    Injected allow decision (see the G3 pinned test for why injection is
    required with the real policy): lane differs, model matches.
    """
    from app.inference_routing import RoutingDecision

    orch = _stub_orch(
        tmp_path,
        RoutingDecision(
            decision="allow",
            allowed=True,
            reason_code="allowed",
            reason="fixture",
            resolved_lane="OTHER_LANE",
            resolved_model="kimi-k2.7-code",
        ),
    )
    with pytest.raises(RoutingBlocked) as exc:
        orch.route_and_launch(**_launch_kwargs("gate-regression:lane-mismatch"))
    assert exc.value.code == "unapproved_pair"
    assert "OTHER_LANE" in str(exc.value)


def test_gate_model_only_mismatch_blocks(tmp_path: Path) -> None:
    """Policy-resolved model differing from the approved model must block.

    Injected allow decision (see the G3 pinned test for why injection is
    required with the real policy): lane matches, model differs.
    """
    from app.inference_routing import RoutingDecision

    orch = _stub_orch(
        tmp_path,
        RoutingDecision(
            decision="allow",
            allowed=True,
            reason_code="allowed",
            reason="fixture",
            resolved_lane="KIMI_CODE",
            resolved_model="other-model",
        ),
    )
    with pytest.raises(RoutingBlocked) as exc:
        orch.route_and_launch(**_launch_kwargs("gate-regression:model-mismatch"))
    assert exc.value.code == "unapproved_pair"
    assert "other-model" in str(exc.value)


def test_gate_stale_expected_epoch_blocks(tmp_path: Path) -> None:
    """A replayed/stale expected_epoch must block before the enforcer evaluates."""
    enforcer = _enforcer(tmp_path, "enforce")
    orch = _bounded_orch(tmp_path, enforcer=enforcer)
    _aligned_override(orch)
    try:
        kwargs = _launch_kwargs("gate-regression:stale-epoch")
        kwargs["expected_epoch"] = 1  # fresh task carries assignment_epoch 0
        with pytest.raises(RoutingBlocked) as exc:
            orch.route_and_launch(**kwargs)
        assert exc.value.code == "stale_epoch"
    finally:
        orch.inference_enforcer.clear_profile_overrides()


def _stub_orch(tmp_path: Path, decision) -> Orchestrator:
    adapter = _BoundedAdapter()
    index = CapabilityIndex.from_repo(adapter=adapter)
    return Orchestrator(
        tmp_path / "tasks.jsonl",
        capability_index=index,
        runtime_adapter=adapter,
        inference_enforcer=_StubEnforcer(decision),
    )


def _gate_kwargs() -> dict:
    return dict(
        approved_provider="KIMI_CODE",
        approved_model="kimi-k2.7-code",
        workspace=None,
        timeout_s=600,
        expected_epoch=0,
    )


def test_gate_missing_resolved_pair_proceeds(tmp_path: Path) -> None:
    """Absent resolved lane/model documents the absent->skip contract default.

    The binding check applies only when the enforcer resolved a pair; an
    allow decision with no resolution data must not be over-rejected.
    """
    from app.inference_routing import RoutingDecision

    orch = _stub_orch(
        tmp_path,
        RoutingDecision(
            decision="allow",
            allowed=True,
            reason_code="allowed",
            reason="fixture",
            resolved_lane=None,
            resolved_model=None,
        ),
    )
    task = _propose(orch)
    orch._assert_spawn_gates(task, **_gate_kwargs())


def test_gate_nonboolean_allowed_refused(tmp_path: Path) -> None:
    """A present non-bool ``allowed`` must refuse, never truthiness-coerce.

    ``bool(\"yes\")`` is True: without a type check the gate would treat a
    stringy allowed as authorization. Fail-closed per the bool-coerce pitfall.
    """
    from app.inference_routing import RoutingDecision

    orch = _stub_orch(
        tmp_path,
        RoutingDecision(
            decision="allow",
            allowed="yes",  # type: ignore[arg-type]
            reason_code="allowed",
            reason="fixture",
            resolved_lane="KIMI_CODE",
            resolved_model="kimi-k2.7-code",
        ),
    )
    task = _propose(orch)
    with pytest.raises(RoutingBlocked) as exc:
        orch._assert_spawn_gates(task, **_gate_kwargs())
    assert exc.value.code == "inference_decision_invalid"
    assert "allowed" in str(exc.value)


def test_gate_nonstring_resolved_lane_refused(tmp_path: Path) -> None:
    """A present non-str resolved lane must refuse with a typed reason."""
    from app.inference_routing import RoutingDecision

    orch = _stub_orch(
        tmp_path,
        RoutingDecision(
            decision="allow",
            allowed=True,
            reason_code="allowed",
            reason="fixture",
            resolved_lane=True,  # type: ignore[arg-type]
            resolved_model="kimi-k2.7-code",
        ),
    )
    task = _propose(orch)
    with pytest.raises(RoutingBlocked) as exc:
        orch._assert_spawn_gates(task, **_gate_kwargs())
    assert exc.value.code == "inference_decision_invalid"
    assert "resolved_lane" in str(exc.value)
