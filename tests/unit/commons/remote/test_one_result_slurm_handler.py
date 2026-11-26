"""Collecting a microtom (OneResultSlurm) job's results, including after a restart.

persist() saves the job, not its handler. After a restart the loader rebuilds the
handler with no results, so collect has to find them again from the persisted
details and the files on this machine.
"""

from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from commons.remote.constants import JOB_EVENT_COLLECT, JOB_STATE_COMPLETED
from commons.remote.handlers import OneResultSlurm as module
from commons.remote.handlers.OneResultSlurm import OneResultSlurmHandler

UID = "5e1c9a7e-0d1f-4c55-9a3e-6f1d2b7c8a90"
REMOTE_JOBS = PurePosixPath("/nethome/drp/servicos/LTRACE/GEOSLICER/jobs/microtom_jobs")


class Storage:
    """Host storage layout with the local side under a temporary directory."""

    def __init__(self, local_root: Path):
        self.local_root = local_root

    def remote_dir(self, name):
        return REMOTE_JOBS if name == "microtom_jobs" else PurePosixPath("/remote") / name

    def local_dir(self, name):
        return self.local_root / name


class Manager:
    """The part of the job manager a handler talks to, recording what it was told."""

    def __init__(self, job):
        self.jobs = {job.uid: job}
        self.states = []
        self.scheduled = []
        self.persisted = []

    def set_state(self, uid, status, progress=None, message=None, traceback=None, details=None, **kwargs):
        self.states.append(status)
        self.jobs[uid].status = status

    def schedule(self, uid, event, **kwargs):
        self.scheduled.append(event)

    def persist(self, uid):
        self.persisted.append(uid)


@pytest.fixture
def local_root(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "storage_for", lambda host=None: Storage(tmp_path))
    return tmp_path


def make_job(details):
    return SimpleNamespace(uid=UID, host=MagicMock(), status=JOB_STATE_COMPLETED, details=details)


def handler_as_loaded(simulator):
    """A handler as microtom_job_loader builds it after a restart: no results."""
    return OneResultSlurmHandler(
        simulator,
        MagicMock(),
        None,
        "",
        "cpu",
        {"direction": "z"},
        "output",
        None,
        "",
        post_args=dict(direction="z"),
    )


def collected_results(handler):
    handler.collector.assert_called_once()
    (sim_info,), _ = handler.collector.call_args
    return sim_info["results"]


def test_collect_after_restart_rebuilds_results_from_persisted_final_results(local_root):
    remote_result = str(REMOTE_JOBS / UID / "atena_123" / "atena_123.nc")
    job = make_job({"job_id": ["123"], "final_results": [remote_result, remote_result]})
    handler = handler_as_loaded("psd")
    assert handler.results == []

    handler(Manager(job), UID, JOB_EVENT_COLLECT, client=None)

    assert collected_results(handler) == [local_root / "microtom_jobs" / UID / "atena_123" / "atena_123.nc"]


def test_collect_after_restart_finds_krel_results_on_disk(local_root):
    sim_dir = local_root / "microtom_jobs" / UID / "krel" / "sim_0"
    sim_dir.mkdir(parents=True)
    for name in ("permeability.csv", "blue_0001.vtk", "red_0001.vtk"):
        (sim_dir / name).touch()
    handler = handler_as_loaded("krel")

    handler(Manager(make_job({"job_id": ["123"]})), UID, JOB_EVENT_COLLECT, client=None)

    assert collected_results(handler) == [
        sim_dir / "permeability.csv",
        sim_dir / "blue_0001.vtk",
        sim_dir / "red_0001.vtk",
    ]


def test_collect_keeps_results_the_handler_already_has(local_root):
    """The handler that watched the job finish already resolved them: use those."""
    job = make_job({"final_results": [str(REMOTE_JOBS / UID / "other.nc")]})
    handler = handler_as_loaded("psd")
    known = [local_root / "microtom_jobs" / UID / "atena_123" / "atena_123.nc"]
    handler.results = list(known)

    handler(Manager(job), UID, JOB_EVENT_COLLECT, client=None)

    assert collected_results(handler) == known


@pytest.mark.parametrize("simulator, details", [("psd", {"job_id": ["123"]}), ("psd", None), ("krel", {})])
def test_collect_without_locatable_results_still_reaches_the_collector(local_root, simulator, details):
    """Nothing to rebuild from: the collector still runs, and reports what is missing."""
    handler = handler_as_loaded(simulator)

    handler(Manager(make_job(details)), UID, JOB_EVENT_COLLECT, client=None)

    assert collected_results(handler) == []


def test_status_update_resolves_the_same_results_collect_would(local_root):
    """The refactor into _resolve_results must not change what a finished job completes with."""
    result = local_root / "microtom_jobs" / UID / "atena_123" / "atena_123.nc"
    result.parent.mkdir(parents=True)
    result.touch()
    job = make_job({"job_id": ["123"], "final_results": [str(REMOTE_JOBS / UID / "atena_123" / "atena_123.nc")]})
    manager = Manager(job)
    handler = handler_as_loaded("psd")
    handler._storage = Storage(local_root)
    handler.slurm_job_ids = ["123"]

    handler._post_status_update(manager, UID, None, [{"jobid": "123", "state": JOB_STATE_COMPLETED}])

    assert handler.results == [result]
    assert manager.states == [JOB_STATE_COMPLETED]
    assert manager.persisted == [UID]


def test_status_update_does_not_complete_a_job_whose_results_cannot_be_located(local_root):
    """No final_results is not "zero results, all present": the job must not complete empty."""
    manager = Manager(make_job({"job_id": ["123"]}))
    handler = handler_as_loaded("psd")
    handler._storage = Storage(local_root)
    handler.slurm_job_ids = ["123"]

    handler._post_status_update(manager, UID, None, [{"jobid": "123", "state": JOB_STATE_COMPLETED}])

    assert JOB_STATE_COMPLETED not in manager.states
