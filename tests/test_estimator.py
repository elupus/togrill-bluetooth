import math
import random
from datetime import UTC, datetime, timedelta

import pytest

from togrill_bluetooth.packets import (
    AlarmType,
    PacketA0Notify,
    PacketA1Notify,
    PacketA7Write,
    PacketA8Notify,
    PacketACNotify,
    WirelessProbe,
)

np = pytest.importorskip("numpy")

from togrill_bluetooth.estimator import (  # noqa: E402
    DeviceEstimator,
    Phase,
    TemperatureEstimator,
    TimeBinner,
    newton_fit,
    newton_rate_constant,
    newton_time_to,
)

BASE = datetime(2026, 12, 5, 17, 45, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return BASE + timedelta(seconds=seconds)


def two_node(ambient: float, start: float, seconds: float, dt: float = 1.0):
    """Simulate a probe core heated through a surface layer.

    Gives an initial warm-up with increasing rate, followed by
    a Newton like heating curve.
    """
    surface = core = start
    t = 0.0
    while t < seconds:
        yield t, core
        surface += dt * (0.06 / 60 * (ambient - surface) - 0.036 / 60 * (surface - core))
        core += dt * (0.012 / 60 * (surface - core))
        t += dt


def feed(estimator, samples, ambient=None, seed=0):
    """Feed quantized samples with jittered interval and return last time."""
    rnd = random.Random(seed)
    next_time = 0.0
    last = 0.0
    for t, temperature in samples:
        if t < next_time:
            continue
        next_time = t + rnd.uniform(0.5, 4.0)
        estimator.add(at(t), round(temperature + rnd.gauss(0, 0.03), 1), ambient)
        last = t
    return last


def test_time_binner_mean_and_horizon():
    binner = TimeBinner(width=10, horizon=60)
    for t in range(0, 100):
        binner.add(t, float(t))
    time, mean, count = binner.window(1000)
    # Bins older than horizon dropped, means of 0..9, 10..19, ...
    np.testing.assert_array_equal(time, [40, 50, 60, 70, 80, 90])
    np.testing.assert_allclose(mean, time + 4.5)
    np.testing.assert_array_equal(count, 10)
    assert binner.last_mean == pytest.approx(94.5)


def test_time_binner_window():
    binner = TimeBinner(width=10, horizon=600)
    for t in range(0, 100):
        binner.add(t, 1.0)
    time, _, _ = binner.window(30)
    np.testing.assert_array_equal(time, [60, 70, 80, 90])


def test_time_binner_empty():
    binner = TimeBinner(width=10, horizon=60)
    assert len(binner) == 0
    assert all(len(a) == 0 for a in binner.window(60))


def test_newton_functions_roundtrip():
    k, ambient, start = 0.02, 150.0, 20.0

    def temperature(t):
        return ambient - (ambient - start) * math.exp(-k * t)

    t = 30.0
    temp = temperature(t)
    rate = k * (ambient - temp)
    acceleration = -k * rate

    assert newton_rate_constant(rate, temp, ambient) == pytest.approx(k)
    assert newton_fit(rate, acceleration, temp) == pytest.approx((k, ambient))
    assert newton_time_to(temp, temperature(50.0), ambient, k) == pytest.approx(20.0)
    assert newton_time_to(temp, ambient + 1, ambient, k) is None


def test_not_enough_data():
    estimator = TemperatureEstimator()
    assert estimator.estimate(50.0) is None
    estimator.add(at(0.0), 10.0)
    estimator.add(at(1.0), 10.1)
    estimate = estimator.estimate(50.0)
    assert estimate.phase == Phase.COLLECTING
    assert estimate.temperature == pytest.approx(10.05)
    assert estimate.rate is None
    assert estimate.remaining is None
    assert estimate.done is None
    assert estimate.ambient is None


def test_collecting_until_rate_window():
    estimator = TemperatureEstimator()
    feed(estimator, ((t, 20 + t / 60) for t in range(0, 140)))
    assert estimator.estimate(50.0).phase == Phase.COLLECTING
    feed(estimator, ((t, 20 + t / 60) for t in range(140, 160)))
    assert estimator.estimate(50.0).phase != Phase.COLLECTING


def test_done_while_collecting():
    estimator = TemperatureEstimator()
    estimator.add(at(0.0), 55.0)
    estimate = estimator.estimate(50.0)
    assert estimate.phase == Phase.DONE
    assert estimate.rate is None
    assert estimate.remaining == timedelta(0)
    assert estimate.done == at(0.0)
    assert estimator.estimate(60.0).phase == Phase.COLLECTING
    assert estimator.estimate(None).phase == Phase.COLLECTING


def test_collecting_with_ambient():
    estimator = TemperatureEstimator()
    estimator.add(at(0.0), 20.0, ambient=125.0)
    estimate = estimator.estimate(50.0)
    assert estimate.phase == Phase.COLLECTING
    assert estimate.ambient == pytest.approx(125.0)


@pytest.mark.parametrize("ambient", [None, 160.0])
def test_newton_curve(ambient):
    """Pure Newton heating, estimate should match analytic solution."""
    k = 0.01  # 1/min
    amb, start, target = 160.0, 20.0, 60.0

    def temperature(t):
        return amb - (amb - start) * math.exp(-k * t / 60)

    true_done = math.log((amb - start) / (amb - target)) / k * 60
    now = true_done - 15 * 60
    estimator = TemperatureEstimator()
    feed(estimator, ((t, temperature(t)) for t in range(int(now) + 1)), ambient)

    estimate = estimator.estimate(target)
    assert estimate.phase == Phase.HEATING
    assert estimate.remaining.total_seconds() == pytest.approx(15 * 60, rel=0.1)
    assert estimate.ambient == pytest.approx(amb, rel=0.4)


@pytest.mark.parametrize("ambient", [None, 160.0])
def test_two_node(ambient):
    target = 60.0
    samples = list(two_node(160.0, 8.0, 3 * 3600))
    true_done = next(t for t, temperature in samples if temperature >= target)

    for left in (30, 20, 10, 5):
        now = true_done - left * 60
        estimator = TemperatureEstimator()
        feed(estimator, (s for s in samples if s[0] <= now), ambient)
        estimate = estimator.estimate(target)
        assert estimate.phase in (Phase.WARMING_UP, Phase.HEATING)
        assert estimate.remaining.total_seconds() == pytest.approx(left * 60, rel=0.1, abs=60)


def test_warming_up_phase():
    """Early in the cook the rate is still increasing."""
    estimator = TemperatureEstimator()
    feed(estimator, (s for s in two_node(160.0, 8.0, 3 * 3600) if s[0] <= 15 * 60))
    estimate = estimator.estimate(60.0)
    assert estimate.phase == Phase.WARMING_UP
    assert estimate.remaining is not None


def test_done():
    estimator = TemperatureEstimator()
    feed(estimator, ((t, 40 + t / 60) for t in range(0, 1200)))
    estimate = estimator.estimate(50.0)
    assert estimate.phase == Phase.DONE
    assert estimate.remaining == timedelta(0)


def test_no_target():
    estimator = TemperatureEstimator()
    feed(estimator, ((t, 20 + t / 60) for t in range(0, 1200)))
    estimate = estimator.estimate(None)
    assert estimate.remaining is None
    assert estimate.rate == pytest.approx(1.0, rel=0.05)


def test_stall():
    """Rate drops to near zero after a period of heating."""

    def temperature(t):
        if t < 1800:
            return 40 + t / 60
        return 70 + 0.002 * (t - 1800) / 60

    estimator = TemperatureEstimator()
    for t in range(0, 1800, 10):
        estimator.add(at(t), temperature(t))
        estimator.estimate(90.0)
    for t in range(1800, 3000, 10):
        estimator.add(at(t), temperature(t))

    estimate = estimator.estimate(90.0)
    assert estimate.phase == Phase.STALL
    assert estimate.remaining is None


def test_cold_not_rising():
    estimator = TemperatureEstimator()
    feed(estimator, ((t, 5.0) for t in range(0, 1200)))
    estimate = estimator.estimate(50.0)
    assert estimate.phase == Phase.STEADY
    assert estimate.remaining is None


def test_reset_on_disconnect():
    estimator = TemperatureEstimator()
    feed(estimator, ((t, 20 + t / 60) for t in range(0, 1200)))
    assert estimator.estimate(50.0) is not None
    estimator.add(at(1201), None)
    assert estimator.estimate(50.0) is None


def test_reset_on_gap():
    estimator = TemperatureEstimator()
    feed(estimator, ((t, 20 + t / 60) for t in range(0, 1200)))
    estimator.add(at(1200 + 3600), 50.0)
    estimate = estimator.estimate(60.0)
    assert estimate.phase == Phase.COLLECTING
    assert estimate.temperature == pytest.approx(50.0)


def test_sample_rate_independent():
    """Same curve sampled at very different rates gives same estimate."""
    results = []
    for step in (1, 15):
        estimator = TemperatureEstimator()
        for t in range(0, 1800, step):
            estimator.add(at(t), round(20 + t / 60, 1))
        results.append(estimator.estimate(50.0).remaining.total_seconds())
    assert results[0] == pytest.approx(results[1], abs=30)


def test_done_timestamp():
    estimator = TemperatureEstimator()
    feed(estimator, ((t, 20 + t / 60) for t in range(0, 1200)))
    estimate = estimator.estimate(50.0)
    last = max(t for t in range(0, 1200) if estimator._last_timestamp == at(t))
    assert estimate.done == at(last) + estimate.remaining
    assert abs(estimate.done - at(1200 + 10 * 60)) < timedelta(seconds=60)


def test_idle_probe():
    """Probe lying on the bench, not inserted in anything."""
    estimator = TemperatureEstimator()
    feed(estimator, ((t, 21.0) for t in range(0, 3600)))
    estimate = estimator.estimate(60.0)
    assert estimate.phase == Phase.STEADY
    assert estimate.remaining is None
    assert estimate.done is None


def heated_then(after, seconds=3600):
    """Heat at 1 °C/min for 20 min, then follow `after`."""
    for t in range(0, seconds, 2):
        yield t, 20 + t / 60 if t < 1200 else after(t - 1200)


def run(estimator, samples, target=90.0):
    estimate = None
    for t, temperature in samples:
        estimator.add(at(t), temperature)
        estimate = estimator.estimate(target)
    return estimate


def test_removed_probe_is_cooling():
    """Probe pulled out of the food cools towards room temperature."""
    estimator = TemperatureEstimator()
    estimate = run(
        estimator,
        heated_then(lambda t: 21 + 19 * math.exp(-t / 600), seconds=1200 + 900),
    )
    assert estimate.phase == Phase.COOLING
    assert estimate.remaining is None


def test_removed_probe_settles():
    """Once settled at room temperature it is neither stall nor cooling."""
    estimator = TemperatureEstimator()
    estimate = run(
        estimator,
        heated_then(lambda t: 21 + 19 * math.exp(-t / 300), seconds=3 * 3600),
    )
    assert estimate.phase == Phase.STEADY


def test_moved_probe_no_false_stall():
    """Probe moved from hot food to a new, slowly heating, piece."""
    estimator = TemperatureEstimator()
    estimate = run(
        estimator,
        heated_then(lambda t: 30 + 0.5 * t / 60, seconds=1200 + 1800),
    )
    assert estimate.phase in (Phase.WARMING_UP, Phase.HEATING)
    assert estimate.remaining is not None


def test_jump_resets_history():
    estimator = TemperatureEstimator()
    feed(estimator, ((t, 20 + t / 60) for t in range(0, 1200)))
    assert estimator.estimate(60.0) is not None
    estimator.add(at(1201), 60.0)
    estimate = estimator.estimate(90.0)
    assert estimate.phase == Phase.COLLECTING
    assert estimate.temperature == pytest.approx(60.0)


def load_history(path):
    """Load a Home Assistant history CSV export of a temperature sensor."""
    import csv

    with open(path) as file:
        return [
            (
                datetime.fromisoformat(row["last_changed"].replace("Z", "+00:00")),
                None if row["state"] in ("unavailable", "unknown") else float(row["state"]),
            )
            for row in csv.DictReader(file)
        ]


@pytest.mark.parametrize(
    "path,target",
    [
        # Pro-05, oven setpoint 125 °C (actual ambient not measured), state
        # changes only as recorded by Home Assistant. Probe removed at the end.
        ("cook_pro05_50c.csv", 50.0),
    ],
)
def test_recorded_cook(path, target):
    """Regression guard on a real cook, error limits per time left until done."""
    from pathlib import Path

    samples = load_history(Path(__file__).parent / "data" / path)
    actual = next(ts for ts, temperature in samples if temperature and temperature >= target)

    # (minutes left, max error in minutes)
    limits = [(5, 0.5), (10, 1.0), (20, 5.0), (30, 10.0), (40, 8.0)]
    estimator = TemperatureEstimator()
    for ts, temperature in samples:
        estimator.add(ts, temperature)
        if ts >= actual:
            continue
        estimate = estimator.estimate(target)
        left = (actual - ts) / timedelta(minutes=1)
        limit = next((limit for minutes, limit in limits if left <= minutes), None)
        if limit is None:
            continue
        assert estimate.done is not None
        error = (estimate.done - actual) / timedelta(minutes=1)
        assert abs(error) <= limit, f"{left:.1f} min left: error {error:+.1f} min"
        if left <= 10:
            assert 60 <= estimate.ambient <= 125


def status(probe_count: int, ambient: bool) -> PacketA0Notify:
    return PacketA0Notify(
        battery=100,
        version_major=1,
        version_minor=0,
        function_type=0,
        probe_count=probe_count,
        ambient=ambient,
        alarm_interval=5,
        alarm_sound=True,
    )


def target(probe: int, temperature: float | None) -> PacketA8Notify:
    return PacketA8Notify(
        probe=probe,
        alarm_type=AlarmType.TEMPERATURE_TARGET if temperature else None,
        temperature_1=temperature,
    )


def feed_device(estimator: DeviceEstimator, temperatures) -> None:
    """Feed packets every 10 s for 20 min, temperatures(t) gives packet values."""
    for t in range(0, 1200, 10):
        estimator.handle(at(t), PacketA1Notify(temperatures(t)))


def test_device_estimator_probes():
    estimator = DeviceEstimator()
    estimator.handle(at(0), status(probe_count=2, ambient=False))
    estimator.handle(at(0), target(1, 50.0))
    feed_device(estimator, lambda t: [20 + t / 60, 21.0])

    estimate = estimator.estimate(1)
    assert estimate.phase == Phase.HEATING
    assert estimate.rate == pytest.approx(1.0)
    # Last sample at 1190 s is 39.83 °C, rising 1 °C/min
    assert estimate.remaining.total_seconds() == pytest.approx(610, abs=5)
    assert estimate.ambient is None
    assert estimator.estimate(2).phase == Phase.STEADY
    assert estimator.estimate(2).remaining is None


def test_device_estimator_ambient():
    """Ambient is reported last and used for all probes."""
    estimator = DeviceEstimator()
    estimator.handle(at(0), status(probe_count=2, ambient=True))
    feed_device(estimator, lambda t: [20 + t / 60, 30 + t / 60, 125.0])

    for probe in (1, 2):
        estimate = estimator.estimate(probe)
        assert estimate.phase == Phase.HEATING
        assert estimate.ambient == pytest.approx(125.0)
    assert estimator.estimate(3) is None


def test_device_estimator_waits_for_status():
    """Temperatures are ignored until the device layout is known."""
    estimator = DeviceEstimator()
    feed_device(estimator, lambda t: [20 + t / 60, 125.0])
    assert estimator.estimate(1) is None

    estimator.handle(at(1200), status(probe_count=1, ambient=True))
    for t in range(1200, 2400, 10):
        estimator.handle(at(t), PacketA1Notify([20 + t / 60, 125.0]))
    assert estimator.estimate(1).phase == Phase.HEATING
    assert estimator.estimate(1).ambient == pytest.approx(125.0)


def test_device_estimator_target_change():
    """Estimate follows target changes without new temperatures."""
    estimator = DeviceEstimator()
    estimator.handle(at(0), status(probe_count=1, ambient=False))
    feed_device(estimator, lambda t: [20 + t / 60])
    assert estimator.estimate(1).remaining is None

    estimator.handle(at(1200), target(1, 50.0))
    remaining = estimator.estimate(1).remaining
    assert remaining is not None

    estimator.handle(at(1200), target(1, 60.0))
    assert estimator.estimate(1).remaining > remaining

    estimator.handle(at(1200), target(1, None))
    assert estimator.estimate(1).remaining is None


def test_device_estimator_missing_probe():
    """Probes missing from the packet, or reported as None, have no estimate."""
    estimator = DeviceEstimator()
    estimator.handle(at(0), status(probe_count=3, ambient=True))
    feed_device(estimator, lambda t: [20 + t / 60, None, 125.0])

    assert estimator.estimate(1).phase == Phase.HEATING
    assert estimator.estimate(2) is None
    assert estimator.estimate(3) is None


def test_device_estimator_status_keeps_history():
    """Repeated status packets, as on reconnect, keep the history."""
    estimator = DeviceEstimator()
    estimator.handle(at(0), status(probe_count=2, ambient=False))
    feed_device(estimator, lambda t: [20 + t / 60, 20 + t / 60])
    estimator.handle(at(1200), status(probe_count=2, ambient=False))
    assert estimator.estimate(1).phase == Phase.HEATING

    estimator.handle(at(1200), status(probe_count=1, ambient=False))
    assert estimator.estimate(1).phase == Phase.HEATING
    assert estimator.estimate(2) is None


def test_device_estimator_kwargs_and_reset():
    estimator = DeviceEstimator(rate_window=60.0)
    estimator.handle(at(0), status(probe_count=1, ambient=False))
    for t in range(0, 40, 10):
        estimator.handle(at(t), PacketA1Notify([20 + t / 60]))
    # A 60 s rate window needs 30 s of history, the default needs 150 s
    assert estimator.estimate(1).phase != Phase.COLLECTING

    estimator.reset()
    assert estimator.estimate(1) is None


def test_device_estimator_ignores_other_packets():
    estimator = DeviceEstimator()
    estimator.handle(at(0), PacketA7Write(probe=1, time=timedelta(minutes=1)))
    assert estimator.estimate(1) is None


def wireless(probe: int, temperature: float | None, ambient: float | None) -> WirelessProbe:
    connected = temperature is not None
    return WirelessProbe(
        probe=probe,
        temperature=temperature,
        ambient=ambient,
        battery=100 if connected else None,
        chip_temperature=30 if connected else None,
    )


def test_device_estimator_wireless_probes():
    estimator = DeviceEstimator()
    estimator.handle(at(0), status(probe_count=2, ambient=False))
    estimator.handle(at(0), target(1, 50.0))
    for t in range(0, 1200, 1):
        estimator.handle(
            at(t),
            PacketACNotify(
                probes=[wireless(1, round(20 + t / 60, 1), 125), wireless(2, None, None)]
            ),
        )

    estimate = estimator.estimate(1)
    assert estimate.phase == Phase.HEATING
    assert estimate.ambient == pytest.approx(125.0)
    assert estimate.remaining is not None
    assert estimator.estimate(2) is None


def test_device_estimator_wireless_probe_disconnect():
    estimator = DeviceEstimator()
    estimator.handle(at(0), status(probe_count=1, ambient=False))
    for t in range(0, 300, 1):
        estimator.handle(at(t), PacketACNotify(probes=[wireless(1, 20 + t / 60, 25)]))
    assert estimator.estimate(1).phase != Phase.COLLECTING

    estimator.handle(at(300), PacketACNotify(probes=[wireless(1, None, None)]))
    assert estimator.estimate(1) is None


def test_device_estimator_wireless_unknown_probe():
    estimator = DeviceEstimator()
    estimator.handle(at(0), status(probe_count=1, ambient=False))
    estimator.handle(at(0), PacketACNotify(probes=[wireless(3, 20.0, 25)]))
    assert estimator.estimate(1) is None
    assert estimator.estimate(3) is None


def test_done_time_is_kept():
    estimator = TemperatureEstimator()
    feed(estimator, ((t, 20 + t / 60) for t in range(0, 1800)))
    first = estimator.estimate(45.0)
    assert first.phase == Phase.DONE
    assert first.remaining == timedelta(0)

    feed(estimator, ((t, 20 + t / 60) for t in range(1800, 2400)))
    later = estimator.estimate(45.0)
    assert later.phase == Phase.DONE
    assert later.done == first.done


def test_done_time_restarts_below_target():
    estimator = TemperatureEstimator()
    feed(estimator, ((t, 20 + t / 60) for t in range(0, 1800)))
    first = estimator.estimate(45.0)
    assert first.phase == Phase.DONE

    # Target raised above the current temperature
    assert estimator.estimate(60.0).phase != Phase.DONE
    feed(estimator, ((t, 20 + t / 60) for t in range(1800, 2400)))
    later = estimator.estimate(45.0)
    assert later.phase == Phase.DONE
    assert later.done == at(2399)


def test_done_time_restarts_after_reset():
    estimator = TemperatureEstimator()
    feed(estimator, ((t, 20 + t / 60) for t in range(0, 1800)))
    assert estimator.estimate(45.0).phase == Phase.DONE

    estimator.add(at(1800), None)
    estimator.add(at(1801), 55.0)
    estimate = estimator.estimate(45.0)
    assert estimate.phase == Phase.DONE
    assert estimate.done == at(1801)
