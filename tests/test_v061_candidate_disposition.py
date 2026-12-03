from uuid import uuid4

import pytest

from app.services.rule_candidate_disposition import (
    CandidateDispositionFacts,
    DispositionContractError,
    finalize_candidate_disposition,
    partition_candidates,
)
from app.services.rule_publish_service import PublishMember, _group_membership_violations


def _facts(*, rule_set_id=None, **overrides):
    values = {
        "candidate_id": uuid4(),
        "rule_set_id": rule_set_id or uuid4(),
        "lifecycle_status": "accepted",
        "validation_passed": True,
        "execution_plan_status": "compiled",
        "unresolved_blocking": False,
        "model_disposition": "enable",
        "reason_codes": (),
    }
    values.update(overrides)
    return CandidateDispositionFacts(**values)


def test_accepted_valid_executable_candidate_is_enabled() -> None:
    outcome = finalize_candidate_disposition(_facts())

    assert outcome.disposition == "enabled"
    assert outcome.reason_codes == ()


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"lifecycle_status": "escalated"}, "candidate_not_accepted"),
        ({"validation_passed": False}, "validation_failed"),
        ({"execution_plan_status": "non_executable"}, "execution_plan_not_executable"),
        ({"unresolved_blocking": True}, "unresolved_candidate_finding"),
        ({"model_disposition": "disable"}, "model_disabled"),
        ({"model_disposition": "uncertain"}, "model_uncertain"),
    ],
)
def test_candidate_local_problem_defaults_to_disabled(overrides, reason) -> None:
    outcome = finalize_candidate_disposition(_facts(**overrides))

    assert outcome.disposition == "disabled"
    assert reason in outcome.reason_codes


def test_upstream_reason_codes_are_preserved_without_business_reinterpretation() -> None:
    outcome = finalize_candidate_disposition(
        _facts(
            validation_passed=False,
            reason_codes=("critic_subject_unclear", "critic_subject_unclear", "  "),
        )
    )

    assert outcome.reason_codes == ("critic_subject_unclear", "validation_failed")


def test_non_blocking_upstream_reason_does_not_disable_eligible_candidate() -> None:
    outcome = finalize_candidate_disposition(
        _facts(reason_codes=("critic_non_blocking_notice",))
    )

    assert outcome.disposition == "enabled"
    assert outcome.reason_codes == ("critic_non_blocking_notice",)


def test_partition_exposes_coverage_and_keeps_bad_rule_out_of_enabled_subset() -> None:
    rule_set_id = uuid4()
    valid = _facts(rule_set_id=rule_set_id)
    invalid = _facts(
        rule_set_id=rule_set_id,
        execution_plan_status="non_executable",
        model_disposition="uncertain",
    )

    result = partition_candidates(rule_set_id=rule_set_id, candidates=(valid, invalid))

    assert result.total_count == 2
    assert result.enabled_count == 1
    assert result.disabled_count == 1
    assert result.coverage_ratio == 0.5
    assert result.publishable is True
    assert result.enabled[0].candidate_id == valid.candidate_id
    assert result.disabled[0].candidate_id == invalid.candidate_id


def test_sixty_five_valid_and_one_invalid_publishes_only_valid_subset() -> None:
    rule_set_id = uuid4()
    valid = tuple(_facts(rule_set_id=rule_set_id) for _ in range(65))
    invalid = _facts(rule_set_id=rule_set_id, model_disposition="uncertain")

    result = partition_candidates(
        rule_set_id=rule_set_id,
        candidates=(*valid, invalid),
    )

    assert result.total_count == 66
    assert result.enabled_count == 65
    assert result.disabled_count == 1
    assert result.coverage_ratio == 65 / 66
    assert result.publishable is True


def test_all_disabled_has_no_publishable_subset_but_keeps_complete_accounting() -> None:
    rule_set_id = uuid4()
    result = partition_candidates(
        rule_set_id=rule_set_id,
        candidates=(
            _facts(rule_set_id=rule_set_id, model_disposition="uncertain"),
            _facts(rule_set_id=rule_set_id, validation_passed=False),
        ),
    )

    assert result.total_count == 2
    assert result.enabled_count == 0
    assert result.disabled_count == 2
    assert result.coverage_ratio == 0.0
    assert result.publishable is False


def test_empty_compilation_has_no_publishable_subset() -> None:
    rule_set_id = uuid4()
    result = partition_candidates(rule_set_id=rule_set_id, candidates=())

    assert result.total_count == 0
    assert result.coverage_ratio == 0.0
    assert result.publishable is False


def test_cross_rule_set_candidates_are_rejected_before_partitioning() -> None:
    target_rule_set_id = uuid4()
    foreign = _facts(rule_set_id=uuid4())

    with pytest.raises(DispositionContractError, match="禁止跨规则集混合"):
        partition_candidates(rule_set_id=target_rule_set_id, candidates=(foreign,))


def test_single_atomic_leaf_with_source_group_id_is_not_treated_as_broken_group() -> None:
    member = PublishMember(
        candidate_id=uuid4(),
        candidate_no=1,
        rule_key="v2.atomic.one",
        atomic_id="atomic.one",
        ast={
            "group_id": "group.source_clause",
            "group_kind": "and",
            "execution_hint": "deterministic",
        },
    )

    assert _group_membership_violations((member,)) == []
