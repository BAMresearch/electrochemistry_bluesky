"""oe-status reads Tiled and refreshes through item_execute only."""

from types import SimpleNamespace

import numpy as np
import pytest
from keithley2460_ophyd.exceptions import ValidationError

from electrochemistry_bluesky import status


class Stream:
    def __init__(self, rows):
        self.rows = {
            key: np.array([row[key] for row in rows]) for key in rows[0] if key != "seq_num"
        }
        self.metadata = {
            "configuration": {
                "k2460": {
                    "data": {
                        "k2460_source_offmode": "smu.OFFMODE_HIGHZ",
                        "k2460_measure_sense": "smu.SENSE_2WIRE",
                    }
                }
            }
        }

    def read(self):
        return self.rows


class Run(dict):
    def __init__(self, plan, stream, rows):
        super().__init__({stream: Stream(rows)})
        self.metadata = {"start": {"plan_name": plan}}


class Catalog(dict):
    def sort(self, ordering):
        assert ordering == ("start.time", -1)
        return self


def catalog(plan="run_sequence"):
    stream = "baseline" if plan == "run_sequence" else "primary"
    return Catalog(
        run=Run(
            plan,
            stream,
            [
                {"time": 200.0, "seq_num": 2, "k2460_output_on": False, "k2460_records": 40},
                {"time": 100.0, "seq_num": 1, "k2460_output_on": False, "k2460_records": 0},
            ],
        )
    )


@pytest.mark.parametrize("plan", ["count", "run_sequence"])
def test_latest_reading_uses_timestamp_and_describes_its_origin(plan):
    reading = status.latest_status(catalog(plan))
    assert reading["data"]["records"] == 40
    assert reading["phase"] == ("end" if plan == "run_sequence" else "")
    output = status.format_status(reading)
    assert "run | " + plan in output and "age " in output
    assert all(group + ":" in output for group in ("output", "runtime", "data", "settings"))
    assert "source_offmode=smu.OFFMODE_HIGHZ" in output and "WARNING" not in output
    assert "measure_sense=smu.SENSE_2WIRE (active measure function)" in output


def test_failed_end_read_placeholder_is_not_shown_as_state():
    run = Run(
        "run_sequence",
        "baseline",
        [
            {"time": 200.0, "k2460_read_ok": False, "k2460_output_on": False, "k2460_records": -1},
            {"time": 100.0, "k2460_read_ok": True, "k2460_output_on": False, "k2460_records": 0},
        ],
    )
    reading = status.latest_status(Catalog(run=run))
    assert reading["data"]["records"] == 0 and reading["phase"] == "start"
    assert reading["failed_read_time"] == 200.0
    assert "WARNING: a later status read failed" in status.format_status(reading)


class Manager:
    def __init__(self, busy=False, result="completed"):
        self.busy, self.result, self.executed = busy, result, []

    def status(self, **kwargs):
        return {"manager_state": "executing_queue" if self.busy else "idle", "re_state": "idle"}

    def item_execute(self, item):
        self.executed.append(item)
        return {"success": True, "item": {"item_uid": "item"}}

    def history_get(self):
        return {
            "items": [
                {"item_uid": "item", "result": {"exit_status": self.result, "run_uids": ["run"]}}
            ]
        }


def test_refresh_executes_stock_count_without_queuing():
    manager = Manager()
    assert status.refresh_status("tcp://manager:123", api=manager) == "run"
    assert manager.executed == [
        {
            "item_type": "plan",
            "name": "count",
            "args": [["k2460"]],
            "kwargs": {"md": {"purpose": "instrument status"}},
        }
    ]


def test_busy_manager_is_not_mutated():
    manager = Manager(busy=True)
    with pytest.raises(status.RunInProgress, match="run in progress: read the live run in Tiled"):
        status.refresh_status("tcp://manager:123", api=manager)
    assert not manager.executed


def test_refresh_reports_count_failure():
    with pytest.raises(ValidationError, match="count failed"):
        status.refresh_status("tcp://manager:123", api=Manager(result="failed"))


def test_refresh_timeout(monkeypatch):
    manager = Manager()
    manager.history_get = lambda: {"items": []}
    with pytest.raises(TimeoutError):
        status.refresh_status("tcp://manager:123", api=manager, timeout_s=0)


def test_plain_cli_never_contacts_manager(monkeypatch, capsys):
    monkeypatch.setattr(status, "load_session", lambda _: object())
    monkeypatch.setattr(status, "status_catalog", lambda _: catalog())
    monkeypatch.setattr(status, "refresh_status", lambda _: pytest.fail("must be read only"))
    assert status.main(["--session", "synthetic.toml"]) == 0
    assert "records=40" in capsys.readouterr().out


def test_cli_refresh_uses_environment_address_and_its_own_run(monkeypatch, capsys):
    addresses = []
    monkeypatch.setenv("OE_SESSION", "synthetic.toml")
    monkeypatch.setenv("QSERVER_ZMQ_CONTROL_ADDRESS", "tcp://remote:123")
    monkeypatch.setattr(status, "load_session", lambda _: object())
    monkeypatch.setattr(status, "status_catalog", lambda _: catalog("count"))
    monkeypatch.setattr(
        status, "refresh_status", lambda address: addresses.append(address) or "run"
    )
    assert status.main(["--refresh"]) == 0
    assert addresses == ["tcp://remote:123"]
    assert "count" in capsys.readouterr().out
    assert status.main(["--refresh", "--zmq", "tcp://override:321"]) == 0
    assert addresses[-1] == "tcp://override:321"


def test_cli_busy_exit_2(monkeypatch, capsys):
    monkeypatch.setattr(status, "load_session", lambda _: object())

    def busy(_):
        raise status.RunInProgress(status._BUSY)

    monkeypatch.setattr(status, "refresh_status", busy)
    monkeypatch.setattr(status, "status_catalog", lambda _: pytest.fail("busy refresh stops"))
    assert status.main(["--session", "synthetic.toml", "--refresh"]) == 2
    assert capsys.readouterr().out.strip() == status._BUSY


def test_cli_empty_catalog_reports_no_reading(monkeypatch, capsys):
    monkeypatch.setattr(status, "load_session", lambda _: object())
    monkeypatch.setattr(status, "status_catalog", lambda _: Catalog())
    assert status.main(["--session", "synthetic.toml"]) == 1
    assert "no k2460 instrument reading" in capsys.readouterr().out


def test_tiled_reader_connects_without_starting_a_server(tmp_path, monkeypatch):
    tiled_client = pytest.importorskip("tiled.client")

    directory = tmp_path / "tiled"
    directory.mkdir()
    (directory / "server.json").write_text('{"uri":"http://reader:8080"}')
    (directory / "api-key").write_text("synthetic-key\n")
    calls = []
    monkeypatch.setattr(tiled_client, "from_uri", lambda uri, **kwargs: calls.append((uri, kwargs)))
    status.status_catalog(SimpleNamespace(data_dir=tmp_path, tiled={"local": True}))
    assert calls == [("http://reader:8080", {"api_key": "synthetic-key", "timeout": 10.0})]


def test_refresh_busy_race_is_reported_without_retry():
    from bluesky_queueserver_api.comm_base import RequestFailedError

    manager = Manager()

    def reject(item):
        manager.executed.append(item)
        manager.busy = True
        raise RequestFailedError("item_execute", {"msg": "busy"})

    manager.item_execute = reject
    with pytest.raises(status.RunInProgress, match="run in progress"):
        status.refresh_status("tcp://manager:123", api=manager)
    assert len(manager.executed) == 1
