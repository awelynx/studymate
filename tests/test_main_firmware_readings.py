from collections import deque
from types import SimpleNamespace

import pytest

from firmware.main import main, scd4x


@pytest.fixture
def sensor(monkeypatch):
    clock = SimpleNamespace(now=0)

    def blocking_sleep(milliseconds):
        # The sensor's documented read commands each need a short settle.
        assert milliseconds <= 1

    clock.ticks_ms = lambda: clock.now
    clock.ticks_add = lambda now, duration: now + duration
    clock.ticks_diff = lambda later, earlier: later - earlier
    clock.sleep_ms = blocking_sleep
    monkeypatch.setattr(main, "time", clock)
    monkeypatch.setattr(scd4x, "time", clock)

    class Bus:
        def __init__(self):
            self.writes = []
            self.replies = deque()
            self.connected = True

        def writeto(self, address, data):
            assert address == scd4x.ADDRESS
            if not self.connected:
                raise OSError("sensor unplugged")
            self.writes.append((clock.now, data.hex()))

        def readfrom(self, address, count):
            assert address == scd4x.ADDRESS
            data = self.replies.popleft()
            assert len(data) == count
            return data

    bus = Bus()
    readings = main.Readings(bus, scd4x, "boot")

    def step(now):
        clock.now = now
        readings.step()

    return bus, readings, step


def frame(*values):
    result = bytearray()
    for value in values:
        word = value.to_bytes(2, "big")
        result.extend(word)
        result.append(scd4x.crc(word))
    return result


def test_two_file_update_keeps_original_scd4x_driver_compatible(monkeypatch):
    clock = SimpleNamespace(now=0)
    clock.ticks_ms = lambda: clock.now
    clock.ticks_add = lambda a, b: a + b
    clock.ticks_diff = lambda a, b: a - b
    monkeypatch.setattr(main, "time", clock)
    started = []
    legacy = SimpleNamespace(
        PERIOD_MS=5000, CRCError=ValueError, start=lambda bus: started.append(bus),
        read=lambda bus: (900, 24.0, 40.0),
    )
    readings = main.Readings("bus", legacy, "legacy-boot")
    readings.step()
    assert started == ["bus"] and readings.phase == "read"
    clock.now = 5000
    readings.step()
    assert readings.payload()["co2_ppm"] == 900
    assert readings.payload()["status"] == "valid"


def test_two_file_update_keeps_original_accelerometer_constructor_compatible():
    def legacy(bus, boot_id):
        return (bus, boot_id)

    assert main.make_accelerometer(legacy, "bus", SimpleNamespace(uptime_ms=0), "boot") == ("bus", "boot")

    def current(bus, clock, boot_id):
        return (bus, clock(), boot_id)

    device = SimpleNamespace(clock_ms=lambda: 123)
    assert main.make_accelerometer(current, "bus", device, "boot") == ("bus", 123, "boot")


def test_scd_start_leaves_main_loop_free_and_polls_not_ready_at_bounded_rate(sensor):
    bus, readings, step = sensor
    step(0)
    step(499)
    assert bus.writes == [(0, "3f86")]
    step(500)
    step(5499)
    assert bus.writes[-1] == (500, "21b1")
    bus.replies.extend([frame(0), frame(1), frame(1250, 27000, 32500)])
    step(5500)
    step(5501)
    step(5599)
    assert bus.writes.count((5500, "e4b8")) == 1
    assert bus.writes[-1] == (5500, "e4b8")
    assert readings.payload()["status"] == "warming_up"
    step(5600)
    assert bus.writes[-2:] == [(5600, "e4b8"), (5600, "ec05")]
    assert readings.payload() == {
        "boot_id": "boot", "seq": 1, "age_ms": 0, "status": "valid", "co2_ppm": 1250,
        "temperature_c": pytest.approx(27.10, abs=0.01), "humidity_pct": pytest.approx(49.59, abs=0.01),
    }


def test_missing_sensor_recovers_and_crc_error_does_not_publish_a_reading(sensor):
    bus, readings, step = sensor
    bus.connected = False
    step(0)
    assert readings.payload()["status"] == "sensor_missing"
    bus.connected = True
    step(4999)
    assert bus.writes == []
    step(5000)
    step(5500)
    assert bus.writes == [(5000, "3f86"), (5500, "21b1")]
    assert readings.payload()["status"] == "warming_up"

    bad = frame(1200, 27000, 32500)
    bad[-1] ^= 0xFF
    bus.replies.extend([frame(1), bad, frame(1), frame(810, 27000, 32500)])
    step(10500)
    assert readings.payload()["status"] == "crc_error"
    assert readings.payload()["co2_ppm"] is None
    step(15500)
    assert readings.payload()["status"] == "valid"
    assert readings.payload()["co2_ppm"] == 810
