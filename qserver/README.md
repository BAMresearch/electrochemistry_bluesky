# QueueServer session for the K2460 sequencer

The RE Manager worker owns the 2460 for the whole session: do not run a
notebook against the instrument at the same time. Every queued run is one
run-sheet row, validated against the session limits when it is enqueued and
again when it runs; the plan refuses a sheet that changed in between. The
session file fixes the set-up and limits; loading it is the confirmation for
every run in the session. The operator procedure is in `docs/user/operation.md`.

```sh
uv sync --locked --extra visa --extra queueserver
redis-server &                                   # once per machine
cp qserver/session-k2460.example.toml ~/k2460-session.toml   # review every value
OE_SESSION=~/k2460-session.toml uv run --locked start-re-manager \
  --startup-dir qserver/startup \
  --existing-plans-devices ~/k2460-data/existing_plans_and_devices.yaml \
  --user-group-permissions qserver/startup/user_group_permissions.yaml
```

`qserver/start-k2460-re-manager.sh ~/k2460-session.toml` does the redis and
RE Manager steps in one command (after `uv sync` and the session copy).

`qserver/start-k2460-dashboard.sh ~/k2460-session.toml` starts the read-only
event-timeline dashboard for the session's local Tiled
([Dashboard](../docs/user/operation.md#dashboard)).

In another terminal:

```sh
uv run --locked oe-validate runs.xlsx --session ~/k2460-session.toml   # every row; no I/O
uv run --locked qserver environment open        # sets HIGH-Z; connect cells after this
uv run --locked oe-enqueue runs.xlsx example-rest example-pulse-train \
  --session ~/k2460-session.toml                 # validates, prints a summary per run
uv run --locked qserver queue start
uv run --locked qserver status
```

`qserver re abort` stops the current run: the Flyer aborts, drains and the
file keeps outcome `aborted`. Queue `recover_sequencer` before the next run if
the worker reports an error, and `archive_retained` after a host crash (it
saves the 2460's unread records in `data_dir`). Run files go to the session's
`data_dir` (SWMR: open them read-only from a notebook while they are written).
Only `run_from_sheet`, `recover_sequencer` and `archive_retained` are permitted
(`startup/user_group_permissions.yaml`); no namespace function may be executed.

`qserver/session-simulator.toml` runs the same flow on the synthetic cell;
`tests/contract/test_queueserver_manager.py` does that against a real RE
Manager and redis.

## Instrument status

Every `run_sequence` run includes a standard `baseline` stream with the
`k2460` reading at start and end, plus instrument configuration in its descriptor.
The baseline is copied to Tiled and to `entry/instrument/baseline` in the run file;
configuration is saved under `entry/instrument/configuration`. During a run,
read the live `readout` stream for progress.

Between runs, execute the stock Bluesky `count` plan immediately:

```sh
qserver queue execute plan '{"name": "count", "args": [["k2460"]], "kwargs": {"md": {"purpose": "instrument status"}}}'
```

This uses the worker's staged connection, changes no instrument settings and
creates a Tiled run without an HDF5 file. The manager refuses it while busy.

`oe-status --session session.toml` (or `OE_SESSION`) prints the latest reading
from the session's Tiled store, including its run, phase, age and the
instrument settings (off mode, terminals, sense, line modes, START edge). If a
later read failed (`read_ok` false), it shows the newest real reading and a
warning. It needs only
read access to Tiled. With `--refresh`, it first executes that `count` through
the idle manager and waits for its Tiled reading. Use `--zmq` or
`QSERVER_ZMQ_CONTROL_ADDRESS` for a remote manager; the default is
`tcp://127.0.0.1:60615`. It never opens an instrument connection. A local Tiled
store must already be served by the session or `oe-tiled`.
