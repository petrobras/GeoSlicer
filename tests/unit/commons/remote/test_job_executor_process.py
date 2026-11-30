from pathlib import Path
from unittest.mock import MagicMock

import pytest

from commons.remote import errors
from commons.remote.connections import JobExecutor
from commons.remote.constants import (
    JOB_EVENT_CANCEL,
    JOB_EVENT_COLLECT,
    JOB_EVENT_PROGRESS,
    JOB_STATE_CANCELLED,
    JOB_STATE_COMPLETED,
    JOB_STATE_FAILED,
    JOB_STATE_NOTCONNECTED,
)

UID = "job-uid"


@pytest.fixture
def job():
    host = MagicMock()
    host.rsa_key = None
    return JobExecutor(UID, MagicMock(), host)


def test_connected_delivers_client_to_handler(job):
    pool = MagicMock()
    tasker = MagicMock()

    job.process(JOB_EVENT_PROGRESS, tasker, pool)

    job.task_handler.assert_called_once_with(tasker, UID, JOB_EVENT_PROGRESS, client=pool.connect.return_value)


def test_auth_failure_flags_job_and_stops_the_polling_chain(job):
    """Rejected credentials cannot succeed on retry, and connect() already
    dropped the stored password: stop here and wait for a manual Reconnect
    instead of spinning a backoff loop that can never authenticate."""
    pool = MagicMock()
    pool.connect.side_effect = errors.AuthException(ValueError("bad password"), "cluster")
    tasker = MagicMock()

    job.process(JOB_EVENT_PROGRESS, tasker, pool)

    args, kwargs = tasker.set_state.call_args
    assert kwargs["status"] == JOB_STATE_NOTCONNECTED
    assert "[ERROR] Authentication failed" in kwargs["traceback"]

    job.task_handler.assert_not_called()


def test_transient_failure_delivers_event_without_client(job):
    pool = MagicMock()
    pool.connect.side_effect = errors.SSHException(Exception("no route to host"), "cluster")
    tasker = MagicMock()

    job.process(JOB_EVENT_PROGRESS, tasker, pool)

    tasker.set_state.assert_not_called()
    job.task_handler.assert_called_once_with(tasker, UID, JOB_EVENT_PROGRESS, client=None)


def test_host_without_rsa_key_attribute_does_not_crash_auth_branch(job):
    """If a host has no rsa_key field; the auth branch must not AttributeError."""
    del job.host.rsa_key
    job.host.mock_add_spec(["get_key", "server_name", "name"])
    pool = MagicMock()
    pool.connect.side_effect = errors.AuthException(ValueError("nope"), "cluster")
    tasker = MagicMock()

    job.process(JOB_EVENT_PROGRESS, tasker, pool)

    args, kwargs = tasker.set_state.call_args
    assert kwargs["status"] == JOB_STATE_NOTCONNECTED


@pytest.mark.parametrize("status", [JOB_STATE_COMPLETED, JOB_STATE_FAILED, JOB_STATE_CANCELLED])
@pytest.mark.parametrize(
    "failure",
    [
        errors.MissingCredentialsError(ValueError("no password"), "cluster"),
        errors.HostNotFoundError(Exception("dns"), "cluster"),
        errors.AuthException(ValueError("bad password"), "cluster"),
        errors.UserDisconnectedError(RuntimeError("disconnected"), "cluster"),
    ],
)
def test_connection_failure_does_not_rewrite_a_finished_job(job, status, failure):
    """A finished job keeps its outcome when the connection fails.

    Overwriting it with NOT CONNECTED lost the result and moved the job into a
    state the monitor refuses to cancel — the entry could then never be
    removed. Clicking 'Open' on a COMPLETED job while the VPN was down was
    enough to trigger it.
    """
    job.status = status
    pool = MagicMock()
    pool.connect.side_effect = failure
    tasker = MagicMock()

    job.process(JOB_EVENT_PROGRESS, tasker, pool)

    args, kwargs = tasker.set_state.call_args
    assert kwargs["status"] == status
    # The reason is still recorded, so 'Details' explains what went wrong
    assert kwargs["traceback"]


def test_connection_failure_still_flags_an_unfinished_job(job):
    pool = MagicMock()
    pool.connect.side_effect = errors.HostNotFoundError(Exception("dns"), "cluster")
    tasker = MagicMock()

    job.process(JOB_EVENT_PROGRESS, tasker, pool)

    args, kwargs = tasker.set_state.call_args
    assert kwargs["status"] == JOB_STATE_NOTCONNECTED


CONNECTION_FAILURES = [
    errors.MissingCredentialsError(ValueError("no password"), "cluster"),
    errors.HostNotFoundError(Exception("dns"), "cluster"),
    errors.AuthException(ValueError("bad password"), "cluster"),
    errors.UserDisconnectedError(RuntimeError("disconnected"), "cluster"),
    errors.SSHException(Exception("no route to host"), "cluster"),
    OSError("network is unreachable"),
]


@pytest.mark.parametrize("failure", CONNECTION_FAILURES, ids=lambda e: type(e).__name__)
def test_a_cancel_that_cannot_connect_fails_where_its_caller_sees_it(job, failure):
    """A CANCEL has no backoff and no Reconnect to resume it. Returning quietly
    resolved the Job Monitor's request as done: nothing was reported, the job
    kept running on the cluster, and its row stayed listed."""
    pool = MagicMock()
    pool.connect.side_effect = failure
    tasker = MagicMock()

    with pytest.raises(type(failure)):
        job.process(JOB_EVENT_CANCEL, tasker, pool)

    # Never handed to the handler without a client: its cleanup would treat
    # the missing connection as a cluster that refused the scancel.
    job.task_handler.assert_not_called()


@pytest.mark.parametrize("failure", CONNECTION_FAILURES[:4], ids=lambda e: type(e).__name__)
def test_a_cancel_that_cannot_connect_still_flags_the_job(job, failure):
    """Raising does not skip the usual bookkeeping: Details still says why."""
    pool = MagicMock()
    pool.connect.side_effect = failure
    tasker = MagicMock()

    with pytest.raises(type(failure)):
        job.process(JOB_EVENT_CANCEL, tasker, pool)

    args, kwargs = tasker.set_state.call_args
    assert kwargs["status"] == JOB_STATE_NOTCONNECTED
    assert kwargs["traceback"]


def test_a_connected_cancel_reaches_the_handler(job):
    pool = MagicMock()
    tasker = MagicMock()

    job.process(JOB_EVENT_CANCEL, tasker, pool)

    job.task_handler.assert_called_once_with(tasker, UID, JOB_EVENT_CANCEL, client=pool.connect.return_value)


def test_user_disconnect_parks_the_job_and_stops_the_polling_chain(job):
    """The user disconnected from the host: nothing failed, but the event must
    not reach the handler, or its reconnect backoff would keep polling a host
    the user asked to leave alone. Connecting again resumes the job."""
    pool = MagicMock()
    pool.connect.side_effect = errors.UserDisconnectedError(RuntimeError("disconnected"), "cluster")
    tasker = MagicMock()

    job.process(JOB_EVENT_PROGRESS, tasker, pool)

    job.task_handler.assert_not_called()
    args, kwargs = tasker.set_state.call_args
    assert kwargs["status"] == JOB_STATE_NOTCONNECTED
    assert "Reconnect" in kwargs["traceback"]["[INFO] Disconnected"]
    job.host.delete_password.assert_not_called()


@pytest.mark.parametrize("status", [JOB_STATE_COMPLETED, JOB_STATE_NOTCONNECTED])
def test_a_job_without_a_handler_does_not_connect(job, status, caplog):
    """Nothing would receive the event. Connecting anyway cost Open a
    connection, possibly an SSH handshake on the UI thread, and then dropped
    the event without a word."""
    job.task_handler = None
    job.status = status
    pool = MagicMock()
    tasker = MagicMock()

    with caplog.at_level("WARNING"):
        job.process(JOB_EVENT_PROGRESS, tasker, pool)

    pool.connect.assert_not_called()
    tasker.set_state.assert_not_called()
    assert "has no task handler" in caplog.text


class _Handler:
    """A task handler that records what it receives, like the real ones."""

    def __init__(self, offline_events=None, error=None):
        if offline_events is not None:
            self.offline_events = offline_events
        self.error = error
        self.calls = []

    def __call__(self, caller, uid, action, **kwargs):
        self.calls.append((caller, uid, action, kwargs))
        if self.error:
            raise self.error


class TestOfflineEvents:
    """A handler names the events it serves without a connection. Open
    (COLLECT) reads results that polling already brought to this machine, yet
    it connected first: an SSH handshake on the UI thread, and a refusal when
    the host was disconnected or had no stored password."""

    def test_an_offline_event_is_delivered_without_connecting(self, job):
        job.task_handler = _Handler(offline_events=frozenset({JOB_EVENT_COLLECT}))
        pool = MagicMock()
        tasker = MagicMock()

        job.process(JOB_EVENT_COLLECT, tasker, pool)

        pool.connect.assert_not_called()
        assert job.task_handler.calls == [(tasker, UID, JOB_EVENT_COLLECT, {"client": None})]

    @pytest.mark.parametrize(
        "failure",
        [
            errors.UserDisconnectedError(RuntimeError("disconnected"), "cluster"),
            errors.MissingCredentialsError(ValueError("no password"), "cluster"),
        ],
    )
    def test_an_offline_event_is_not_refused_by_a_connection_that_would_fail(self, job, failure):
        job.status = JOB_STATE_COMPLETED
        job.task_handler = _Handler(offline_events=frozenset({JOB_EVENT_COLLECT}))
        pool = MagicMock()
        pool.connect.side_effect = failure
        tasker = MagicMock()

        job.process(JOB_EVENT_COLLECT, tasker, pool)

        assert len(job.task_handler.calls) == 1
        tasker.set_state.assert_not_called()

    def test_extra_arguments_still_reach_the_handler(self, job):
        job.task_handler = _Handler(offline_events=frozenset({JOB_EVENT_COLLECT}))

        job.process(JOB_EVENT_COLLECT, MagicMock(), MagicMock(), extra="value")

        assert job.task_handler.calls[0][3] == {"client": None, "extra": "value"}

    def test_a_handler_that_declares_nothing_still_connects(self, job):
        # The default keeps today's behaviour: InstanceSegmenter and PUC use the
        # client in collect, and partner handlers have not been reviewed.
        job.task_handler = _Handler()
        pool = MagicMock()

        job.process(JOB_EVENT_COLLECT, MagicMock(), pool)

        pool.connect.assert_called_once_with(job.host)
        assert job.task_handler.calls[0][3] == {"client": pool.connect.return_value}

    def test_other_events_of_an_offline_handler_still_connect(self, job):
        job.task_handler = _Handler(offline_events=frozenset({JOB_EVENT_COLLECT}))
        pool = MagicMock()

        job.process(JOB_EVENT_PROGRESS, MagicMock(), pool)

        pool.connect.assert_called_once_with(job.host)
        assert job.task_handler.calls[0][2] == JOB_EVENT_PROGRESS

    def test_a_failing_offline_handler_is_reported_like_a_connected_one(self, job, caplog):
        job.task_handler = _Handler(offline_events=frozenset({JOB_EVENT_COLLECT}), error=RuntimeError("no file"))

        with caplog.at_level("ERROR"), pytest.raises(RuntimeError, match="no file"):
            job.process(JOB_EVENT_COLLECT, MagicMock(), MagicMock())

        assert f"Failed to send event {JOB_EVENT_COLLECT} to job {UID}" in caplog.text


@pytest.mark.parametrize(
    "module, name",
    [
        ("LBPMSimulationHandler", "LBPMSimulationHandler"),
        ("PoreNetworkExtractorHandler", "PoreNetworkExtractorHandler"),
        ("PoreNetworkKabsREVHandler", "PoreNetworkKabsREVHandler"),
        ("PoreNetworkRemoteWorkflowHandler", "PoreNetworkRemoteWorkflowHandler"),
        ("PoreNetworkSimulationHandler", "PoreNetworkSimulationHandler"),
        ("MonaiLabelServerHandler", "MonaiLabelServerHandler"),
        ("OneResultSlurm", "OneResultSlurmHandler"),
    ],
)
def test_handlers_whose_collect_needs_no_client_declare_it(module, name):
    """Every handler with a registered loader collects from local files only.

    Read from the source rather than imported: some handlers pull in packages
    the unit test environment neither installs nor mocks (SimpleITK).
    """
    import ast

    import commons.remote

    path = Path(commons.remote.__file__).parent / "handlers" / f"{module}.py"
    tree = ast.parse(path.read_text())
    handler_class = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)
    declared = [
        statement.value
        for statement in handler_class.body
        if isinstance(statement, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "offline_events" for t in statement.targets)
    ]

    assert len(declared) == 1, f"{name} does not declare offline_events"
    assert "JOB_EVENT_COLLECT" in ast.unparse(declared[0])
