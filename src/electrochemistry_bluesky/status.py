"""Read the latest k2460 ophyd reading from Tiled; refresh only through QueueServer."""

import argparse
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
from keithley2460_ophyd.exceptions import ValidationError

from .queueserver import Session, load_session

_STATUS_ITEM = {
    "item_type": "plan",
    "name": "count",
    "args": [["k2460"]],
    "kwargs": {"md": {"purpose": "instrument status"}},
}
_BUSY = "run in progress: read the live run in Tiled"


class RunInProgress(Exception):
    """The manager cannot execute an idle status count."""


def refresh_status(address: str, *, api: Any = None, timeout_s: float = 30.0) -> str:
    """Execute a stock count immediately, never add it to the queue."""
    from bluesky_queueserver_api.comm_base import RequestFailedError  # type: ignore[import-untyped]
    from bluesky_queueserver_api.zmq import REManagerAPI  # type: ignore[import-untyped]

    manager = REManagerAPI(zmq_control_addr=address) if api is None else api
    try:
        state = manager.status(reload=True)
        if state.get("worker_environment_exists") is False:
            raise ValidationError("RE Manager environment is closed")
        if state["manager_state"] != "idle" or state.get("re_state", "idle") != "idle":
            raise RunInProgress(_BUSY)
        try:
            response = manager.item_execute(_STATUS_ITEM)
        except RequestFailedError as exc:
            if manager.status(reload=True)["manager_state"] != "idle":
                raise RunInProgress(_BUSY) from exc
            raise ValidationError(str(exc)) from exc
        if not response.get("success"):
            # Close the race between the idle check and item_execute.
            if manager.status(reload=True)["manager_state"] != "idle":
                raise RunInProgress(_BUSY)
            raise ValidationError(response.get("msg", "status count was refused"))
        item_uid = response["item"]["item_uid"]
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if manager.status(reload=True)["manager_state"] == "idle":
                items = manager.history_get()["items"]
                result = next(
                    (i["result"] for i in reversed(items) if i["item_uid"] == item_uid), None
                )
                if result is not None:
                    if result["exit_status"] != "completed":
                        raise ValidationError(f"status count failed: {result.get('msg', result)}")
                    uids = result.get("run_uids", [])
                    if len(uids) != 1:
                        raise ValidationError("status count produced no unique run uid")
                    return str(uids[0])
            time.sleep(0.1)
        raise TimeoutError(f"status count did not finish within {timeout_s:g} s")
    finally:
        if api is None:
            manager.close()


def status_catalog(session: Session) -> Any:
    """Connect as a reader; never start a server or open the instrument."""
    try:
        from tiled.client import from_uri
    except ImportError as exc:
        raise ValidationError("oe-status needs the tiled extra installed") from exc

    settings = session.tiled
    if not settings:
        raise ValidationError("the session has no Tiled store")
    key: str | None
    if settings.get("local"):
        directory = session.data_dir / "tiled"
        server = json.loads((directory / "server.json").read_text())
        uri, key = server["uri"], (directory / "api-key").read_text().strip()
    else:
        uri = settings["uri"]
        key_env = settings.get("api_key_env")
        key = os.environ.get(key_env) if key_env else None
        if key_env and not key:
            raise ValidationError(f"Tiled API key environment variable {key_env} is not set")
    return from_uri(uri, api_key=key, timeout=settings.get("timeout_s", 10.0))


def latest_status(catalog: Any, *, run_uid: str | None = None) -> dict[str, Any]:
    """Choose by timestamp, including stores that return table rows out of order."""
    runs = [(run_uid, catalog[run_uid])] if run_uid else catalog.sort(("start.time", -1)).items()
    for uid, run in runs:
        start = run.metadata["start"]
        plan = start.get("plan_name")
        stream_name = (
            "baseline" if plan == "run_sequence" else "primary" if plan == "count" else None
        )
        if stream_name is None or stream_name not in run:
            continue
        table = run[stream_name].read()
        keys = [key for key in table if key.startswith("k2460_")]
        if not keys or len(table["time"]) == 0:
            continue
        times = np.asarray(table["time"]).tolist()
        ok = (
            [bool(v) for v in np.asarray(table["k2460_read_ok"]).tolist()]
            if "k2460_read_ok" in table
            else [True] * len(times)
        )
        # A failed end read leaves a placeholder (read_ok false): show the newest
        # real reading and say that a later read failed.
        valid = [i for i in range(len(times)) if ok[i]]
        if not valid:
            continue
        index = max(valid, key=times.__getitem__)
        failed = [times[i] for i in range(len(times)) if not ok[i] and times[i] > times[index]]
        data = {key.removeprefix("k2460_"): np.asarray(table[key])[index].item() for key in keys}
        phase = ""
        if stream_name == "baseline":
            phase = "start" if times[index] == min(times) else "end"
        configuration = (
            getattr(run[stream_name], "metadata", {}).get("configuration", {}).get("k2460", {})
        )
        settings = {
            key.removeprefix("k2460_"): value
            for key, value in configuration.get("data", {}).items()
        }
        return {
            "uid": uid,
            "plan": plan,
            "phase": phase,
            "time": float(times[index]),
            "data": data,
            "settings": settings,
            "failed_read_time": max(failed) if failed else None,
        }
    raise ValidationError("no k2460 instrument reading in Tiled")


def format_status(reading: Mapping[str, Any]) -> str:
    data = reading["data"]
    age = max(0.0, time.time() - reading["time"])
    title = f"{reading['uid']} | {reading['plan']} {reading['phase']} | age {age:.1f} s"
    groups = {
        "output": ("output_on", "output_off_highz"),
        "runtime": ("runtime_loaded", "runtime_state", "model_state", "model_block"),
        "data": (
            "records",
            "acked",
            "unread_records",
            "defbuffer1_n",
            "defbuffer2_n",
            "eventlog_count",
        ),
    }
    settings = reading.get("settings", {})
    setting_keys = (
        "source_func",
        "source_offmode",
        "measure_func",
        "measure_sense",
        "terminals",
        "digio_modes",
        "start_edge",
        "serial_number",
        "firmware",
    )
    warning = []
    if reading.get("failed_read_time") is not None:
        warning = [
            f"WARNING: a later status read failed ({time.time() - reading['failed_read_time']:.1f}"
            " s ago); this is the newest successful reading"
        ]
    return "\n".join(
        [
            title.strip(),
            *warning,
            "settings: "
            + ", ".join(
                # Sense belongs to the active measure function (current, between runs).
                f"{key}={settings.get(key, 'unknown')}"
                + (" (active measure function)" if key == "measure_sense" else "")
                for key in setting_keys
            ),
            *(
                f"{name}: " + ", ".join(f"{key}={data.get(key, 'unknown')}" for key in keys)
                for name, keys in groups.items()
            ),
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", default=os.environ.get("OE_SESSION"), required=False)
    parser.add_argument(
        "--refresh", action="store_true", help="execute count through the idle RE Manager"
    )
    parser.add_argument(
        "--zmq", default=os.environ.get("QSERVER_ZMQ_CONTROL_ADDRESS", "tcp://127.0.0.1:60615")
    )
    args = parser.parse_args(argv)
    if not args.session:
        parser.error("set OE_SESSION or --session")
    try:
        session = load_session(Path(args.session).expanduser())
        uid = refresh_status(args.zmq) if args.refresh else None
        catalog = status_catalog(session)
        # Tiled is asynchronous. A refresh must show its own run, never an old reading.
        deadline = time.monotonic() + 30.0
        while True:
            try:
                reading = latest_status(catalog, run_uid=uid)
                break
            except (KeyError, ValidationError):
                if uid is None or time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)
        print(format_status(reading))
        return 0
    except RunInProgress as exc:
        print(exc)
        return 2
    except (ValidationError, OSError, ValueError, KeyError, TimeoutError) as exc:
        print(f"oe-status: {exc}")
        return 1
