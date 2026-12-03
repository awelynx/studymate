"""Main board boot entry point: SCD4x, OLED, and authenticated actions."""

import time

from device_http import BOOT_ID, Device, LOOP_MS

DEVICE = "main"
PORT = 80
HOSTNAME = "studymate-feather"


class Readings:
    def __init__(self, bus, sensor):
        self.bus = bus
        self.sensor = sensor
        self.started = False
        self.sampled = time.ticks_ms()
        self.due = self.sampled
        self.seq = 0
        self.state = "warming_up"
        self.values = (None, None, None)

    def step(self):
        now = time.ticks_ms()
        if time.ticks_diff(now, self.due) < 0:
            return
        try:
            if not self.started:
                self.sensor.start(self.bus)
                self.started = True
                self.due = time.ticks_add(time.ticks_ms(), self.sensor.PERIOD_MS)
                if self.state != "warming_up":
                    self.publish("warming_up")
                return
            current = self.sensor.read(self.bus)
            if current is None:
                return
            self.publish("valid", current)
        except self.sensor.CRCError:
            self.publish("crc_error")
        except OSError:
            self.started = False
            self.publish("sensor_missing")
        self.due = time.ticks_add(time.ticks_ms(), self.sensor.PERIOD_MS)

    def publish(self, status, values=(None, None, None)):
        self.seq += 1
        self.sampled = time.ticks_ms()
        self.state, self.values = status, values

    def payload(self):
        co2, temperature, humidity = self.values
        return {
            "boot_id": BOOT_ID, "seq": self.seq, "age_ms": max(0, time.ticks_diff(time.ticks_ms(), self.sampled)),
            "status": self.state, "co2_ppm": co2, "temperature_c": temperature, "humidity_pct": humidity,
        }


def display(oled, readings, connected):
    oled.fill(0)
    co2, temperature, humidity = readings.values
    if co2 is None:
        oled.text(readings.state, 0, 0)
    else:
        oled.text("CO2 %d ppm" % co2, 0, 0)
        oled.text("T %.1f C" % temperature, 0, 8)
        oled.text("RH %.1f%%" % humidity, 0, 16)
    oled.text("WiFi " + ("online" if connected else "offline"), 0, 24)
    oled.show()


def run():
    device = Device(DEVICE, HOSTNAME, PORT)
    # Start WLAN with as little allocated as possible on the Feather.
    device.wifi()

    import machine
    from machine import Pin, SoftI2C
    from action_http import MainHTTP
    from actuators import Actions
    from adxl345 import Accelerometer, TAP_POLL_MS
    import scd4x

    bus = SoftI2C(scl=Pin(20), sda=Pin(22), freq=100000)
    readings = Readings(bus, scd4x)
    try:
        from ssd1306 import SSD1306_I2C

        oled = SSD1306_I2C(128, 32, bus, addr=0x3C)
    except (ImportError, OSError, MemoryError):
        oled = None
        device.last_error = "oled_missing"
    accelerometer = Accelerometer(bus, device.clock_ms, BOOT_ID)
    actions = Actions(
        device, oled, Pin, getattr(machine, "PWM", None), getattr(machine, "I2S", None),
        before_motion=lambda: accelerometer.step(device.uptime_ms, True),
    )
    http = MainHTTP(device, readings, actions, accelerometer=accelerometer)
    shown = None

    while True:
        connected = device.wifi()
        readings.step()
        accelerometer.step(device.uptime_ms, actions.tap_suppressed())
        actions.step()
        state = (readings.seq, connected)
        if (
            actions.display_until is not None
            or actions.listening_shown
            or actions.perception_display_active()
        ):
            shown = None
        elif oled is not None and state != shown:
            try:
                display(oled, readings, connected)
            except OSError:
                device.last_error = "oled_write_failed"
            shown = state
        http.step(connected)
        if http.requests or actions.active is not None:
            delay = 5
        else:
            delay = TAP_POLL_MS if accelerometer.started else LOOP_MS
        time.sleep_ms(delay)


if __name__ == "__main__":
    run()
