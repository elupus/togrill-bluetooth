"""Estimate when a probe will reach its target temperature.

Feed raw samples with their timestamp as they arrive with
:meth:`TemperatureEstimator.add`, at any rate and with any jitter. The estimator does its own filtering:

* Samples are averaged into fixed time buckets, which removes the dependence
  on the notification rate and reduces quantization noise (0.1 °C steps).
* The current rate of change is a weighted linear regression over a short
  window, so single noisy samples have little effect.
* The acceleration of the curve is a quadratic regression over a longer
  window.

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

During the initial warm-up, while heat is still penetrating to the core, the
rate is increasing and the model does not apply. A linear extrapolation is
used in that phase, as well as whenever the model can not be fitted.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum


class Phase(StrEnum):
    """Phase of the cook."""

    UNKNOWN = "unknown"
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

    rate: float
    """Filtered rate of change (°C/min)."""

    remaining: timedelta | None
    """Time left until target is reached, None if it can not be estimated."""

    done: datetime | None
    """Time when target is expected to be reached, None if it can not be estimated."""

    ambient: float | None
    """Measured, or estimated, ambient temperature (°C)."""


def _polyfit(points: list[tuple[float, float, float]], degree: int) -> list[float] | None:
    """Weighted least squares polynomial fit of (x, y, weight) points.

    Returns coefficients lowest order first, None if the system is singular.
    """
    size = degree + 1
    if len(points) < size + 1:
        return None

    matrix = [[0.0] * (size + 1) for _ in range(size)]
    for x, y, w in points:
        powers = [x**i for i in range(2 * size - 1)]
        for row in range(size):
            for col in range(size):
                matrix[row][col] += w * powers[row + col]
            matrix[row][size] += w * powers[row] * y

    # Gaussian elimination with partial pivoting
    for col in range(size):
        pivot = max(range(col, size), key=lambda row: abs(matrix[row][col]))
        if abs(matrix[pivot][col]) < 1e-12:
            return None
        matrix[col], matrix[pivot] = matrix[pivot], matrix[col]
        for row in range(col + 1, size):
            factor = matrix[row][col] / matrix[col][col]
            for k in range(col, size + 1):
                matrix[row][k] -= factor * matrix[col][k]

    result = [0.0] * size
    for row in reversed(range(size)):
        acc = matrix[row][size] - sum(matrix[row][k] * result[k] for k in range(row + 1, size))
        result[row] = acc / matrix[row][row]
    return result


@dataclass
class _Bucket:
    start: float
    count: int = 0
    temperature: float = 0.0
    ambient: float = 0.0
    ambient_count: int = 0

    @property
    def time(self) -> float:
        return self.start

    def add(self, temperature: float, ambient: float | None) -> None:
        self.count += 1
        self.temperature += (temperature - self.temperature) / self.count
        if ambient is not None:
            self.ambient_count += 1
            self.ambient += (ambient - self.ambient) / self.ambient_count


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
        self._bucket_size = bucket
        self._rate_window = rate_window
        self._curve_window = curve_window
        self._max_gap = max_gap
        self._max_step = max_step
        self._min_rate = min_rate
        self._ambient_limits = ambient_limits
        self._stall_fraction = stall_fraction
        self._warmup_fraction = warmup_fraction
        self._buckets: deque[_Bucket] = deque()
        self._peak_rate = 0.0
        self._last_timestamp: datetime | None = None

    def reset(self) -> None:
        """Forget all history."""
        self._buckets.clear()
        self._peak_rate = 0.0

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

        if self._buckets:
            last = self._buckets[-1]
            if (
                seconds < last.start
                or seconds - last.start > self._max_gap
                or abs(temperature - last.temperature) > self._max_step
            ):
                self.reset()

        if not self._buckets or seconds - self._buckets[-1].start >= self._bucket_size:
            self._buckets.append(_Bucket(start=seconds))
        self._buckets[-1].add(temperature, ambient)

        horizon = seconds - self._curve_window
        while self._buckets and self._buckets[0].start < horizon:
            self._buckets.popleft()

    def _points(self, window: float) -> list[tuple[float, float, float]]:
        """Points as (minutes relative to newest, temperature, weight)."""
        now = self._buckets[-1].time
        return [
            ((bucket.time - now) / 60.0, bucket.temperature, float(bucket.count) ** 0.5)
            for bucket in self._buckets
            if now - bucket.time <= window
        ]

    def _ambient(self) -> float | None:
        values = [
            (bucket.ambient, bucket.ambient_count)
            for bucket in self._buckets
            if bucket.ambient_count and self._buckets[-1].time - bucket.time <= self._rate_window
        ]
        if not values:
            return None
        return sum(v * c for v, c in values) / sum(c for _, c in values)

    def estimate(self, target: float | None) -> Estimate | None:
        """Estimate time until target is reached.

        Returns None when there is not enough history yet.
        """
        if len(self._buckets) < 2:
            return None
        span = self._buckets[-1].time - self._buckets[0].time
        if span < self._rate_window / 2:
            return None

        rate_points = self._points(self._rate_window)
        linear = _polyfit(rate_points, 1)
        if linear is None:
            return None
        temperature, rate = linear

        acceleration: float | None = None
        if span >= self._curve_window / 2:
            quadratic = _polyfit(self._points(self._curve_window), 2)
            if quadratic is not None:
                acceleration = 2 * quadratic[2]
                # The linear slope is the rate at the weighted center of the
                # window, move it forward to now using the acceleration.
                # Never let the correction flip the sign of the rate, which
                # happens on strongly curved segments such as fast cooling.
                center = sum(x * w for x, _, w in rate_points) / sum(w for *_, w in rate_points)
                corrected = rate - acceleration * center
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
            return result(Phase.UNKNOWN)

        if target is None:
            return result(Phase.WARMING_UP if warming else Phase.HEATING)

        linear_remaining = (target - temperature) / rate
        if warming:
            return result(Phase.WARMING_UP, linear_remaining)

        # Heating constant (1/min)
        k: float | None = None
        if ambient is not None and ambient > temperature:
            k = rate / (ambient - temperature)
        elif acceleration < 0:
            k = -acceleration / rate
            ambient = temperature + rate / k
            low, high = self._ambient_limits
            if ambient > high:
                # Practically linear, curvature not measurable
                ambient = None
                k = None
            elif ambient < low:
                # Implausible, clamp to lowest plausible ambient
                ambient = max(low, temperature + 1.0)
                k = rate / (ambient - temperature)

        if k is None or ambient is None:
            return result(Phase.HEATING, linear_remaining)

        if ambient <= target:
            # Will never reach target at current conditions
            return result(Phase.HEATING, None)

        remaining = math.log((ambient - temperature) / (ambient - target)) / k
        return result(Phase.HEATING, remaining)
