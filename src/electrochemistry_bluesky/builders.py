"""Finite battery protocols and preferred-number helpers; no instrument I/O.

The generic step constructors come from ``keithley2460_ophyd.steps``.
"""

import math

from keithley2460_ophyd.exceptions import ValidationError
from keithley2460_ophyd.models import CutoffAction, RepeatBlock, Sampling, Sequence, Step, StepMode
from keithley2460_ophyd.steps import (
    DEFAULT_FAST_INTERVAL_S,
    cc_step,
    cv_step,
    rest_step,
    two_phase_sampling,
)
from keithley2460_ophyd.validation import integer, number, positive

__all__ = [
    "DEFAULT_FAST_INTERVAL_S",
    "REST_CHECK_S",
    "bipolar_pulse_sequence",
    "cc_step",
    "cv_step",
    "cycling_sequence",
    "log_repeats",
    "pulse_train_sequence",
    "renard_series",
    "rest_step",
    "soc_position_sequence",
    "two_phase_sampling",
]

# Final part of each rest in which pulse_train(rest_end_v=...) tests the relaxed voltage.
REST_CHECK_S = 1.0


def renard_series(t_min: float, t_max: float, series: int = 5) -> list[float]:
    """R5 or R10 preferred times in the closed interval [t_min, t_max]."""
    positive(t_min, "t_min")
    positive(t_max, "t_max")
    if t_min > t_max:
        raise ValidationError("t_min must be <= t_max")
    integer(series, "series")
    if series not in (5, 10):
        raise ValidationError("series must be 5 or 10")
    preferred = (
        (1.0, 1.6, 2.5, 4.0, 6.3)
        if series == 5
        else (1.0, 1.25, 1.6, 2.0, 2.5, 3.15, 4.0, 5.0, 6.3, 8.0)
    )
    # Decimal construction avoids 6.3 * 0.1 becoming 0.6300000000000001,
    # which would incorrectly exclude a requested endpoint of 0.63.
    return [
        value
        for exponent in range(math.floor(math.log10(t_min)), math.floor(math.log10(t_max)) + 1)
        for base in preferred
        if t_min <= (value := float(f"{base}e{exponent}")) <= t_max
    ]


def log_repeats(
    t: float, t_lo: float = 0.1, n_lo: int = 100, t_hi: float = 100, n_hi: int = 6
) -> int:
    """Rounded log-log interpolation, clamped to the endpoint repeat counts."""
    positive(t, "t")
    positive(t_lo, "t_lo")
    positive(t_hi, "t_hi")
    integer(n_lo, "n_lo")
    integer(n_hi, "n_hi")
    if t_lo >= t_hi:
        raise ValidationError("t_lo must be below t_hi")
    if n_hi > n_lo:
        raise ValidationError("n_hi must be <= n_lo")
    if t <= t_lo:
        return n_lo
    if t >= t_hi:
        return n_hi
    if n_lo == n_hi:
        return n_lo

    def log_span(upper: float, lower: float) -> float:
        relative = (upper - lower) / lower
        # log1p preserves distinct nearby endpoints. Log differences avoid
        # overflow when the endpoints span more than the float ratio range.
        return (
            math.log1p(relative) if math.isfinite(relative) else math.log(upper) - math.log(lower)
        )

    fraction = log_span(t, t_lo) / log_span(t_hi, t_lo)
    try:
        interpolated = math.exp(math.log(n_lo) * (1 - fraction) + math.log(n_hi) * fraction)
    except OverflowError as exc:
        raise ValidationError("n_lo/n_hi overflow log_repeats interpolation") from exc
    return min(n_lo, max(n_hi, round(interpolated)))


def bipolar_pulse_sequence(
    current_a: float,
    pulse_s: float,
    repeats: int,
    *,
    rest_s: float | None = None,
    pre_rest_s: float = 10.0,
    v_min: float | None = None,
    v_max: float | None = None,
    fast_interval_s: float = DEFAULT_FAST_INTERVAL_S,
    fast_window_s: float = 0.5,
    interval_s: float = 0.1,
    start: str = "charge",
    name: str = "",
) -> Sequence:
    """Rest, then {pulse, rest, opposite pulse, rest} x repeats.

    ``start="charge"`` pulses +I first; ``"discharge"`` pulses -I first.
    """
    positive(current_a, "current_a")
    positive(pulse_s, "pulse_s")
    if start not in ("charge", "discharge"):
        raise ValidationError("start must be charge or discharge")
    first = current_a if start == "charge" else -current_a
    if rest_s is None:
        rest_s = max(pulse_s, 1.0)

    def sampling(duration: float) -> Sampling:
        return two_phase_sampling(duration, fast_interval_s, fast_window_s, interval_s)

    def pulse(level: float) -> Step:
        return Step(
            StepMode.CURRENT,
            level,
            pulse_s,
            sampling(pulse_s),
            v_min=v_min,
            v_max=v_max,
            on_cutoff=CutoffAction.STOP,
        )

    rest = rest_step(rest_s, sampling(rest_s))
    return Sequence(
        (
            rest_step(pre_rest_s, sampling(pre_rest_s)),
            pulse(first),
            rest,
            pulse(-first),
            rest,
        ),
        RepeatBlock(1, 4, repeats),
        name,
    )


def pulse_train_sequence(
    current_a: float,
    pulse_s: float,
    repeats: int,
    *,
    rest_s: float | None = None,
    pre_rest_s: float = 10.0,
    v_min: float | None = None,
    v_max: float | None = None,
    fast_interval_s: float = DEFAULT_FAST_INTERVAL_S,
    fast_window_s: float = 0.5,
    interval_s: float = 0.1,
    rest_end_v: float | None = None,
    trigger_each_pulse: bool = False,
    name: str = "",
) -> Sequence:
    """Rest, then {pulse, rest} x repeats, all pulses in one direction.

    The sign of ``current_a`` sets the direction (negative: discharge). A pulse
    reaching ``v_min`` or ``v_max`` stops the run.

    ``rest_end_v`` ends the run on the relaxed voltage instead: the last
    ``REST_CHECK_S`` of every rest become a separate step that stops the run
    when the voltage is below ``rest_end_v`` (discharge) or above it
    (charge); a reading equal to it does not stop the run. Earlier in
    the rest the voltage is still relaxing and is not tested.

    ``trigger_each_pulse`` makes every pulse wait at 0 A for an edge on the
    2460's START input (one beamline trigger per pulse + rest cycle): the 2460
    times the pulse and the rest, checks ``rest_end_v`` at the end of the rest,
    then waits. The pre-rest is then sampled at ``interval_s`` only (no fast
    window), which keeps the trigger-model budget of 63 blocks.
    """
    if not isinstance(trigger_each_pulse, bool):
        raise ValidationError("trigger_each_pulse must be bool")
    number(current_a, "current_a")
    if current_a == 0:
        raise ValidationError("current_a must be nonzero")
    positive(pulse_s, "pulse_s")
    if rest_s is None:
        rest_s = max(pulse_s, 1.0)
    if rest_end_v is not None:
        number(rest_end_v, "rest_end_v")
        positive(rest_s, "rest_s")
        if rest_s <= 2 * REST_CHECK_S:
            raise ValidationError(f"rest_s must exceed {2 * REST_CHECK_S:g} s with rest_end_v")
        if interval_s > REST_CHECK_S:
            raise ValidationError(f"interval_s must be at most {REST_CHECK_S:g} s with rest_end_v")

    def sampling(duration: float) -> Sampling:
        return two_phase_sampling(duration, fast_interval_s, fast_window_s, interval_s)

    pulse = Step(
        StepMode.CURRENT,
        current_a,
        pulse_s,
        sampling(pulse_s),
        v_min=v_min,
        v_max=v_max,
        on_cutoff=CutoffAction.STOP,
        wait_trigger=trigger_each_pulse,
    )
    pre_rest = rest_step(
        pre_rest_s, Sampling(interval_s) if trigger_each_pulse else sampling(pre_rest_s)
    )
    if rest_end_v is None:
        return Sequence(
            (pre_rest, pulse, rest_step(rest_s, sampling(rest_s))), RepeatBlock(1, 2, repeats), name
        )
    relaxing = rest_step(rest_s - REST_CHECK_S, sampling(rest_s - REST_CHECK_S))
    check = Step(
        StepMode.REST,
        0.0,
        REST_CHECK_S,
        Sampling(interval_s),
        v_min=rest_end_v if current_a < 0 else None,
        v_max=rest_end_v if current_a > 0 else None,
        on_cutoff=CutoffAction.STOP,
        label="relaxed check",
    )
    return Sequence((pre_rest, pulse, relaxing, check), RepeatBlock(1, 3, repeats), name)


def cycling_sequence(
    current_a: float,
    v_low: float,
    v_high: float,
    cycles: int,
    *,
    rest_s: float = 600.0,
    cv_i_abs_min: float | None = None,
    cv_max_s: float = 3600.0,
    max_step_s: float = 86400.0,
    start: str = "charge",
    cv_after: str = "charge",
    interval_s: float = 1.0,
    name: str = "",
) -> Sequence:
    """Repeat charge/rest and discharge/rest halves, ``start`` first.

    With ``cv_i_abs_min`` a CV hold follows the CC step of the ``cv_after`` half:
    at v_high after the charge, or at v_low after the discharge. The hold's
    current limit is ``current_a``: a CC step that ended on ``max_step_s`` short
    of its voltage continues at that current until the hold voltage is reached.
    """
    positive(current_a, "current_a")
    number(v_low, "v_low")
    number(v_high, "v_high")
    if v_low >= v_high:
        raise ValidationError("v_low must be below v_high")
    if start not in ("charge", "discharge"):
        raise ValidationError("start must be charge or discharge")
    if cv_after not in ("charge", "discharge"):
        raise ValidationError("cv_after must be charge or discharge")
    positive(cv_max_s, "cv_max_s")
    sampling = Sampling(interval_s)
    rest = rest_step(rest_s, sampling)
    charge = [cc_step(current_a, v_high, max_step_s, sampling)]
    discharge = [cc_step(-current_a, v_low, max_step_s, sampling)]
    if cv_i_abs_min is not None:
        if cv_after == "charge":
            charge.append(cv_step(v_high, cv_i_abs_min, cv_max_s, sampling, i_limit=current_a))
        else:
            discharge.append(cv_step(v_low, cv_i_abs_min, cv_max_s, sampling, i_limit=current_a))
    charge.append(rest)
    discharge.append(rest)
    steps = tuple(charge + discharge if start == "charge" else discharge + charge)
    return Sequence(steps, RepeatBlock(0, len(steps) - 1, cycles), name)


def soc_position_sequence(
    current_a: float,
    target_v: float,
    *,
    max_s: float,
    rest_s: float,
    interval_s: float = 1.0,
    cv_i_abs_min: float | None = None,
    cv_max_s: float = 3600.0,
) -> Sequence:
    """CC toward target_v, then rest; with ``cv_i_abs_min`` a CV hold comes between.

    The hold's current limit is ``|current_a|``: a CC step that ended on
    ``max_s`` short of target_v continues at that current until target_v is
    reached, then tapers to ``cv_i_abs_min``.
    """
    positive(cv_max_s, "cv_max_s")
    sampling = Sampling(interval_s)
    steps = [cc_step(current_a, target_v, max_s, sampling)]
    if cv_i_abs_min is not None:
        steps.append(cv_step(target_v, cv_i_abs_min, cv_max_s, sampling, i_limit=abs(current_a)))
    return Sequence((*steps, rest_step(rest_s, sampling)))
