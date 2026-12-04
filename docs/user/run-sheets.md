# Run sheets

A run sheet is an Excel workbook with one row per run. `oe-template runs.xlsx`
writes one example of every protocol and an R5 series of pulse rows; the README
sheet and the header tooltips describe every column. Only the settings of a run
belong in the sheet. Limits, wiring and the instrument belong in the
[session file](sessions.md).

## The essentials

- `measurement_id`: a unique name; it also names the run file. Put `#` in front
  to skip a row.
- `protocol`: one of

  | Protocol | What it does |
  |---|---|
  | `rest` | Zero current for `rest_s`; measures the open-circuit voltage |
  | `soc_position` | Constant current until `target_v` (or `max_step_s`), optionally a voltage hold, then a rest |
  | `pulse_train` | A rest, then `repeats` × (pulse, rest), all pulses in one direction |
  | `bipolar_pulse` | A rest, then `repeats` × (pulse, rest, opposite pulse, rest) |
  | `cycling` | `cycles` × (charge to `v_high`, rest, discharge to `v_low`, rest), optional CV hold |

- **Sign:** a positive current raises the cell voltage (`charge`), a negative
  current lowers it (`discharge`). Which electrode reaction that is depends on
  how the cell is connected (see [At the instrument](operation.md)).
  `pulse_train` and `soc_position` take a signed `current_a`; `start_with` and
  `cv_after` take `charge` or `discharge`, or your own words for them (such as
  `sodiation` or `delithiation`) if the session defines them
  ([Direction words](sessions.md#direction-words)).
- `start_mode`: `immediate`, or `external` to wait for a START pulse on the
  2460's digital input (see [At the instrument](operation.md#external-start)).
- `trigger_each_pulse` (`pulse_train` only): `yes` makes every pulse wait for a
  START edge (see [One trigger per pulse](#one-trigger-per-pulse)). Blank or
  `no`: the 2460 runs the whole train on its own clock.
- Sampling: each step samples every `fast_interval_s` (default 6 ms for pulses)
  for its first `fast_window_s`, then every `interval_s`.

## Examples

For a hypothetical 0.6 mAh cell (1C = 600 µA) with a 0.005–0.2 V working
range. The values only illustrate the columns:

| measurement_id | protocol | settings |
|---|---|---|
| cell01-discharge | soc_position | current_a −6e-5, target_v 0.005, max_step_s 50400, rest_s 1800, interval_s 1 |
| cell01-chg-pulse | pulse_train | current_a 6e-3 (10C), pulse_s 1, rest_s 60, repeats 540, fast_window_s 1, interval_s 0.25, v_high 0.2, start_mode external |
| cell01-dis-pulse | pulse_train | current_a −6e-3, pulse_s 1, rest_s 300, repeats 540, fast_window_s 1, interval_s 0.25, rest_end_v 0.005 |
| cell01-cycle | cycling | current_a 3e-5, v_low 0.005, v_high 0.2, cycles 1, start_with charge, cv_i_abs_min_a 6e-6, cv_after discharge, rest_s 1800, max_step_s 72000, interval_s 1 |

## Ending a pulse run

A pulse train stops when a pulse reaches `v_high` or `v_low`, so `repeats` is
only an upper bound. The 2460 checks that threshold on the voltage **under
load**, which at high rates includes a large IR drop.

`rest_end_v` ends the run on the **relaxed** voltage instead. The last second
of each rest becomes a separate check, and the run stops when the voltage there
is below `rest_end_v` (discharge pulses) or above it (charge pulses); a reading
exactly equal to it does not stop the run. Under load, only `v_low` / `v_high`
(if set) and the session window apply, so the session window must allow the
excursion of the loaded voltage. For long rests only near the end, use two
rows: one with short rests and an earlier `rest_end_v`, then one with long
rests and the final `rest_end_v` (`cell01-dis-pulse` above ends at 5 mV after a
5 min rest). The queue goes on to the next row after such a stop.

## One trigger per pulse

For measurements synchronised with another instrument (a beamline detector),
a `pulse_train` row with `trigger_each_pulse` `yes` waits before every pulse
for an edge on the 2460's START input (line 6):

1. The run starts with the pre-rest at 0 A (output on), then waits.
2. On the edge the pulse starts (within a few ms) and lasts `pulse_s`. The
   LOAD line (line 3) is high during the pulse.
3. The rest follows on the 2460's own timing, `rest_end_v` is checked in its
   last second, and the 2460 waits at 0 A for the next edge.

The 2460 times the pulse and the rest itself, so only the pulse start depends
on the trigger. It reacts only to edges that arrive while it waits; earlier
edges are ignored, and that cycle starts at the edge after them. Send the
triggers at least `pulse_s` + `rest_s` + about 1 s apart. The wait is not
sampled and has no time limit: stop the run from the queue if the triggers stop
coming. The run's planned duration does not include the waits.

Use `start_mode` `immediate`. With `external`, one edge starts the pre-rest and
the next edge the first pulse. The pre-rest of such a row is sampled at
`interval_s` only, so the row fits the 2460 (59 blocks for the beamtime pulse
rows, 61 with an external start).

## How much fits in one run

The 2460 builds each run as a *trigger model* of at most 63 blocks. Repeats do
not cost blocks (the instrument counts them itself), but every step and every
change of sampling rate does. `oe-validate` reports the block count and refuses
a row that does not fit. In practice:

- `rest`, `soc_position` and single cycles fit. A `pulse_train` usually fits,
  but not always: each step sampled at two rates costs about 14 blocks, and
  `rest_end_v` and an external start add more. For example, 1 s pulses with
  3 s rests, `rest_end_v` and an external start need 65 blocks.
- A `bipolar_pulse` row fits only when `fast_window_s` is at least `pulse_s`
  and `rest_s`, so every step samples at one rate. Otherwise use one
  `pulse_train` row per direction.

A run holds at most 1,000,000 readings. A fitting `bipolar_pulse` row uses
2 × (⌈`pulse_s` / `fast_interval_s`⌉ + ⌈`rest_s` / `fast_interval_s`⌉)
readings per repeat (368 for 0.1 s / 1 s at 6 ms). The largest `repeats`
accepted, with a 1 s `pre_rest_s`:

| pulse_s / rest_s | fast_interval_s 0.006 | fast_interval_s 0.05 |
|---|---|---|
| 0.1 s / 1 s | 2,716 | 22,726 |
| 1 s / 1 s | 1,496 | 12,499 |
| 1 s / 10 s | 272 | 2,272 |
| 1 s / 60 s | 49 | 409 |
| 10 s / 60 s | 42 | 357 |
| 60 s / 60 s | 24 | 208 |
| 100 s / 100 s | 14 | 124 |

At 6 ms the buffer is full after about 1.7 h of running, at 50 ms after about
14 h. `fast_interval_s` must be below `interval_s`; for 0.1 s or coarser, also
raise `interval_s` (for example to 0.25). A `pulse_train` row samples fast
only for the first `fast_window_s` of each pulse and rest, so it reaches far
more repeats: `cell01-chg-pulse` above uses about 570 readings per repeat.
Every run must also fit the session's `max_duration_s` and `max_records`.

## Validate before the experiment

```sh
oe-validate runs.xlsx --session my-session.toml          # every row
oe-validate runs.xlsx cell01-dis-pulse --session my-session.toml
```

One line per row: protocol, start mode, duration, maximum readings, trigger
blocks and integration time (NPLC). Fix every `FAIL` line. Validation needs no
instrument. `oe-enqueue` repeats the same checks and queues nothing if any
named row fails.

**Do not edit the sheet after its runs are queued:** a queued run refuses to
start if the file has changed since it was enqueued (it compares a checksum).
Edit, then enqueue again.
