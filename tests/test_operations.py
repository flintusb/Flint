"""Operation registry state-machine and conflict-policy tests."""

import pytest

from ui.operations import (
    ALLOWED_TRANSITIONS,
    OperationCategory,
    OperationConflictError,
    OperationKind,
    OperationRegistry,
    OperationState,
    OperationTransitionError,
    category_of,
    normalize_device,
)


def _start_run(registry: OperationRegistry, kind: OperationKind, **kwargs):
    op = registry.start(kind, **kwargs)
    registry.mark_running(op.op_id)
    return op


def test_every_kind_has_a_policy_category():
    expected = {
        OperationKind.WRITE: OperationCategory.DESTRUCTIVE,
        OperationKind.WIPE: OperationCategory.DESTRUCTIVE,
        OperationKind.CLONE: OperationCategory.DESTRUCTIVE,
        OperationKind.BACKUP: OperationCategory.DESTRUCTIVE,
        OperationKind.VERIFY: OperationCategory.READ_ONLY_DEVICE,
        OperationKind.SCAN: OperationCategory.READ_ONLY_DEVICE,
        OperationKind.PROBE: OperationCategory.READ_ONLY_DEVICE,
        OperationKind.ANALYZE: OperationCategory.LOCAL_ANALYSIS,
        OperationKind.HASH: OperationCategory.LOCAL_ANALYSIS,
        OperationKind.SIDECAR: OperationCategory.LOCAL_ANALYSIS,
        OperationKind.UPDATE_CHECK: OperationCategory.NETWORK,
        OperationKind.UPDATE_DOWNLOAD: OperationCategory.NETWORK,
        OperationKind.DISCOVERY: OperationCategory.DISCOVERY,
    }
    for kind in OperationKind:
        assert category_of(kind) is expected[kind]


def test_transition_table_is_complete():
    assert ALLOWED_TRANSITIONS == {
        OperationState.IDLE: frozenset({OperationState.STARTING}),
        OperationState.STARTING: frozenset(
            {
                OperationState.RUNNING,
                OperationState.CANCELLING,
                OperationState.FINISHED,
            }
        ),
        OperationState.RUNNING: frozenset(
            {OperationState.CANCELLING, OperationState.FINISHED}
        ),
        OperationState.CANCELLING: frozenset({OperationState.FINISHED}),
        OperationState.FINISHED: frozenset(),
    }


def test_idle_to_starting_to_running_to_cancelling_to_finished():
    calls: list[str] = []
    registry = OperationRegistry(clock=lambda: 42.0)
    op = registry.start(
        OperationKind.WRITE,
        device=r"\\.\PHYSICALDRIVE2",
        cancel=lambda: calls.append("cancel"),
        owner="writer",
        label="Flash",
    )
    # IDLE -> STARTING
    assert registry.state(op.op_id) is OperationState.STARTING
    assert op.started_at == 42.0
    assert op.owner == "writer" and op.label == "Flash"
    assert registry.write_in_progress() is True

    # STARTING -> RUNNING
    registry.mark_running(op.op_id)
    assert registry.state(op.op_id) is OperationState.RUNNING

    # RUNNING -> CANCELLING
    assert registry.request_cancel(op.op_id) is True
    assert registry.state(op.op_id) is OperationState.CANCELLING
    assert calls == ["cancel"]
    # Cancelling is still active until the worker finishes.
    assert registry.write_in_progress() is True
    assert registry.request_cancel(op.op_id) is False
    assert calls == ["cancel"]

    # CANCELLING -> FINISHED
    registry.finish(op.op_id)
    assert registry.state(op.op_id) is OperationState.FINISHED
    assert registry.write_in_progress() is False
    assert registry.busy() is False
    assert registry.finish(op.op_id).state is OperationState.FINISHED


def test_starting_can_finish_or_cancel_and_running_can_finish():
    registry = OperationRegistry()
    cancelled = registry.start(
        OperationKind.HASH, cancel=lambda: None
    )
    assert registry.request_cancel(cancelled.op_id) is True
    assert registry.state(cancelled.op_id) is OperationState.CANCELLING
    registry.finish(cancelled.op_id)

    direct = registry.start(OperationKind.UPDATE_CHECK)
    registry.finish(direct.op_id)
    assert registry.state(direct.op_id) is OperationState.FINISHED

    running = _start_run(registry, OperationKind.SIDECAR)
    registry.finish(running.op_id)
    assert registry.state(running.op_id) is OperationState.FINISHED


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (OperationState.STARTING, OperationState.STARTING),
        (OperationState.STARTING, OperationState.IDLE),
        (OperationState.RUNNING, OperationState.STARTING),
        (OperationState.RUNNING, OperationState.RUNNING),
        (OperationState.RUNNING, OperationState.IDLE),
        (OperationState.CANCELLING, OperationState.STARTING),
        (OperationState.CANCELLING, OperationState.RUNNING),
        (OperationState.CANCELLING, OperationState.CANCELLING),
        (OperationState.FINISHED, OperationState.STARTING),
        (OperationState.FINISHED, OperationState.RUNNING),
        (OperationState.FINISHED, OperationState.CANCELLING),
        (OperationState.FINISHED, OperationState.FINISHED),
    ],
)
def test_illegal_explicit_transitions_raise(current, target):
    registry = OperationRegistry()
    op = registry.start(OperationKind.WRITE)
    if current in (OperationState.RUNNING, OperationState.CANCELLING):
        registry.mark_running(op.op_id)
    if current is OperationState.CANCELLING:
        registry.request_cancel(op.op_id)
    if current is OperationState.FINISHED:
        registry.finish(op.op_id)
    assert registry.state(op.op_id) is current
    with pytest.raises(OperationTransitionError) as excinfo:
        registry.transition(op.op_id, target)
    assert excinfo.value.current is current
    assert excinfo.value.target is target


def test_unknown_operation_ids_raise_key_error():
    registry = OperationRegistry()
    with pytest.raises(KeyError):
        registry.state(999)
    with pytest.raises(KeyError):
        registry.finish(999)
    with pytest.raises(KeyError):
        registry.request_cancel(999)
    with pytest.raises(KeyError):
        registry.transition(999, OperationState.RUNNING)


def test_destructive_conflicts_global_write_and_local_analysis():
    registry = OperationRegistry()
    _start_run(registry, OperationKind.WRITE, device=r"\\.\PHYSICALDRIVE1")
    allowed, reason = registry.can_start(
        OperationKind.WIPE, device=r"\\.\PHYSICALDRIVE2"
    )
    assert allowed is False
    assert reason == "Another storage write operation is already in progress"
    with pytest.raises(OperationConflictError):
        registry.start(OperationKind.BACKUP)
    registry.finish_all()

    analysis = registry.start(OperationKind.HASH, label="hash")
    allowed, reason = registry.can_start(OperationKind.WRITE)
    assert allowed is False
    assert reason == "An image check is still running"
    registry.finish(analysis.op_id)


def test_read_only_device_conflicts_only_on_same_device():
    registry = OperationRegistry()
    verify = _start_run(
        registry, OperationKind.VERIFY, device=r"\\.\PHYSICALDRIVE1"
    )
    same_allowed, same_reason = registry.can_start(
        OperationKind.WRITE, device=r"\\.\physicaldrive1 "  # case/space
    )
    assert same_allowed is False
    assert same_reason == "The target drive is busy with another operation"
    assert registry.start(
        OperationKind.WRITE, device=r"\\.\PHYSICALDRIVE2"
    ).active
    registry.finish_all()

    # Read-only work can proceed on a different drive while another
    # read-only operation is active, but not on the same drive.
    registry.start(OperationKind.PROBE, device=r"\\.\PHYSICALDRIVE3")
    assert registry.can_start(
        OperationKind.VERIFY, device=r"\\.\PHYSICALDRIVE3"
    )[0] is False
    assert registry.can_start(
        OperationKind.VERIFY, device=r"\\.\PHYSICALDRIVE4"
    )[0] is True
    assert registry.can_start(
        OperationKind.PROBE, device=r"\\.\PHYSICALDRIVE4"
    )[0] is True
    registry.finish(verify.op_id)


def test_destructive_storage_blocks_read_only_and_local_starts():
    registry = OperationRegistry()
    registry.start(OperationKind.CLONE, device=r"\\.\PHYSICALDRIVE1")
    assert registry.can_start(
        OperationKind.VERIFY, device=r"\\.\PHYSICALDRIVE2"
    )[0] is False
    assert registry.can_start(OperationKind.HASH)[0] is False
    assert registry.can_start(
        OperationKind.UPDATE_CHECK
    )[0] is True
    assert registry.can_start(OperationKind.DISCOVERY)[0] is True


def test_network_and_discovery_never_block_destructive_or_each_other():
    registry = OperationRegistry()
    update = _start_run(registry, OperationKind.UPDATE_DOWNLOAD)
    assert registry.can_start(OperationKind.WRITE)[0] is True
    assert registry.can_start(OperationKind.UPDATE_CHECK)[0] is True
    assert registry.can_start(OperationKind.DISCOVERY)[0] is True
    assert registry.network_active() is True
    assert registry.background_work() is True
    assert registry.write_in_progress() is False
    assert registry.blocks_navigation() is False
    assert registry.close_requires_confirmation() is False
    registry.finish(update.op_id)

    discovery = registry.start(OperationKind.DISCOVERY)
    assert registry.background_work() is True
    assert registry.can_start(OperationKind.BACKUP)[0] is True
    registry.finish(discovery.op_id)


def test_predicates_derive_from_active_kinds_and_device_matching():
    registry = OperationRegistry()
    assert registry.busy() is False
    assert registry.background_work() is False
    assert registry.write_in_progress() is False
    assert registry.blocks_navigation() is False
    assert registry.close_requires_confirmation() is False

    probe = _start_run(
        registry, OperationKind.PROBE, device=r"\\.\PHYSICALDRIVE9"
    )
    assert registry.busy() is True
    assert registry.read_only_device_active() is True
    assert registry.background_work() is True
    assert registry.write_in_progress() is False
    assert registry.blocks_navigation() is False
    assert registry.close_requires_confirmation() is False
    assert registry.device_busy(r"\\.\physicaldrive9") is True
    assert registry.device_busy(r"\\.\PHYSICALDRIVE8") is False
    assert registry.device_busy("") is False
    assert registry.device_busy(None) is False
    registry.finish(probe.op_id)

    write = _start_run(
        registry, OperationKind.WRITE, device=r"\\.\PHYSICALDRIVE1"
    )
    assert registry.write_in_progress() is True
    assert registry.blocks_navigation() is True
    assert registry.close_requires_confirmation() is True
    assert registry.device_busy(r"\\.\PHYSICALDRIVE1") is True
    registry.finish(write.op_id)


def test_cancel_all_invokes_callbacks_once_and_shutdown_finishes_everything():
    calls: list[str] = []
    registry = OperationRegistry()
    first = registry.start(
        OperationKind.HASH, cancel=lambda: calls.append("hash")
    )
    second = registry.start(
        OperationKind.UPDATE_DOWNLOAD, cancel=lambda: calls.append("update")
    )
    third = _start_run(
        registry,
        OperationKind.PROBE,
        device=r"\\.\PHYSICALDRIVE3",
    )

    cancelled = registry.cancel_all()
    assert set(cancelled) == {first.op_id, second.op_id, third.op_id}
    assert sorted(calls) == ["hash", "update"]
    assert all(
        op.state is OperationState.CANCELLING
        for op in registry.active_operations()
    )
    assert registry.cancel_all() == []
    assert sorted(calls) == ["hash", "update"]

    registry.shutdown()
    assert registry.busy() is False
    assert registry.active_operations() == []
    assert registry.state(first.op_id) is OperationState.FINISHED
    assert registry.state(second.op_id) is OperationState.FINISHED
    assert registry.state(third.op_id) is OperationState.FINISHED
    # Idempotent shutdown.
    registry.shutdown()
    registry.clear()
    assert registry.active_count() == 0


def test_try_start_reports_conflict_without_creating_an_operation():
    registry = OperationRegistry()
    op, reason = registry.try_start(OperationKind.WRITE)
    assert op is not None and reason is None
    blocked, reason = registry.try_start(
        OperationKind.WIPE, device=r"\\.\PHYSICALDRIVE4"
    )
    assert blocked is None
    assert reason == "Another storage write operation is already in progress"
    assert registry.active_count() == 1


def test_normalize_device_is_case_and_whitespace_insensitive():
    assert normalize_device(None) is None
    assert normalize_device("  ") is None
    assert normalize_device("  \\\\.\\PHYSICALDRIVE2 ") == (
        r"\\.\physicaldrive2"
    )
