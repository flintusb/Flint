import threading
import time

import pytest

from core.campaigns import Campaign, CampaignJob, CampaignRunner
from core.jobs import JobManifest, load_manifest


def _job(tmp_path, name):
    manifest = JobManifest(
        source_path=f"{name}.iso",
        source_size=100,
        source_sha256="a" * 64,
        target_fingerprint=f"serial:{name}",
        target_size=1_000,
    )
    return CampaignJob(manifest, str(tmp_path / f"{name}.json"))


def test_campaign_is_bounded_and_isolates_failures(tmp_path):
    jobs = [_job(tmp_path, str(i)) for i in range(4)]
    active = 0
    maximum = 0
    lock = threading.Lock()

    def worker(job):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        if job.manifest.target_fingerprint == "serial:1":
            raise RuntimeError("bad target")

    counts = CampaignRunner(
        Campaign(jobs, max_workers=2), worker
    ).run()

    assert maximum <= 2
    assert counts == {"passed": 3, "failed": 1, "cancelled": 0}
    assert jobs[1].manifest.error == "bad target"
    assert load_manifest(jobs[1].manifest_path).state == "failed"


def test_stop_queued_cancels_jobs_not_started(tmp_path):
    jobs = [_job(tmp_path, str(i)) for i in range(3)]
    started = threading.Event()

    def worker(job):
        started.set()
        time.sleep(0.05)

    runner = CampaignRunner(Campaign(jobs, max_workers=1), worker)

    def stop_after_first():
        started.wait(timeout=1)
        runner.stop_queued()

    stopper = threading.Thread(target=stop_after_first)
    stopper.start()
    counts = runner.run()
    stopper.join()

    assert counts["passed"] == 1
    assert counts["cancelled"] == 2


def test_campaign_rejects_invalid_concurrency(tmp_path):
    with pytest.raises(ValueError, match="at least one"):
        Campaign([_job(tmp_path, "one")], max_workers=0)


def test_campaign_job_receives_shared_cancellation_event(tmp_path):
    job = _job(tmp_path, "one")
    observed = []

    def worker(running_job):
        observed.append(running_job.cancel_event is not None)
        running_job.cancel_event.set()

    counts = CampaignRunner(Campaign([job]), worker).run()

    assert observed == [True]
    # The worker returned normally: a cancel event set during the job must
    # not rewrite the success as a cancellation.
    assert counts["passed"] == 1
    assert counts["cancelled"] == 0


def test_keyboard_interrupt_cancels_running_jobs(tmp_path):
    """Ctrl+C must cancel the campaign *before* the executor's wait.

    Previously the interrupt unwound the ``with ThreadPoolExecutor`` block,
    whose exit waited for every running write, so the process could not stop
    for minutes.
    """
    jobs = [_job(tmp_path, str(i)) for i in range(2)]
    second_observed_cancel = threading.Event()

    def worker(job):
        if job.manifest.target_fingerprint == "serial:0":
            raise KeyboardInterrupt
        job.cancel_event.wait(5)
        if job.cancel_event.is_set():
            second_observed_cancel.set()
        raise RuntimeError("cancelled")

    runner = CampaignRunner(Campaign(jobs, max_workers=2), worker)

    with pytest.raises(KeyboardInterrupt):
        runner.run()

    assert second_observed_cancel.wait(5)
    assert runner.cancellation_requested
    assert jobs[1].manifest.state == "cancelled"
    assert load_manifest(jobs[1].manifest_path).state == "cancelled"


def test_cancel_during_worker_records_cancelled_not_failed(tmp_path):
    """A writer reports cancellation by raising; the durable state must say
    cancelled, not failed."""
    jobs = [_job(tmp_path, "one")]
    started = threading.Event()

    def worker(job):
        started.set()
        job.cancel_event.wait(5)
        raise RuntimeError("write cancelled")

    runner = CampaignRunner(Campaign(jobs, max_workers=1), worker)
    stopper = threading.Thread(
        target=lambda: (started.wait(5), runner.cancel())
    )
    stopper.start()

    counts = runner.run()

    stopper.join()
    assert counts == {"passed": 0, "failed": 0, "cancelled": 1}
    assert jobs[0].manifest.state == "cancelled"
    assert jobs[0].manifest.error == "write cancelled"
    assert load_manifest(jobs[0].manifest_path).state == "cancelled"


def test_queued_jobs_never_start_after_cancel(tmp_path):
    jobs = [_job(tmp_path, str(i)) for i in range(3)]
    started: list[str] = []
    first_started = threading.Event()

    def worker(job):
        started.append(job.manifest.target_fingerprint)
        if len(started) == 1:
            first_started.set()
            job.cancel_event.wait(5)

    runner = CampaignRunner(Campaign(jobs, max_workers=1), worker)
    stopper = threading.Thread(
        target=lambda: (first_started.wait(5), runner.cancel())
    )
    stopper.start()

    counts = runner.run()

    stopper.join()
    assert started == ["serial:0"], "queued jobs must not start after a cancel"
    assert counts["cancelled"] == 2
    assert jobs[1].manifest.state == "cancelled"
    assert jobs[2].manifest.state == "cancelled"


def test_cancel_before_run_starts_nothing_and_is_repeatable(tmp_path):
    jobs = [_job(tmp_path, str(i)) for i in range(2)]
    started: list = []
    runner = CampaignRunner(
        Campaign(jobs, max_workers=1), lambda job: started.append(job)
    )

    runner.cancel()
    runner.cancel()  # repeated cancellation is safe

    counts = runner.run()

    assert started == []
    assert counts["cancelled"] == 2
    assert all(job.manifest.state == "cancelled" for job in jobs)