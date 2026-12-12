"""Bluesky sequence plan; validation and loading precede the RunStart document."""

# mypy: disable-error-code="no-untyped-call"

import logging
from collections.abc import Generator, Mapping
from typing import Any

from bluesky import plan_stubs as bps
from bluesky import preprocessors as bpp
from bluesky.utils import Msg
from keithley2460_ophyd.backend import SequenceRequest
from keithley2460_ophyd.exceptions import ValidationError
from keithley2460_ophyd.flyer import SequenceFlyer
from keithley2460_ophyd.models import expected_records, nominal_duration_s, to_dict
from keithley2460_ophyd.validation import positive

from .run_sheet import RunRequest

logger = logging.getLogger(__name__)


class _BaselineReadable:
    """Stock baseline device; only the final read degrades to explicit unknowns."""

    def __init__(self, flyer: SequenceFlyer) -> None:
        self.flyer = flyer
        self.name = flyer.name
        self.parent = flyer.parent
        self._started = False

    def trigger(self) -> Any:
        return self.flyer.trigger()

    def describe(self) -> Any:
        return self.flyer.describe()

    def read_configuration(self) -> Any:
        return self.flyer.read_configuration()

    def describe_configuration(self) -> Any:
        return self.flyer.describe_configuration()

    def read(self) -> Any:
        import time

        is_start = not self._started
        self._started = True
        try:
            result = self.flyer.read()
        except Exception:
            if is_start:
                raise
            logger.exception("Final instrument baseline read failed")
            timestamp = time.time()
            result = {
                key: {
                    "value": ""
                    if spec["dtype"] == "string"
                    else False
                    if spec["dtype"] == "boolean"
                    else -1,
                    "timestamp": timestamp,
                }
                for key, spec in self.describe().items()
            }
        return result


def run_sequence(
    flyer: SequenceFlyer,
    request: SequenceRequest,
    *,
    md: Mapping[str, Any] | None = None,
    flush_period_s: float = 1.0,
) -> Generator[Msg, Any, str | None]:
    """Stage, prepare, run with live collection, drain on interruption, unstage."""
    positive(flush_period_s, "flush_period_s")
    # A plain device request has no experiment provenance; record it as empty.
    run = request if isinstance(request, RunRequest) else None
    metadata = {
        "measurement_id": request.measurement_id,
        "sample_id": run.sample_id if run else None,
        "notes": run.notes if run else None,
        "start_mode": request.start_mode,
        "sequence": to_dict(request.sequence),
        "safety_limits": to_dict(request.limits),
        "run_sheet_row": dict(run.run_sheet_row) if run else {},
        "equipment": {},
        "expected_records": expected_records(request.sequence),
        "nominal_duration_s": nominal_duration_s(request.sequence),
        "plan_name": "run_sequence",
        "instrument_device_name": flyer.name,
        # For generic viewers: plot the readout against its time since start.
        "hints": {"dimensions": [[["t_s"], "readout"]]},
    }
    collisions = metadata.keys() & (md or {}).keys()
    if collisions:
        raise ValidationError(f"Reserved run metadata: {', '.join(sorted(collisions))}")
    metadata.update(md or {})
    original_error = False
    kicked = False

    def body() -> Generator[Msg, Any, str | None]:
        nonlocal original_error, kicked
        try:
            kicked = True
            yield from bps.kickoff(flyer, wait=True)
            yield from bps.collect_while_completing(
                [flyer],
                [flyer],
                flush_period=flush_period_s,
            )
            return flyer.outcome
        except BaseException:
            original_error = True
            raise

    def cleanup() -> Generator[Msg, Any, None]:
        errors = []
        try:
            yield from bps.stop(flyer)
        except Exception as exc:
            errors.append(exc)
        if kicked:
            try:
                yield from bps.collect(flyer, return_payload=False)
            except Exception as exc:
                errors.append(exc)
        if errors:
            if original_error:
                logger.error(
                    "Sequence cleanup failed while handling the original error: %s", errors
                )
            else:
                raise errors[0]

    def staged() -> Generator[Msg, Any, str | None]:
        # bps.prepare waits for the returned Status before opening a run.
        yield from bps.prepare(flyer, request, wait=True)
        metadata["equipment"] = flyer.equipment
        baseline = bpp.baseline_wrapper(
            bpp.run_wrapper(bpp.finalize_wrapper(body(), cleanup()), md=metadata),
            [_BaselineReadable(flyer)],
        )
        # Bluesky 1.16 predeclares baseline before reading, which captures stale
        # configuration. Let its normal save path describe after the first read.
        yield from bpp.msg_mutator(
            baseline,
            lambda msg: (
                None
                if msg.command == "declare_stream" and msg.kwargs.get("name") == "baseline"
                else msg
            ),
        )
        return flyer.outcome

    yield from bpp.stage_wrapper(staged(), [flyer])
    return flyer.outcome
