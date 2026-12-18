"""Estimate when a probe will reach its target temperature.

Feed raw samples with their timestamp as they arrive with
:meth:`TemperatureEstimator.add`, at any rate and with any jitter. The estimator does its own filtering:

* Samples are averaged into fixed time bins (:class:`TimeBinner`), which
  removes the dependence on the notification rate and reduces quantization
  noise (0.1 °C steps).
* The current rate of change is a weighted linear regression
  (``numpy.polynomial.polynomial.polyfit``) over a short window, so single
  noisy samples have little effect.
* The acceleration of the curve is a quadratic regression over a longer
  window.

Requires numpy, available with the ``estimator`` extra:
``pip install togrill-bluetooth[estimator]``.

Resets are automatic: history is cleared when the probe is disconnected
(temperature None), when samples stop for a while, or when the temperature
jumps, such as when the probe is inserted into food. A falling temperature is
reported as cooling and clears the peak rate used for stall detection, so a
probe moved to a new piece of food does not report a false stall.

The model is Newton's law of heating::

    dT/dt = k * (T_ambient - T)

which gives ``d²T/dt² = -k * dT/dt``. When the ambient temperature is known it
gives ``k`` directly. Otherwise ``k`` is estimated from the ratio of the
acceleration and the rate, and the ambient temperature is derived from it.
Time left is then::

    ln((T_ambient - T) / (T_ambient - T_target)) / k

See :func:`newton_rate_constant`, :func:`newton_fit` and :func:`newton_time_to`.

During the initial warm-up, while heat is still penetrating to the core, the
rate is increasing and the model does not apply. A linear extrapolation is
used in that phase, as well as whenever the model can not be fitted.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from .packets import (
    AlarmType,
    Packet,
    PacketA0Notify,
    PacketA1Notify,
    PacketA8Notify,
    PacketACNotify,
)

try:
    import numpy as np
    from numpy.polynomial import polynomial as poly
except ImportError as err:  # pragma: no cover
    raise ImportError(
        "togrill_bluetooth.estimator requires numpy, "
        "install with: pip install togrill-bluetooth[estimator]"
    ) from err


class Phase(StrEnum):
    """Phase of the cook."""

    COLLECTING = "collecting"
    """Too little temperature history for an estimate yet."""

    STEADY = "steady"
    """Temperature is not changing, such as a probe not inserted in anything."""

    COOLING = "cooling"
    """Temperature is falling, such as a probe removed from the food."""

    WARMING_UP = "warming_up"
    """Rate of change is still increasing. Estimate is a linear extrapolation."""

    HEATING = "heating"
    """Rate of change is steady or decreasing. Estimate follows the heating model."""

    STALL = "stall"
    """Temperature has stopped rising well below the target."""

    DONE = "done"
    """Target reached."""


@dataclass(frozen=True)
class Estimate:
    """Result of an estimation."""

    phase: Phase
    temperature: float
    """Filtered current temperature (°C)."""

    rate: float | None
    """Filtered rate of change (°C/min), None without enough history."""

    remaining: timedelta | None
    """Time left until target is reached, None if it can not be estimated."""

    done: datetime | None
    """Time when target is expected to be reached, or was first reached when
    done. None if it can not be estimated."""

    ambient: float | None
    """Measured, or estimated, ambient temperature (°C)."""


def newton_rate_constant(rate: float, temperature: float, ambient: float) -> float:
    """Heating constant k from Newton's law of heating, given a known ambient.

    ``dT/dt = k * (T_ambient - T)``, so ``k = rate / (ambient - temperature)``.
    """
    return rate / (ambient - temperature)


def newton_fit(rate: float, acceleration: float, temperature: float) -> tuple[float, float]:
    """Heating constant k and ambient temperature from rate and acceleration.

    Newton's law of heating gives ``d²T/dt² = -k * dT/dt``, so
    ``k = -acceleration / rate`` and ``ambient = temperature + rate / k``.
    Only meaningful for a positive rate and negative acceleration.
    """
    k = -acceleration / rate
    return k, temperature + rate / k


def newton_time_to(temperature: float, target: float, ambient: float, k: float) -> float | None:
    """Time until target is reached following Newton's law of heating.

    Inverse of ``T(t) = T_ambient - (T_ambient - T_0) * exp(-k * t)``.
    Returns None if the target is never reached, the unit is the inverse of k.
    """
    if ambient <= target:
        return None
    return math.log((ambient - temperature) / (ambient - target)) / k


class TimeBinner:
    """Streaming, time binned, mean over a rolling horizon.

    Streaming equivalent of ``pandas.Series.resample(width).mean()`` limited to
    the last ``horizon`` seconds. Bins are anchored to the first value added
    after a gap, not to a fixed grid.
    """

    def __init__(self, width: float, horizon: float) -> None:
        self._width = width
        self._horizon = horizon
        # [start, count, mean]
        self._bins: deque[list[float]] = deque()

    def __len__(self) -> int:
        return len(self._bins)

    def clear(self) -> None:
        self._bins.clear()

    @property
    def first(self) -> float:
        """Start time of the oldest bin."""
        return self._bins[0][0]

    @property
    def last(self) -> float:
        """Start time of the newest bin."""
        return self._bins[-1][0]

    @property
    def last_mean(self) -> float:
        """Mean of the newest bin."""
        return self._bins[-1][2]

    def add(self, time: float, value: float) -> None:
        """Add a value at time, in seconds, must not be older than the newest bin."""
        if not self._bins or time - self._bins[-1][0] >= self._width:
            self._bins.append([time, 0, 0.0])
        current = self._bins[-1]
        current[1] += 1
        current[2] += (value - current[2]) / current[1]

        horizon = time - self._horizon
        while self._bins[0][0] < horizon:
            self._bins.popleft()

    def window(self, duration: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Bins within duration of the newest bin, as (time, mean, count) arrays."""
        if not self._bins:
            empty = np.empty(0)
            return empty, empty, empty
        data = np.array(self._bins, dtype=float)
        mask = data[:, 0] >= self._bins[-1][0] - duration
        return data[mask, 0], data[mask, 2], data[mask, 1]


class TemperatureEstimator:
    """Estimate time until a probe reaches a target temperature.

    Temperatures are in °C, rates in °C/min.
    """

    def __init__(
        self,
        *,
        bucket: float = 10.0,
        rate_window: float = 300.0,
        curve_window: float = 900.0,
        max_gap: float = 120.0,
        max_step: float = 5.0,
        min_rate: float = 0.05,
        ambient_limits: tuple[float, float] = (60.0, 400.0),
        stall_fraction: float = 0.25,
        warmup_fraction: float = 0.1,
    ) -> None:
        """Create estimator.

        :param bucket: Samples within this many seconds are averaged together.
        :param rate_window: Window for the rate of change regression.
        :param curve_window: Window for the curvature regression. Also the
            amount of history kept.
        :param max_gap: A gap without samples longer than this resets history.
        :param max_step: A sample deviating more than this (°C) from the previous
            bucket resets history, such as when a probe is inserted into food.
        :param min_rate: Rates below this (°C/min) are considered not rising.
        :param ambient_limits: Plausible range of estimated ambient temperature.
        :param stall_fraction: Rate below this fraction of the peak rate is a stall.
        :param warmup_fraction: Still warming up while the rate increases more than
            this fraction over the curve window.
        """
        self._rate_window = rate_window
        self._curve_window = curve_window
        self._max_gap = max_gap
        self._max_step = max_step
        self._min_rate = min_rate
        self._ambient_limits = ambient_limits
        self._stall_fraction = stall_fraction
        self._warmup_fraction = warmup_fraction
        self._temperatures = TimeBinner(bucket, curve_window)
        self._ambients = TimeBinner(bucket, rate_window)
        self._peak_rate = 0.0
        self._last_timestamp: datetime | None = None
        self._done_at: datetime | None = None

    def reset(self) -> None:
        """Forget all history."""
        self._temperatures.clear()
        self._ambients.clear()
        self._peak_rate = 0.0
        self._done_at = None

    def add(
        self,
        timestamp: datetime,
        temperature: float | None,
        ambient: float | None = None,
    ) -> None:
        """Add a raw sample.

        :param timestamp: Time of the sample.
        :param temperature: Probe temperature, None if probe is disconnected,
            which resets history.
        :param ambient: Ambient temperature, if measured.
        """
        self._last_timestamp = timestamp
        seconds = timestamp.timestamp()

        if temperature is None:
            self.reset()
            return

        bins = self._temperatures
        if bins and (
            seconds < bins.last
            or seconds - bins.last > self._max_gap
            or abs(temperature - bins.last_mean) > self._max_step
        ):
            self.reset()

        bins.add(seconds, temperature)
        if ambient is not None:
            self._ambients.add(seconds, ambient)

    def _fit(self, window: float, degree: int) -> tuple[np.ndarray, float] | None:
        """Weighted polynomial fit over window, in minutes relative to newest bin.

        Bin means are weighted by sqrt(count), the inverse of their standard error.
        Returns coefficients, lowest order first, and the weighted center of x.
        """
        time, mean, count = self._temperatures.window(window)
        if len(time) < degree + 2:
            return None
        x = (time - self._temperatures.last) / 60.0
        coef = poly.polyfit(x, mean, degree, w=np.sqrt(count))
        return coef, float(np.average(x, weights=count))

    def _ambient(self) -> float | None:
        if not self._ambients or self._ambients.last < self._temperatures.last - self._rate_window:
            return None
        _, mean, count = self._ambients.window(self._rate_window)
        return float(np.average(mean, weights=count))

    def _collecting(self, target: float | None) -> Estimate:
        assert self._temperatures
        temperature = self._temperatures.last_mean
        if target is not None and temperature >= target:
            # Already done, no history needed for that
            return Estimate(
                phase=Phase.DONE,
                temperature=temperature,
                rate=None,
                remaining=timedelta(0),
                done=self._last_timestamp,
                ambient=self._ambient(),
            )
        return Estimate(
            phase=Phase.COLLECTING,
            temperature=temperature,
            rate=None,
            remaining=None,
            done=None,
            ambient=self._ambient(),
        )

    def estimate(self, target: float | None) -> Estimate | None:
        """Estimate time until target is reached.

        Returns None when there is no current temperature, and an estimate in
        the :attr:`Phase.COLLECTING` phase while there is too little history.
        Once done, the done time stays at when the target was first reached,
        until the temperature falls below the target or the history resets.
        """
        estimate = self._estimate(target)
        if estimate is None or estimate.phase != Phase.DONE:
            self._done_at = None
            return estimate
        if self._done_at is None:
            self._done_at = estimate.done
        return replace(estimate, done=self._done_at)

    def _estimate(self, target: float | None) -> Estimate | None:
        if not self._temperatures:
            return None
        if len(self._temperatures) < 2:
            return self._collecting(target)
        span = self._temperatures.last - self._temperatures.first
        if span < self._rate_window / 2:
            return self._collecting(target)

        if (linear := self._fit(self._rate_window, 1)) is None:
            return self._collecting(target)
        coef, center = linear
        temperature = float(coef[0])
        rate = float(poly.polyder(coef)[0])

        acceleration: float | None = None
        if span >= self._curve_window / 2 and (quadratic := self._fit(self._curve_window, 2)):
            acceleration = float(poly.polyder(quadratic[0], 2)[0])
            # The linear slope is the rate at the weighted center of the
            # window, move it forward to now with a first order Taylor step.
            # Never let the correction flip the sign of the rate, which
            # happens on strongly curved segments such as fast cooling.
            corrected = rate + acceleration * (0.0 - center)
            if corrected * rate > 0:
                rate = corrected

        ambient = self._ambient()

        # Rate still increasing noticeably over the curve window
        warming = acceleration is None or (
            acceleration * self._curve_window / 60.0 > rate * self._warmup_fraction
        )

        if rate <= -self._min_rate:
            # Probe removed from the food, or moved to something colder,
            # previous peak rate is not relevant anymore.
            self._peak_rate = 0.0
        elif not warming:
            # Only track peak once heating is established, so transients after
            # inserting or moving the probe do not count.
            self._peak_rate = max(self._peak_rate, rate)

        def result(phase: Phase, remaining: float | None = None) -> Estimate:
            delta = timedelta(minutes=remaining) if remaining is not None else None
            return Estimate(
                phase=phase,
                temperature=temperature,
                rate=rate,
                remaining=delta,
                done=self._last_timestamp + delta if delta is not None else None,
                ambient=ambient,
            )

        if target is not None and temperature >= target:
            return result(Phase.DONE, 0.0)

        if rate <= -self._min_rate:
            return result(Phase.COOLING)

        if self._peak_rate > self._min_rate and rate < self._peak_rate * self._stall_fraction:
            return result(Phase.STALL)

        if rate < self._min_rate:
            return result(Phase.STEADY)

        if target is None:
            return result(Phase.WARMING_UP if warming else Phase.HEATING)

        linear_remaining = (target - temperature) / rate
        if warming:
            return result(Phase.WARMING_UP, linear_remaining)

        # Heating constant (1/min)
        k: float | None = None
        if ambient is not None and ambient > temperature:
            k = newton_rate_constant(rate, temperature, ambient)
        elif acceleration < 0:
            k, ambient = newton_fit(rate, acceleration, temperature)
            low, high = self._ambient_limits
            if ambient > high:
                # Practically linear, curvature not measurable
                ambient = None
                k = None
            elif ambient < low:
                # Implausible, clamp to lowest plausible ambient
                ambient = max(low, temperature + 1.0)
                k = newton_rate_constant(rate, temperature, ambient)

        if k is None or ambient is None:
            return result(Phase.HEATING, linear_remaining)

        # None if it will never reach target at current conditions
        return result(Phase.HEATING, newton_time_to(temperature, target, ambient, k))


class DeviceEstimator:
    """Estimate time to target for all probes of a device, from its packets.

    Feed every packet received from the device to :meth:`handle`. The layout
    is taken from :class:`PacketA0Notify`: the number of probes and whether an
    ambient temperature is reported. Temperatures from :class:`PacketA1Notify`,
    or from :class:`PacketACNotify` with the ambient of each wireless probe,
    are ignored until that is known. The target of each probe is taken from
    :class:`PacketA8Notify`, when its alarm is a target temperature.

    Probes are numbered from 1, each with its own :class:`TemperatureEstimator`.
    Estimates are updated as packets arrive.
    """

    def __init__(self, **kwargs: Any) -> None:
        """Create estimator.

        :param kwargs: Passed on to each :class:`TemperatureEstimator`.
        """
        self._kwargs = kwargs
        self._has_ambient = False
        self._estimators: dict[int, TemperatureEstimator] = {}
        self._targets: dict[int, float | None] = {}
        self._estimates: dict[int, Estimate | None] = {}

    def reset(self) -> None:
        """Forget all temperature history."""
        for estimator in self._estimators.values():
            estimator.reset()
        self._estimates.clear()

    def handle(self, timestamp: datetime, packet: Packet) -> None:
        """Handle a packet received from the device at timestamp."""
        if isinstance(packet, PacketA0Notify):
            self._handle_status(packet)
        elif isinstance(packet, PacketA1Notify):
            self._handle_temperatures(timestamp, packet)
        elif isinstance(packet, PacketA8Notify):
            self._handle_probe_status(packet)
        elif isinstance(packet, PacketACNotify):
            self._handle_wireless_probes(timestamp, packet)

    def estimate(self, probe: int) -> Estimate | None:
        """Return the current estimate of probe, None if there is none yet."""
        return self._estimates.get(probe)

    def _handle_status(self, packet: PacketA0Notify) -> None:
        self._has_ambient = packet.ambient
        probes = range(1, packet.probe_count + 1)
        self._estimators = {
            probe: self._estimators.get(probe) or TemperatureEstimator(**self._kwargs)
            for probe in probes
        }
        self._estimates = {
            probe: estimate for probe, estimate in self._estimates.items() if probe in probes
        }

    def _handle_temperatures(self, timestamp: datetime, packet: PacketA1Notify) -> None:
        probes = packet.temperatures
        ambient = None
        if self._has_ambient and probes:
            *probes, ambient = probes
        for probe, estimator in self._estimators.items():
            temperature = probes[probe - 1] if probe <= len(probes) else None
            estimator.add(timestamp, temperature, ambient)
            self._update(probe)

    def _handle_wireless_probes(self, timestamp: datetime, packet: PacketACNotify) -> None:
        for reading in packet.probes:
            if (estimator := self._estimators.get(reading.probe)) is None:
                continue
            estimator.add(timestamp, reading.temperature, reading.ambient)
            self._update(reading.probe)

    def _handle_probe_status(self, packet: PacketA8Notify) -> None:
        target = None
        if packet.alarm_type == AlarmType.TEMPERATURE_TARGET:
            target = packet.temperature_1
        self._targets[packet.probe] = target
        if packet.probe in self._estimators:
            self._update(packet.probe)

    def _update(self, probe: int) -> None:
        self._estimates[probe] = self._estimators[probe].estimate(self._targets.get(probe))
