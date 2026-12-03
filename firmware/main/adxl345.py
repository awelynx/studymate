"""Read acceleration and queue the ADXL345's hardware tap interrupts."""

from struct import unpack

ADDRESS = 0x53
G_PER_LSB = 0.0039
THRESH_TAP = 0x34  # 3.25 g, 62.5 mg per step
DUR = 0x20  # 20 ms maximum over threshold
LATENT = 0x20  # 40 ms after the first tap
WINDOW = 0xA0  # 200 ms to start the second tap after LATENT
TAP_AXES = 0x0F  # x/y/z and suppress double taps during LATENT
INT_SOURCE = 0x30
SINGLE_TAP = 0x40
DOUBLE_TAP = 0x20
TAP_INTERRUPTS = SINGLE_TAP | DOUBLE_TAP
EVENT_LIMIT = 16
TAP_POLL_MS = 20
RETRY_MS = 1000


class Accelerometer:
    def __init__(self, bus, clock_ms, boot_id=""):
        self.bus = bus
        self.clock_ms = clock_ms
        self.boot_id = boot_id
        self.started = False
        self.taps_enabled = False
        self.seq = 0
        self.events = []
        self.retry_at_ms = 0

    def initialize(self):
        if self.bus.readfrom_mem(ADDRESS, 0x00, 1) != b"\xe5":
            raise OSError("ADXL345 unavailable")
        self.bus.writeto_mem(ADDRESS, 0x2D, b"\x00")  # standby while configuring
        self.bus.writeto_mem(ADDRESS, 0x31, b"\x09")  # full resolution, ±4 g
        self.bus.writeto_mem(ADDRESS, 0x2C, b"\x08")  # 25 Hz output data rate
        self.bus.writeto_mem(ADDRESS, 0x1D, bytes((THRESH_TAP,)))
        self.bus.writeto_mem(ADDRESS, 0x21, bytes((DUR, LATENT, WINDOW)))
        self.set_taps(False)
        self.bus.writeto_mem(ADDRESS, 0x2D, b"\x08")  # measurement mode
        self.started = True

    def set_taps(self, enabled):
        # Disable all participating axes while the board is moving or playing sound.
        # An impulse during suppression must not produce a delayed single tap.
        self.bus.writeto_mem(ADDRESS, 0x2E, b"\x00")
        self.bus.writeto_mem(ADDRESS, 0x2A, bytes((TAP_AXES if enabled else 0,)))
        self.bus.readfrom_mem(ADDRESS, INT_SOURCE, 1)
        if enabled:
            self.bus.writeto_mem(ADDRESS, 0x2E, bytes((TAP_INTERRUPTS,)))
        self.taps_enabled = enabled

    def step(self, uptime_ms, suppressed):
        try:
            if not self.started:
                if uptime_ms < self.retry_at_ms:
                    return
                self.initialize()
            if self.taps_enabled == suppressed:
                self.set_taps(not suppressed)
            if suppressed:
                return
            flags = self.bus.readfrom_mem(ADDRESS, INT_SOURCE, 1)[0]
        except OSError:
            self.started = False
            self.retry_at_ms = uptime_ms + RETRY_MS
            return
        if flags & TAP_INTERRUPTS:
            self.seq += 1
            kind = "double" if flags & DOUBLE_TAP else "single"
            if len(self.events) == EVENT_LIMIT:
                self.events.pop(0)
            self.events.append({"kind": kind, "board_ms": uptime_ms, "seq": self.seq})

    def taps(self, after, boot_id, uptime_ms):
        if boot_id is not None and boot_id != self.boot_id:
            after = 0
        return {
            "boot_id": self.boot_id, "board_ms": uptime_ms,
            "events": [event for event in self.events if event["seq"] > after],
        }

    def payload(self):
        reading = {"status": "unavailable", "device_ms": None, "age_ms": None, "data_origin": "real"}
        try:
            if not self.started:
                self.initialize()
                reading["status"] = "warming_up"
                return reading
            raw = self.bus.readfrom_mem(ADDRESS, 0x32, 6)
            sampled_ms = self.clock_ms()
            axes = [round(axis * G_PER_LSB, 4) for axis in unpack("<hhh", raw)]
        except OSError:
            self.started = False
            return reading
        reading.update(status="valid", axes_g=axes, device_ms=sampled_ms, age_ms=self.clock_ms() - sampled_ms)
        return reading
