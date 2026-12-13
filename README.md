# ToGrill Bluetooth Library

ToGrill is a Python library for communicating with ToGrill Bluetooth-enabled devices, such as smart grilling thermometers. It provides tools for scanning, connecting, and interacting with these devices, including reading probe temperatures, setting timers, and configuring temperature ranges.

It's main target use is for integration into Home Assistant integrations.

## Features

- Scan for ToGrill Bluetooth devices
- Connect and interact with devices using BLE
- Read probe temperatures and device status
- Set timers and temperature ranges
- Command-line interface for easy usage and scripting

## Command-Line Interface

### Commands

- scan
  Scan for nearby ToGrill Bluetooth devices and display their information.

- connect `address`
  Connect to a device by Bluetooth address. This command opens a group of subcommands:
  Commands can be chained to perform multiple actions in one connection.

  - list
    List all GATT services and characteristics, and read available data.

  - timer `probe` `seconds`
    Set a timer on the specified probe for a given number of seconds.

  - range `probe` `minimum` `maximum`
    Set a minimum and maximum temperature range for a probe.

  - target `probe` `target`
    Set a target temperature for a probe.

  - wait
    Wait indefinitely, keeping the connection open.

### Examples

- `togrill-bluetooth scan`
- `togrill-bluetooth connect AA:BB:CC:DD:EE:FF list wait`
- `togrill-bluetooth connect AA:BB:CC:DD:EE:FF timer 1 600`
- `togrill-bluetooth connect AA:BB:CC:DD:EE:FF range 1 50.0 80.0`
- `togrill-bluetooth connect AA:BB:CC:DD:EE:FF target 1 65.0`
- `togrill-bluetooth connect AA:BB:CC:DD:EE:FF wait`

## Estimating time to target

`TemperatureEstimator` predicts when a probe will reach its target temperature.
Feed it raw samples as they arrive, at any rate; it buckets, smooths and fits
the data internally using Newton's law of heating, with a linear fallback while
the probe is still warming up.

The estimator requires numpy, which is an optional dependency:

```
pip install togrill-bluetooth[estimator]
```

```python
from togrill_bluetooth.estimator import Phase, TemperatureEstimator

estimator = TemperatureEstimator()

# on every temperature notification
estimator.add(timestamp, temperature, ambient=ambient_or_none)

if (estimate := estimator.estimate(target)) is not None:  # None without temperature
    estimate.phase      # collecting, steady, cooling, warming_up, heating, stall, done
    estimate.remaining  # timedelta, or None if it can not be estimated
    estimate.done       # datetime when target is expected, timestamp + remaining
    estimate.rate       # filtered °C/min, None without enough history
    estimate.ambient    # measured or estimated ambient temperature
```

To estimate all probes of a device, feed every packet received from it to
`DeviceEstimator`. It learns the number of probes and whether an ambient
temperature is reported from `PacketA0Notify`, the target of each probe from
`PacketA8Notify`, and keeps an estimator per probe, numbered from 1:

```python
from togrill_bluetooth.estimator import DeviceEstimator

estimator = DeviceEstimator()

# on every packet from the device
estimator.handle(timestamp, packet)

estimate = estimator.estimate(probe=1)  # None while the probe has no temperature
```

Passing `None` as temperature (probe disconnected) or a long gap between samples
resets the history.
