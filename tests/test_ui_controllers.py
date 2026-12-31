"""Focused queue and write controller state-transition coverage."""

from __future__ import annotations

import pytest

from ui.queue_controller import QueueController
from ui.write_controller import WriteController


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_queue_controller_advances_successes_and_stops_on_failure(qapp):
    retired: list[object] = []
    controller = QueueController(retire=retired.append)
    controller.begin(["first.iso", "second.iso"])

    controller.last_succeeded = True
    first = controller.advance()
    assert first is not None
    assert (first.index, first.next_index, first.successes) == (0, 1, 1)
    assert not first.finished
    assert controller.active

    controller.last_succeeded = False
    second = controller.advance()
    assert second is not None
    assert (second.index, second.next_index, second.successes) == (1, 2, 1)
    assert second.finished
    assert not controller.active
    assert controller.advance() is None


def test_queue_controller_completes_fleet_image_sequence(qapp):
    controller = QueueController(retire=lambda _worker: None)
    session = type("Session", (), {"images": ["a.iso", "b.iso"]})()
    drive = {"serial": "serial"}
    controller.arm_fleet(session)
    controller.start_fleet_drive(drive)

    first = controller.finish_fleet_image(True)
    assert first.session is session
    assert first.drive is drive
    assert (first.image_index, first.image_count) == (1, 2)
    assert not controller.fleet_busy

    controller.continue_fleet_drive()
    final = controller.finish_fleet_image(True)
    assert (final.image_index, final.image_count) == (2, 2)
    controller.finish_fleet_drive()
    assert controller.fleet_drive is None
    assert controller.fleet_image_index == 0


def test_write_controller_owns_and_retires_worker_lifecycles(qapp):
    retired: list[object] = []
    controller = WriteController(retire=retired.append)

    class Worker:
        def isInterruptionRequested(self) -> bool:
            return False

    writer = Worker()
    controller.attach_writer(writer)
    assert controller.live_workers() == (writer,)
    assert controller.finish_writer(writer, 12.0)
    assert controller.writer is None
    assert controller.live_workers() == ()

    hasher = Worker()
    payload = ("image.iso",)
    stamp = (1, 2, 3, 4)
    controller.attach_hash(hasher, payload, stamp)
    completed = controller.finish_hash(hasher)
    assert completed is not None
    assert not completed.cancelled
    assert completed.payload == payload
    assert completed.stamp == stamp
    assert controller.hash_worker is None
    assert retired == [writer, hasher]


def test_write_controller_resets_warning_between_writes(qapp):
    controller = WriteController(retire=lambda _worker: None)
    controller.warning = "stale copy-complete warning"
    controller.prepare_write(
        started=1.0,
        payload=("image.iso",),
        verification=False,
        image="image.iso",
    )
    assert controller.warning is None
