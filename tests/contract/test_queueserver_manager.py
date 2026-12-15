"""A real RE Manager on qserver/startup with the simulator session (needs redis-server)."""

import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("bluesky_queueserver")
from bluesky_queueserver_api import BPlan  # noqa: E402
from bluesky_queueserver_api.zmq import REManagerAPI  # noqa: E402

from electrochemistry_bluesky.queueserver import enqueue, load_session, queue_items  # noqa: E402
from electrochemistry_bluesky.run_file import read_run_file  # noqa: E402
from electrochemistry_bluesky.run_sheet import make_template, write_run_sheet  # noqa: E402

QSERVER = Path(__file__).parents[2] / "qserver"
REDIS = shutil.which("redis-server")
if REDIS is None and os.environ.get("OE_REQUIRE_REDIS") == "1":
    # CI sets this, so a missing redis fails instead of skipping the RE Manager tests.
    pytest.fail("OE_REQUIRE_REDIS=1 but redis-server is not installed", pytrace=False)
pytestmark = [
    pytest.mark.queueserver,
    pytest.mark.skipif(REDIS is None, reason="redis-server not installed"),
]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait(condition, timeout, what):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if condition():
                return
        except Exception:
            pass
        time.sleep(0.2)
    raise TimeoutError(what)


@pytest.fixture
def manager(tmp_path, request):
    # Simulator speed ("1.0" = real time), or "tiled" for a local Tiled store at full speed.
    param = getattr(request, "param", "inf")
    speed, tiled = ("inf", "\n[tiled]\nlocal = true\n") if param == "tiled" else (param, "")
    redis_port, control, info = free_port(), free_port(), free_port()
    redis = subprocess.Popen(
        # Own --dir: redis loads dump.rdb from its working directory, and the
        # bench start script keeps one (the live queue) in the repository root.
        [
            REDIS,
            "--port",
            str(redis_port),
            "--save",
            "",
            "--appendonly",
            "no",
            "--dir",
            str(tmp_path),
        ],
        stdout=subprocess.DEVNULL,
    )
    session_file = tmp_path / "session.toml"
    session_file.write_text(
        (QSERVER / "session-simulator.toml")
        .read_text()
        .replace('"~/k2460-data/qserver-sim"', repr(str(tmp_path / "data")))
        .replace("sim_speed = 10.0", f"sim_speed = {speed}")
        + tiled
    )
    log = (tmp_path / "manager.log").open("w")
    process = subprocess.Popen(
        [
            str(Path(sys.executable).parent / "start-re-manager"),
            "--startup-dir",
            str(QSERVER / "startup"),
            "--existing-plans-devices",
            str(tmp_path / "existing_plans_and_devices.yaml"),
            "--update-existing-plans-devices",
            "ENVIRONMENT_OPEN",
            "--user-group-permissions",
            str(QSERVER / "startup" / "user_group_permissions.yaml"),
            "--redis-addr",
            f"localhost:{redis_port}",
            "--zmq-control-addr",
            f"tcp://127.0.0.1:{control}",
            "--zmq-info-addr",
            f"tcp://127.0.0.1:{info}",
        ],
        env={**os.environ, "OE_SESSION": str(session_file)},
        # Own process group: the manager and worker are spawned children that
        # outlive start-re-manager unless the whole group is stopped.
        start_new_session=True,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    api = REManagerAPI(zmq_control_addr=f"tcp://127.0.0.1:{control}", timeout_recv=5)
    try:
        wait(lambda: api.status(reload=True)["manager_state"] == "idle", 60, "RE Manager start")
        yield api, load_session(session_file), f"tcp://127.0.0.1:{control}"
    finally:
        try:
            if api.status(reload=True)["worker_environment_exists"]:
                api.environment_close()
                api.wait_for_idle(timeout=30)
            api.manager_stop()
            process.wait(timeout=30)
        except Exception:
            pass
        api.close()
        try:
            stop_group(process.pid)
        finally:
            redis.terminate()
            redis.wait(timeout=10)
            log.close()
        survivors = group_members(process.pid)
        assert not survivors, f"RE Manager processes survived the test: {survivors}"


def group_members(pgid):
    """Live (non-zombie) processes of a process group, as ``pid state command`` lines."""
    if sys.platform.startswith("linux"):
        # An exited child that init has not reaped yet stays a zombie (state Z) in
        # the group, holding nothing; CI runners reap such orphans late.
        members = []
        for stat in Path("/proc").glob("[0-9]*/stat"):
            try:
                comm_end = (text := stat.read_text()).rindex(")")
            except (OSError, ValueError):
                continue
            state, _, group = text[comm_end + 2 :].split()[:3]
            if int(group) == pgid and state != "Z":
                members.append(f"{stat.parent.name} {state} {text[: comm_end + 1]}")
        return members
    # pgrep, not killpg(pgid, 0): macOS answers EPERM for a group of exited processes.
    result = subprocess.run(["pgrep", "-l", "-g", str(pgid)], capture_output=True, text=True)
    return result.stdout.splitlines() if result.returncode == 0 else []


def group_alive(pgid):
    return bool(group_members(pgid))


def stop_group(pgid):
    """Stop every process start-re-manager spawned, gracefully first."""
    for sig, grace in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        if not group_alive(pgid):
            return
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return
        deadline = time.monotonic() + grace
        while group_alive(pgid) and time.monotonic() < deadline:
            time.sleep(0.1)


def test_enqueued_row_runs_in_the_worker_and_writes_its_file(manager, tmp_path):
    api, session, address = manager
    api.environment_open()
    api.wait_for_idle(timeout=120)
    assert api.status()["worker_environment_exists"]
    allowed = api.plans_allowed()["plans_allowed"]
    assert set(allowed) == {"count", "run_from_sheet", "recover_sequencer", "archive_retained"}
    from electrochemistry_bluesky.status import refresh_status

    uid = refresh_status(address, api=api)
    assert uid in api.history_get()["items"][-1]["result"]["run_uids"]
    assert api.history_get()["items"][-1]["result"]["exit_status"] == "completed"
    assert not list(session.data_dir.glob("*.h5"))
    assert not api.queue_get()["items"]
    sheet = make_template(tmp_path / "runs.xlsx")
    enqueue(queue_items(session, sheet, ["example-rest"], show=lambda _: None), address, api=api)
    api.queue_start()
    api.wait_for_idle(timeout=120)
    history = api.history_get()["items"]
    assert history[-1]["result"]["exit_status"] == "completed", history[-1]["result"]
    files = list((tmp_path / "data").rglob("*.h5"))
    assert len(files) == 1
    saved = read_run_file(files[0])
    assert saved["run"]["outcome"] == "completed"
    assert saved["run_sheet_row"]["measurement_id"] == "example-rest"


def test_a_relaxed_cutoff_lets_the_queue_run_the_next_row(manager, tmp_path):
    """Two-row relaxed end: the first row stops on rest_end_v, the second still runs."""
    api, session, address = manager
    api.environment_open()
    api.wait_for_idle(timeout=120)
    # Simulator cell: relaxed at about 0.1 V, so 0.2 V stops at the first check.
    row = dict(protocol="pulse_train", current_a=-1e-3, pulse_s=0.1, rest_s=3, pre_rest_s=1)
    sheet = write_run_sheet(
        tmp_path / "runs.xlsx",
        [
            dict(row, measurement_id="sod-early", repeats=5, rest_end_v=0.2),
            dict(row, measurement_id="sod-late", repeats=2, rest_end_v=0.05),
        ],
    )
    items = queue_items(session, sheet, ["sod-early", "sod-late"], show=lambda _: None)
    enqueue(items, address, api=api)
    api.queue_start()
    api.wait_for_idle(timeout=120)
    history = api.history_get()["items"]
    assert [h["result"]["exit_status"] for h in history[-2:]] == ["completed", "completed"]
    assert api.queue_get()["items"] == []
    outcomes = {}
    for path in (tmp_path / "data").rglob("*.h5"):
        saved = read_run_file(path)
        outcomes[saved["run_sheet_row"]["measurement_id"]] = saved["run"]["outcome"]
    assert outcomes == {"sod-early": "stopped_cutoff", "sod-late": "completed"}


@pytest.mark.parametrize("manager", ["1.0"], indirect=True)
def test_pause_immediate_abort_recover_and_run_again(manager, tmp_path):
    """The operator guide's stop procedure: pause immediate, abort, recover_sequencer."""
    api, session, address = manager
    api.environment_open()
    api.wait_for_idle(timeout=120)
    sheet = make_template(tmp_path / "runs.xlsx")  # example-rest lasts 10 s at speed 1
    items = queue_items(session, sheet, ["example-rest"], show=lambda _: None)
    enqueue(items, address, api=api)
    api.queue_start()
    # The run opens (and its file appears) only after prepare; a pause before
    # that aborts the plan with no run. On a slow runner prepare takes seconds.
    wait(lambda: any((tmp_path / "data").rglob("*.h5")), 60, "run start")
    time.sleep(2)
    with pytest.raises(Exception, match="(?i)(execut|running|idle|busy)"):
        api.item_execute(BPlan("count", ["k2460"]))
    api.re_pause(option="immediate")
    wait(lambda: api.status(reload=True)["manager_state"] == "paused", 30, "pause")
    api.re_abort()
    api.wait_for_idle(timeout=60)
    assert api.history_get()["items"][-1]["result"]["exit_status"] == "aborted"
    (aborted,) = (tmp_path / "data").rglob("*.h5")
    assert read_run_file(aborted)["run"]["outcome"] == "aborted"
    # QueueServer returns an aborted plan to the front of the queue: remove it,
    # recover first, then run the row again.
    queue = api.queue_get()["items"]
    assert [i["name"] for i in queue] == ["run_from_sheet"]
    api.item_remove(pos="front")
    api.item_add(BPlan("recover_sequencer"), pos="front")
    time.sleep(1.1)  # run files are named to the second
    enqueue(items, address, api=api)
    api.queue_start()
    api.wait_for_idle(timeout=120)
    results = [item["result"]["exit_status"] for item in api.history_get()["items"][-2:]]
    assert results == ["completed", "completed"], [
        i["result"].get("msg") for i in api.history_get()["items"]
    ]
    rerun = [f for f in (tmp_path / "data").rglob("*.h5") if f != aborted]
    assert read_run_file(rerun[0])["run"]["outcome"] == "completed"


@pytest.mark.parametrize("manager", ["tiled"], indirect=True)
def test_the_worker_keeps_a_local_tiled_store_and_stops_its_server(manager, tmp_path):
    pytest.importorskip("tiled")
    from electrochemistry_bluesky.tiled_store import open_tiled_store

    api, session, address = manager
    api.environment_open()
    api.wait_for_idle(timeout=120)
    store = session.data_dir / "tiled"
    assert (store / "server.json").exists()  # the worker started the server
    sheet = make_template(tmp_path / "runs.xlsx")
    enqueue(queue_items(session, sheet, ["example-rest"], show=lambda _: None), address, api=api)
    api.queue_start()
    api.wait_for_idle(timeout=120)
    assert api.history_get()["items"][-1]["result"]["exit_status"] == "completed"
    api.environment_close()
    api.wait_for_idle(timeout=60)
    # Closing the environment ends the worker, and with it the server.
    deadline = time.monotonic() + 20
    while (store / "server.json").exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not (store / "server.json").exists()
    saved = read_run_file(next((session.data_dir).rglob("*.h5")))
    reopened = open_tiled_store(session.tiled, session.data_dir)
    try:
        run = reopened.client[saved["provenance"]["bluesky_uid"]]
        assert run.metadata["start"]["measurement_id"] == "example-rest"
        assert len(run["readout"].read()["t_s"]) == len(saved["readout"]["t_s"])
    finally:
        reopened.close()
