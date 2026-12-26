"""EXTERNAL_WAIT_STATE_SEP22: fail-open contract, not production wiring.

Each invalidation starts from a fresh, demonstrably suppressible wait. Reusing
an already consumed row would make later evidence assertions vacuous.
"""
from copy import deepcopy

import pytest

from agent.external_action_wait import ExternalActionWaitStore, Origin

TASKS = [{"id": "restart", "status": "waiting_external",
          "reason": "manual restart required", "unblock_condition": "restart confirmed"}]
EVIDENCE = {"user": 1, "tool": 2, "delegation": 0, "queue": 0}


@pytest.fixture
def live_wait(tmp_path):
    store = ExternalActionWaitStore(tmp_path / "wait.sqlite")
    args = dict(session_id="session", generation="turn", tasks=deepcopy(TASKS),
                evidence=dict(EVIDENCE))
    assert store.register(**args)
    assert store.evaluate_synthetic_retry(**args, origin=Origin.INTERNAL_RETRY)
    return store, args


@pytest.mark.parametrize("dimension", tuple(EVIDENCE))
def test_each_new_evidence_dimension_independently_unblocks(live_wait, dimension):
    store, args = live_wait
    changed = deepcopy(args)
    changed["evidence"][dimension] += 1
    assert not store.evaluate_synthetic_retry(**changed, origin=Origin.INTERNAL_RETRY)
    # Reverting a counter cannot resurrect the consumed wait.
    assert not store.evaluate_synthetic_retry(**args, origin=Origin.INTERNAL_RETRY)


@pytest.mark.parametrize("dimension", tuple(EVIDENCE))
def test_missing_ingress_evidence_must_not_default_to_zero(live_wait, dimension):
    store, args = live_wait
    incomplete = deepcopy(args)
    incomplete["evidence"].pop(dimension)
    assert not store.evaluate_synthetic_retry(**incomplete, origin=Origin.INTERNAL_RETRY)
    assert not store.evaluate_synthetic_retry(**args, origin=Origin.INTERNAL_RETRY)


@pytest.mark.parametrize("origin", [Origin.REAL_USER, None, "internal_retry",
                                    "internal_notification", "auto_continue", True])
def test_only_explicit_runtime_retry_origin_is_eligible(live_wait, origin):
    store, args = live_wait
    assert not store.evaluate_synthetic_retry(**args, origin=origin)
    assert not store.evaluate_synthetic_retry(**args, origin=Origin.INTERNAL_RETRY)


@pytest.mark.parametrize("status", ["pending", "in_progress", "unknown", None])
def test_new_independent_work_invalidates_a_live_wait(live_wait, status):
    store, args = live_wait
    changed = deepcopy(args)
    changed["tasks"].append({"id": "other", "status": status})
    assert not store.evaluate_synthetic_retry(**changed, origin=Origin.INTERNAL_RETRY)
    assert not store.evaluate_synthetic_retry(**args, origin=Origin.INTERNAL_RETRY)
