"""Excel run sheets for finite sequences; loading never accesses hardware.

Install the ``experiment`` extra to read or create workbooks. Limits, wiring,
output-off mode and hardware approval belong to the notebook/session.
"""

import argparse
import math
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Literal

from keithley2460_ophyd.backend import SequenceRequest
from keithley2460_ophyd.exceptions import ValidationError
from keithley2460_ophyd.models import SafetyLimits, Sampling, Sequence, validate

from .builders import (
    DEFAULT_FAST_INTERVAL_S,
    bipolar_pulse_sequence,
    cycling_sequence,
    log_repeats,
    pulse_train_sequence,
    renard_series,
    rest_step,
    soc_position_sequence,
    two_phase_sampling,
)


@dataclass(frozen=True, slots=True)
class RunSpec:
    measurement_id: str
    sequence: Sequence
    start_mode: Literal["immediate", "external"]
    sample_id: str | None
    notes: str | None
    row_number: int
    row: Mapping[str, object]


@dataclass(frozen=True)
class RunRequest(SequenceRequest):
    """A device request plus the experiment provenance the run file records.

    The device backend uses only the ``SequenceRequest`` fields; ``run_sequence``
    writes the others into the RunStart document.
    """

    sample_id: str | None = None
    notes: str | None = None
    run_sheet_row: Mapping[str, object] = dataclass_field(default_factory=dict)

    @classmethod
    def from_run_spec(cls, spec: RunSpec, limits: SafetyLimits) -> "RunRequest":
        return cls(
            spec.measurement_id,
            spec.sequence,
            limits,
            spec.start_mode,
            spec.sample_id,
            spec.notes,
            dict(spec.row),
        )


# These descriptions form the template's description row and README sheet. They
# say what each value does, so a reader can check their understanding of it.
_COLUMNS = {
    "measurement_id": "Unique run name (text). Rows whose first cell starts with # are skipped.",
    "protocol": "What to run: pulse_train, bipolar_pulse, cycling, soc_position or rest. "
    "bipolar_pulse fits the 2460 (63 trigger blocks) only when fast_window_s is at least "
    "pulse_s and rest_s; otherwise use one pulse_train row per direction.",
    "start_mode": "immediate: start when the notebook arms the run. external: wait for the "
    "hardware start trigger. Blank = immediate.",
    "trigger_each_pulse": "pulse_train only: yes = every pulse waits at 0 A for an edge on "
    "the START input (one beamline trigger per pulse + rest cycle); the 2460 times the pulse "
    "and the rest itself. Edges that arrive while it is not waiting are ignored, so send "
    "each trigger at least pulse_s + rest_s + about 1 s after the previous one. Use "
    "start_mode immediate: with external, one edge starts the pre-rest and the next the "
    "first pulse. Blank = no.",
    "current_a": "Current in A; positive current raises the cell voltage (charge), "
    "negative current lowers it (discharge). pulse_train and soc_position: signed, the sign "
    "sets the direction. bipolar_pulse: amplitude, applied as +I then -I (or -I then +I, see "
    "start_with). cycling: magnitude for both directions.",
    "pulse_s": "pulse_train, bipolar_pulse: duration of each pulse in s.",
    "start_with": "charge (positive current, voltage rises) or discharge (negative "
    "current), or a word for one of them from the session's [directions] table. "
    "bipolar_pulse: sign of the first pulse in each block. cycling: the first half-cycle. "
    "Blank = charge.",
    "rest_s": "Zero-current rest in s. pulse_train, bipolar_pulse: after each pulse (blank = "
    "larger of pulse_s and 1). cycling: after each half-cycle (blank = 600). soc_position: "
    "after reaching target_v. rest: total duration.",
    "repeats": "pulse_train: number of pulse / rest pairs (required). bipolar_pulse: number "
    "of pulse / rest / opposite pulse / rest blocks. Blank = 100 at 0.1 s down to 6 at 100 s.",
    "pre_rest_s": "pulse_train, bipolar_pulse: rest before the first pulse in s. Blank = 10.",
    "v_low": "Lower voltage threshold in V; the 2460 watches the voltage, it does not hold "
    "it. cycling: the downward step ends here. pulse_train, bipolar_pulse (optional): the "
    "run stops if a pulse reaches it. Not the absolute safety limit (set in the session).",
    "v_high": "Upper voltage threshold in V; the 2460 watches the voltage, it does not hold "
    "it. cycling: the upward step ends here (and the CV hold, if any, holds this "
    "voltage after the charge). pulse_train, bipolar_pulse (optional): the run stops if a "
    "pulse reaches it. Not the absolute safety limit (set in the session).",
    "rest_end_v": "pulse_train only (optional): stop the run when the voltage in the last "
    "second of a rest has relaxed only to this value in V: below it for discharge, above "
    "it for charge. Tested at rest, so the voltage under load is bounded only by "
    "v_low / v_high and the session window. Needs rest_s above 2 and interval_s at most 1.",
    "target_v": "soc_position: constant current until the cell voltage reaches this value "
    "in V, then rest_s at zero current.",
    "cycles": "cycling: number of cycles; each starts with the half set by start_with.",
    "cv_i_abs_min_a": "cycling, soc_position: after a constant-current step, hold its target "
    "voltage until |current| falls to this value in A (at most cv_max_s). cycling: which "
    "step is set by cv_after. Blank = no voltage hold.",
    "cv_after": "cycling with cv_i_abs_min_a: hold after the charge (at v_high) or after "
    "the discharge (at v_low); session [directions] words also work. Blank = charge.",
    "cv_max_s": "cycling, soc_position with cv_i_abs_min_a: time limit of the voltage hold in s. "
    "Its current limit is the CC current (|current_a|). Blank = 3600.",
    "max_step_s": "Time limit in s for each constant-current step; the step ends then "
    "even if its voltage was not reached. cycling: blank = 86400. soc_position: required.",
    "fast_interval_s": "Sampling interval in s during the first fast_window_s of every "
    "step. Pulses: blank = 0.006. Other protocols: fast sampling only if set.",
    "fast_window_s": "Length in s of the fast-sampling period at each step start. "
    "Pulses: blank = 0.5.",
    "interval_s": "Sampling interval in s after the fast period. Blank = 0.1 for "
    "pulse_train and bipolar_pulse, 1 otherwise.",
    "sample_id": "Optional sample name; stored with the data.",
    "notes": "Optional free text; stored with the data.",
}
_PROTOCOLS = {"pulse_train", "bipolar_pulse", "cycling", "soc_position", "rest"}
_DIRECTIONS = ("charge", "discharge")


def check_directions(directions: Mapping[str, object] | None) -> dict[str, str]:
    """Validate a session's direction words: ``{word: "charge" | "discharge"}``.

    Lets a lab write its own terms (``sodiation``, ``delithiation``, ...) in the
    ``start_with`` and ``cv_after`` columns. What a word means depends on the
    cell and on which electrode is on HI, so the table belongs to the session,
    not to the run sheet. Words are matched exactly; ``charge`` and
    ``discharge`` keep their meaning.
    """
    if directions is None:
        return {}
    if not isinstance(directions, Mapping):
        raise ValidationError("directions must be a table of word = charge or discharge")
    result: dict[str, str] = {}
    for word, direction in directions.items():
        if not isinstance(word, str) or not word.strip() or word != word.strip():
            raise ValidationError(f"directions: {word!r} must be a word without outer spaces")
        if word in _DIRECTIONS:
            raise ValidationError(f"directions: {word!r} cannot be redefined")
        if direction not in _DIRECTIONS:
            raise ValidationError(f"directions: {word} must be charge or discharge")
        assert isinstance(direction, str)
        result[word] = direction
    return result


def direction_notes(row: Mapping[str, object], directions: Mapping[str, str]) -> list[str]:
    """``column: word = direction`` for each direction word a row uses."""
    notes = []
    for column in ("start_with", "cv_after"):
        word = row.get(column)
        if isinstance(word, str) and word.strip() in directions:
            notes.append(f"{column}: {word.strip()} = {directions[word.strip()]}")
    return notes


_TEXT = (
    "measurement_id",
    "protocol",
    "start_mode",
    "trigger_each_pulse",
    "start_with",
    "cv_after",
    "sample_id",
    "notes",
)
_REQUIRED = {
    "pulse_train": ("current_a", "pulse_s", "repeats"),
    "bipolar_pulse": ("current_a", "pulse_s"),
    "cycling": ("current_a", "v_low", "v_high", "cycles"),
    "soc_position": ("current_a", "target_v", "max_step_s", "rest_s"),
    "rest": ("rest_s",),
}
_NUMERIC = tuple(column for column in _COLUMNS if column not in _TEXT)


def _json_cell(value: object) -> object:
    """Keep raw values, normalizing blanks and Excel date/time values for JSON."""
    if value is None or (isinstance(value, str) and value == ""):
        return None
    if isinstance(value, float):
        if math.isnan(value):
            return None
        if not math.isfinite(value):
            raise ValidationError("must be finite for JSON metadata")
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, (str, int, float, bool)):
        return value
    raise ValidationError(f"unsupported Excel cell type {type(value).__name__}")


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _parse_row(
    row: Mapping[str, object], directions: Mapping[str, str]
) -> tuple[dict[str, object], list[str]]:
    parsed = dict(row)
    errors = []
    for column in _TEXT:
        value = row.get(column)
        if _blank(value):
            parsed[column] = None
        elif not isinstance(value, str):
            errors.append(f"{column}: must be a string")
        else:
            # Stray spaces typed in Excel must not create a distinct ID or protocol.
            parsed[column] = value.strip()
    for column in ("measurement_id", "protocol"):
        if parsed.get(column) is None:
            errors.append(f"{column}: required value is blank")
    protocol = parsed.get("protocol")
    if isinstance(protocol, str):
        if protocol not in _PROTOCOLS:
            errors.append(f"protocol: must be one of {', '.join(sorted(_PROTOCOLS))}")
        else:
            for column in _REQUIRED[protocol]:
                if _blank(row.get(column)):
                    errors.append(f"{column}: required value is blank")
            if protocol != "pulse_train" and not _blank(row.get("rest_end_v")):
                errors.append("rest_end_v: only for pulse_train")
    trigger = parsed.get("trigger_each_pulse")
    if trigger is None or trigger == "no":
        parsed["trigger_each_pulse"] = False
    elif trigger == "yes":
        parsed["trigger_each_pulse"] = True
        if isinstance(protocol, str) and protocol in _PROTOCOLS and protocol != "pulse_train":
            errors.append("trigger_each_pulse: only for pulse_train")
    elif isinstance(trigger, str):
        errors.append("trigger_each_pulse: must be yes, no or blank")
    start = parsed.get("start_mode")
    if start is None:
        parsed["start_mode"] = "immediate"
    elif isinstance(start, str) and start not in ("immediate", "external"):
        errors.append("start_mode: must be immediate or external")
    for column in ("start_with", "cv_after"):
        choice = parsed.get(column)
        if isinstance(choice, str):
            if choice in directions:
                parsed[column] = directions[choice]
            elif choice not in _DIRECTIONS:
                errors.append(
                    f"{column}: must be charge, discharge or a session direction word "
                    f"({', '.join(directions)})"
                    if directions
                    else f"{column}: must be charge or discharge"
                )
    for column in _NUMERIC:
        value = row.get(column)
        if _blank(value):
            parsed[column] = None
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"{column}: must be a finite number")
        elif not math.isfinite(value):
            errors.append(f"{column}: must be finite")
        elif column in ("cycles", "repeats"):
            if value < 1 or int(value) != value:
                errors.append(f"{column}: must be a positive integer")
            else:
                parsed[column] = int(value)
        else:
            parsed[column] = float(value)
            if column not in ("current_a", "v_low", "v_high", "rest_end_v", "target_v"):
                if value < 0 or (column != "cv_i_abs_min_a" and value == 0):
                    sign = "nonnegative" if column == "cv_i_abs_min_a" else "positive"
                    errors.append(f"{column}: must be {sign}")
    return parsed, errors


def _build_sequence(row: Mapping[str, object]) -> Sequence:
    # _parse_row has already checked the Excel types. Typed accessors keep the
    # builders free of Excel-specific coercions (integral floats, blank cells).
    def value(column: str, default: float | None = None) -> float:
        result = row.get(column)
        if result is None:
            result = default
        assert isinstance(result, (float, int)) and not isinstance(result, bool)
        return float(result)

    def count(column: str, default: int = 1) -> int:
        result = row.get(column)
        if result is None:
            return default
        assert isinstance(result, int)
        return result

    def optional(column: str) -> float | None:
        return None if row.get(column) is None else value(column)

    def choice(column: str) -> str:
        result = row.get(column)
        return "charge" if result is None else str(result)

    protocol = row["protocol"]
    if protocol == "pulse_train":
        return pulse_train_sequence(
            value("current_a"),
            value("pulse_s"),
            count("repeats"),
            rest_s=optional("rest_s"),
            pre_rest_s=value("pre_rest_s", 10),
            v_min=optional("v_low"),
            v_max=optional("v_high"),
            fast_interval_s=value("fast_interval_s", DEFAULT_FAST_INTERVAL_S),
            fast_window_s=value("fast_window_s", 0.5),
            interval_s=value("interval_s", 0.1),
            rest_end_v=optional("rest_end_v"),
            trigger_each_pulse=row.get("trigger_each_pulse") is True,
        )
    if protocol == "bipolar_pulse":
        pulse_s = value("pulse_s")
        return bipolar_pulse_sequence(
            value("current_a"),
            pulse_s,
            count("repeats", log_repeats(pulse_s)),
            rest_s=optional("rest_s"),
            pre_rest_s=value("pre_rest_s", 10),
            v_min=optional("v_low"),
            v_max=optional("v_high"),
            fast_interval_s=value("fast_interval_s", DEFAULT_FAST_INTERVAL_S),
            fast_window_s=value("fast_window_s", 0.5),
            interval_s=value("interval_s", 0.1),
            start=choice("start_with"),
        )
    interval = value("interval_s", 1)
    if protocol == "cycling":
        sequence = cycling_sequence(
            value("current_a"),
            value("v_low"),
            value("v_high"),
            count("cycles"),
            rest_s=value("rest_s", 600),
            cv_i_abs_min=optional("cv_i_abs_min_a"),
            cv_max_s=value("cv_max_s", 3600),
            max_step_s=value("max_step_s", 86400),
            start=choice("start_with"),
            cv_after=choice("cv_after"),
            interval_s=interval,
        )
    elif protocol == "soc_position":
        sequence = soc_position_sequence(
            value("current_a"),
            value("target_v"),
            max_s=value("max_step_s"),
            rest_s=value("rest_s"),
            interval_s=interval,
            cv_i_abs_min=optional("cv_i_abs_min_a"),
            cv_max_s=value("cv_max_s", 3600),
        )
    else:
        sequence = Sequence((rest_step(value("rest_s"), Sampling(interval)),))
    if row.get("fast_interval_s") is not None or row.get("fast_window_s") is not None:
        sequence = replace(
            sequence,
            steps=tuple(
                replace(
                    step,
                    sampling=two_phase_sampling(
                        step.duration_s,
                        value("fast_interval_s", DEFAULT_FAST_INTERVAL_S),
                        value("fast_window_s", 0.5),
                        interval,
                    ),
                )
                for step in sequence.steps
            ),
        )
    return sequence


def _error_column(message: str, protocol: object) -> str:
    aliases = {
        "sampling.fast_interval_s": "fast_interval_s",
        "sampling.interval_s": "interval_s",
        "i_abs_min": "cv_i_abs_min_a",
        "v_min": "v_low",
        "v_max": "v_high",
        "i_max_abs": "current_a",
        "max_s": "max_step_s",
        "level": "target_v" if protocol == "soc_position" else "current_a",
        "duration_s": "rest_s" if protocol == "rest" else "max_step_s",
    }
    for field in sorted(set(_COLUMNS) | set(aliases), key=len, reverse=True):
        if field in message:
            return aliases.get(field, field)
    # Budget/effective-interval failures concern the sequence built by this row.
    return "protocol"


def load_run_sheet(
    path: str | Path,
    limits: SafetyLimits,
    *,
    sheet_name: str | int = 0,
    directions: Mapping[str, str] | None = None,
) -> dict[str, RunSpec]:
    """Load and validate every row, reporting all bad rows in one exception.

    Empty rows and rows whose ``measurement_id`` starts with ``#`` (such as the
    template's description row) are skipped, preserving Excel row numbers. IDs must be stored as
    text in Excel (e.g. ``001``); literal strings such as ``NA`` remain strings.
    Unknown columns are preserved. Dates/times become ISO strings in metadata.
    ``directions`` (from the session) adds words for ``start_with`` and
    ``cv_after``; the row keeps the word as written.
    """
    import pandas as pd  # type: ignore[import-untyped]

    if not isinstance(limits, SafetyLimits):
        raise ValidationError("limits must be SafetyLimits")
    words = check_directions(directions)
    frame = pd.read_excel(
        path,
        sheet_name=sheet_name,
        header=None,
        dtype=object,
        keep_default_na=False,
        engine="openpyxl",
    )
    if frame.empty:
        raise ValidationError("row 1 (<header>): measurement_id: missing header")
    records = list(frame.itertuples(index=False, name=None))
    headers = records[0]
    header_errors = []
    if headers[0] != "measurement_id":
        header_errors.append("measurement_id: must be the first column")
    for column in ("measurement_id", "protocol"):
        if column not in headers:
            header_errors.append(f"{column}: required column is missing")
    if any(not isinstance(h, str) or not h.strip() for h in headers):
        header_errors.append("header: column names must be non-empty strings")
    if len(set(headers)) != len(headers):
        header_errors.append("header: duplicate column names")
    if header_errors:
        raise ValidationError("\n".join(f"row 1 (<header>): {e}" for e in header_errors))

    def comment(record: tuple[object, ...]) -> bool:
        return isinstance(record[0], str) and record[0].strip().startswith("#")

    ids = Counter(
        record[0].strip()
        for record in records[1:]
        if isinstance(record[0], str) and not comment(record)
    )
    errors: list[str] = []
    runs: dict[str, RunSpec] = {}
    for row_number, record in enumerate(records[1:], start=2):
        if comment(record):
            continue
        row = {}
        row_errors = []
        for column, cell in zip(headers, record, strict=True):
            try:
                row[column] = _json_cell(cell)
            except ValidationError as exc:
                row_errors.append(f"{column}: {exc}")
        if not row_errors and all(_blank(cell) for cell in row.values()):
            continue
        parsed, parse_errors = _parse_row(row, words)
        row_errors.extend(parse_errors)
        measurement_id = parsed.get("measurement_id")
        if isinstance(measurement_id, str) and ids[measurement_id] > 1:
            row_errors.append("measurement_id: duplicate identifier")
        if not row_errors:
            try:
                sequence = _build_sequence(parsed)
                validate(sequence, limits)
            except ValidationError as exc:
                row_errors.append(f"{_error_column(str(exc), parsed['protocol'])}: {exc}")
        if row_errors:
            label = "<missing>" if _blank(measurement_id) else str(measurement_id)
            errors.extend(f"row {row_number} ({label}): {e}" for e in row_errors)
            continue
        assert isinstance(measurement_id, str)
        start_mode = parsed["start_mode"]
        sample_id, notes = parsed["sample_id"], parsed["notes"]
        assert start_mode in ("immediate", "external")
        assert sample_id is None or isinstance(sample_id, str)
        assert notes is None or isinstance(notes, str)
        runs[measurement_id] = RunSpec(
            measurement_id,
            sequence,
            "external" if start_mode == "external" else "immediate",
            sample_id,
            notes,
            row_number,
            row,
        )
    if errors:
        raise ValidationError("\n".join(errors))
    return runs


def make_template(path: str | Path, *, overwrite: bool = False) -> Path:
    """Write one example per protocol and one SOC's R5 pulse series; currents are placeholders.

    The series is a charge then a discharge ``pulse_train`` row per pulse
    time: a ``bipolar_pulse`` row fits the 2460's 63 trigger blocks only when
    ``fast_window_s`` covers both pulse and rest.

    The workbook is a starting point, not approval to energize a cell. It must
    be reviewed and validated with the actual session's SafetyLimits.
    """
    if Path(path).suffix.lower() != ".xlsx":
        raise ValueError("template path must end in .xlsx")
    examples: list[dict[str, object]] = [
        dict(
            measurement_id="example-pulse",
            protocol="bipolar_pulse",
            current_a=1e-4,
            pulse_s=1,
            fast_window_s=1,
        ),
        dict(
            measurement_id="example-pulse-train",
            protocol="pulse_train",
            current_a=1e-4,
            pulse_s=10,
            rest_s=50,
            repeats=5,
        ),
        dict(
            measurement_id="example-cycling",
            protocol="cycling",
            current_a=1e-4,
            v_low=0.1,
            v_high=2,
            cycles=1,
            max_step_s=600,
            rest_s=10,
        ),
        dict(
            measurement_id="example-soc",
            protocol="soc_position",
            current_a=1e-4,
            target_v=1,
            max_step_s=600,
            rest_s=10,
        ),
        dict(measurement_id="example-rest", protocol="rest", rest_s=10),
    ]
    for pulse_s in renard_series(0.1, 100):
        for direction, current in (("desod", 1e-4), ("sod", -1e-4)):
            examples.append(
                dict(
                    measurement_id=f"soc01-{direction}-{pulse_s:g}s",
                    protocol="pulse_train",
                    current_a=current,
                    pulse_s=pulse_s,
                    repeats=log_repeats(pulse_s),
                    sample_id="SOC01-placeholder",
                )
            )
    for example in examples:
        example["notes"] = "PLACEHOLDER: review current, voltage window and limits before use."
    safety = (
        "Current 1e-4 A and voltages are placeholders; review before use. "
        "Pass SafetyLimits from the notebook. Wiring, ranges and HIGH-Z stay in the session."
    )
    return write_run_sheet(path, examples, notes=[("Safety", safety)], overwrite=overwrite)


def write_run_sheet(
    path: str | Path,
    rows: list[dict[str, object]],
    *,
    notes: Iterable[tuple[str, str]] = (),
    overwrite: bool = False,
) -> Path:
    """Write rows (dicts keyed by run-sheet column) with the description row and README.

    ``notes`` are (topic, text) lines added to the README sheet. Unknown columns
    are refused; the sheet is not validated here (use ``load_run_sheet``).
    """
    import pandas as pd
    from openpyxl.comments import Comment  # type: ignore[import-untyped]
    from openpyxl.styles import Alignment, Font  # type: ignore[import-untyped]

    path = Path(path)
    if path.suffix.lower() != ".xlsx":
        raise ValueError("run-sheet path must end in .xlsx")
    unknown = {column for row in rows for column in row} - _COLUMNS.keys()
    if unknown:
        raise ValueError(f"unknown run-sheet columns: {', '.join(sorted(unknown))}")
    descriptions = dict(_COLUMNS)
    descriptions["measurement_id"] = "# " + descriptions["measurement_id"]
    readme = [
        ("Run sheet", "One row per run. Blank cells use defaults; required blanks are errors."),
        (
            "Description row",
            "Row 2 says what each column does. It starts with # and is skipped; start any "
            "other row's measurement_id with # to skip that run.",
        ),
        *notes,
        (
            "Metadata",
            "Extra columns are allowed and retained. Store IDs as text. "
            "Dates/times are saved as ISO strings; blank cells become null.",
        ),
        (
            "Sampling",
            "For non-pulse protocols, either fast field enables two-phase sampling; "
            "the other defaults to 0.006 s / 0.5 s. Short steps use only fast sampling.",
        ),
        *_COLUMNS.items(),
    ]
    with path.open("wb" if overwrite else "xb") as stream:
        with pd.ExcelWriter(stream, engine="openpyxl") as writer:
            pd.DataFrame([descriptions, *rows], columns=list(_COLUMNS)).to_excel(
                writer,
                sheet_name="Runs",
                index=False,
            )
            pd.DataFrame(readme, columns=["Column / topic", "Description"]).to_excel(
                writer,
                sheet_name="README",
                index=False,
            )
            for sheet in writer.book.worksheets:
                sheet.auto_filter.ref = sheet.dimensions
                for cell in sheet[1]:
                    cell.font = Font(bold=True)
                for cells in sheet.iter_rows(min_row=2):
                    for cell in cells:
                        cell.alignment = Alignment(vertical="top", wrap_text=True)
            runs_sheet, readme_sheet = writer.book["Runs"], writer.book["README"]
            # Size Runs columns by header and values; the description row wraps
            # and scrolls away, so each header also carries it as a hover note.
            widest_description = 0.0
            for column in runs_sheet.columns:
                values = [column[0], *column[2:]]
                width = min(40, max(24, *(len(str(cell.value or "")) + 2 for cell in values)))
                runs_sheet.column_dimensions[column[0].column_letter].width = width
                widest_description = max(widest_description, len(str(column[1].value)) / width)
                column[1].font = Font(italic=True, color="595959")
                column[0].comment = Comment(_COLUMNS[column[0].value], "ophyd-electrochemistry")
            runs_sheet.row_dimensions[2].height = 15 * (math.ceil(widest_description) + 1)
            runs_sheet.freeze_panes = "B2"
            for cell in runs_sheet["A"][2:]:
                cell.number_format = "@"
            readme_sheet.freeze_panes = "A2"
            readme_sheet.column_dimensions["A"].width = 18
            readme_sheet.column_dimensions["B"].width = 100
    return path


def template_main(argv: list[str] | None = None) -> int:
    """Write a run-sheet template: example rows, column descriptions and a README sheet."""
    parser = argparse.ArgumentParser(prog="oe-template", description=template_main.__doc__)
    parser.add_argument("path", type=Path, help="new .xlsx file (never overwritten)")
    args = parser.parse_args(argv)
    if args.path.exists():
        parser.error(f"{args.path} exists; choose a new file name")
    print(make_template(args.path))
    return 0
