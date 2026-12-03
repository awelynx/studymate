from collections import deque
import json
import math
import struct
import sys
from types import SimpleNamespace

import pytest

from firmware.main import actuators, adxl345, oled_eyes


@pytest.fixture
def hardware(monkeypatch):
    now = [0]
    clock = SimpleNamespace(ticks_ms=lambda: now[0], ticks_add=lambda left, right: left + right,
                            ticks_diff=lambda left, right: left - right)
    monkeypatch.setattr(actuators, "time", clock)
    monkeypatch.setitem(sys.modules, "actuators", actuators)
    monkeypatch.setitem(sys.modules, "oled_eyes", oled_eyes)
    from firmware.main import action_http

    monkeypatch.setattr(action_http, "time", clock)
    connections = deque()

    class Board:
        @property
        def uptime_ms(self):
            return now[0]

        def accept(self):
            return connections.popleft() if connections else None

        def status(self):
            return {"device": "main"}

    class PWM:
        instances = []

        def __init__(self, pin, *, freq, duty_u16):
            assert pin == 4 and freq == 50 and duty_u16 == 0
            self.positions = []
            self.closed = False
            self.instances.append(self)

        def duty_u16(self, value):
            self.positions.append(value)

        def deinit(self):
            self.closed = True

    class Audio:
        TX, STEREO = 1, 2
        instances = []

        def __init__(self, channel, **kwargs):
            assert channel == 0 and kwargs == dict(sck=25, ws=19, sd=21, mode=1, bits=16, format=2, rate=16000, ibuf=4096)
            self.data = bytearray()
            self.closed = False
            self.instances.append(self)

        def write(self, data):
            assert len(data) <= actuators.CHUNK_BYTES and len(data) % 4 == 0
            self.data.extend(data)
            return len(data)

        def deinit(self):
            self.closed = True

    class Socket:
        def __init__(self, *chunks):
            self.chunks = deque(chunks)
            self.output = bytearray()
            self.closed = False

        def setblocking(self, value):
            assert not value

        def read(self, count):
            if not self.chunks:
                return None
            chunk = self.chunks.popleft()
            if chunk is not None and len(chunk) > count:
                self.chunks.appendleft(chunk[count:])
                return chunk[:count]
            return chunk

        def write(self, data):
            self.output.extend(data)
            return len(data)

        def close(self):
            self.closed = True

        def json(self):
            return json.loads(self.output.split(b"\r\n\r\n", 1)[1])

    lcd = []
    icons = []
    oled = SimpleNamespace(
        fill=lambda _: lcd.clear(), text=lambda line, *_: lcd.append(line), show=lambda: None,
        framebuf=SimpleNamespace(
            fill_rect=lambda *rect: icons.append(rect),
            hline=lambda *line: icons.append(line), vline=lambda *line: icons.append(line),
            text=lambda line, *_: lcd.append(line),
        ),
    )
    board = Board()
    controller = actuators.Actions(board, oled, int, PWM, Audio)
    readings = SimpleNamespace(payload=lambda: {"seq": 1, "status": "valid"})
    http = action_http.MainHTTP(board, readings, controller)
    http.token = b"fixture"

    def pump(n=10):
        for _ in range(n):
            controller.step()
            http.step(True)
            now[0] += 5

    return SimpleNamespace(
        controller=controller, http=http, lcd=lcd, icons=icons, pwm=PWM.instances, audio=Audio.instances, now=now,
        connect=lambda *chunks: (connections.append(sock := Socket(*chunks)), sock)[1], pump=pump,
    )


def submit(controls, action_id, kind, params, expires_ms=30_000):
    return controls.submit(action_id, kind, params, expires_ms, actuators.time.ticks_ms())


def test_adxl345_http_reports_signed_axes_and_recovers_after_disconnect(hardware):
    enabled = True
    writes = []

    def read(address, register, size):
        assert address == 0x53
        if not enabled:
            raise OSError("disconnected")
        if register == 0 and size == 1:
            return b"\xe5"
        if register == adxl345.INT_SOURCE:
            return b"\x00"
        assert (register, size) == (0x32, 6)
        return struct.pack("<hhh", -256, 128, 0)

    bus = SimpleNamespace(readfrom_mem=read, writeto_mem=lambda *request: writes.append(request))
    timestamps = iter((1234, 1239))
    hardware.http.accelerometer = adxl345.Accelerometer(bus, lambda: next(timestamps))

    def motion():
        socket = hardware.connect(b"GET /motion HTTP/1.1\r\n\r\n")
        hardware.pump()
        return socket.json()

    missing = {"device_ms": None, "age_ms": None, "data_origin": "real"}
    assert motion() == {"status": "warming_up", **missing}
    assert motion() == {"status": "valid", "axes_g": [-0.9984, 0.4992, 0],
                        "device_ms": 1234, "age_ms": 5, "data_origin": "real"}
    enabled = False
    assert motion() == {"status": "unavailable", **missing}
    enabled = True
    assert motion() == {"status": "warming_up", **missing}
    assert len(writes) == 16


def test_expression_keeps_screen_until_playback_finishes(hardware):
    controller = hardware.controller
    calls = []
    controller.eyes = SimpleNamespace(
        start=lambda expression, now: calls.append((expression, now)),
        step=lambda now: calls.append(("frame", now)),
    )
    invalid = submit(controller, "bad", "display", {"expression": "unknown"})
    assert invalid["reason"] == "invalid_expression"
    receipt = submit(controller, "eyes", "display", {"expression": "blink", "hold_s": 3})
    assert receipt["result"] == "accepted" and controller.display_until == 3000
    assert submit(controller, "eyes", "display", {"expression": "tired"}) == receipt
    reading = hardware.connect(b"GET /reading HTTP/1.1\r\n\r\n")
    hardware.pump()
    assert reading.json()["status"] == "valid"
    assert calls[:2] == [("blink", 0), ("frame", 0)]
    hardware.now[0] = 3000
    controller.step()
    assert controller.display_until is None and controller.lookup("eyes")["result"] == "done"


@pytest.mark.parametrize("expression", ["supportive", "surprised", "thinking", "relaxed", "reminder", "standby"])
def test_new_custom_expressions_are_dispatched_as_animations(hardware, expression):
    c = hardware.controller
    starts = []
    c.eyes = SimpleNamespace(start=lambda name, now: starts.append((name, now)), step=lambda *_: None)
    assert submit(c, "custom", "display", {"expression": expression, "hold_s": 1})["result"] == "accepted"
    assert starts == [(expression, 0)]
    hardware.now[0] = 1000
    c.step()
    assert c.lookup("custom")["result"] == "done"


@pytest.mark.parametrize("expression", ["supportive", "surprised", "thinking", "relaxed"])
def test_new_ai_expressions_keep_lease_and_allow_reminder_preemption(hardware, expression):
    c = hardware.controller
    c.eyes = SimpleNamespace(start=lambda *_: None, step=lambda *_: None)
    assert submit(c, "custom-ai", "display", {"source": "perception", "expression": expression, "hold_s": 3})["result"] == "accepted"
    assert submit(c, "reminder", "display", {"expression": "reminder", "hold_s": 1})["result"] == "accepted"
    assert c.lookup("custom-ai")["result"] == "done"
    hardware.now[0] = 1000
    c.step()
    c.step()
    assert c.perception_display_active() and c.display_source == "perception"


@pytest.mark.parametrize("expression", ["reminder", "standby"])
def test_control_expressions_cannot_be_used_as_ai_background_leases(hardware, expression):
    c = hardware.controller
    receipt = submit(c, "control", "display", {"source": "perception", "expression": expression, "hold_s": 3})
    assert receipt["result"] == "error" and receipt["reason"] == "invalid_perception_display"
    assert not c.perception_display_active()


def test_combined_mode_icon_and_listening_resume(hardware):
    controller = hardware.controller
    assert submit(controller, "listen", "display", {"expression": "listening"})["result"] == "done"
    assert controller.listening_shown and hardware.icons
    assert submit(controller, "mode", "display", {
        "expression": "buddy", "lines": ["Buddy mode"], "hold_s": 2,
    })["result"] == "done"
    assert hardware.lcd == ["Buddy mode"] and not controller.listening_shown
    hardware.now[0] = 1999
    controller.step()
    assert hardware.lcd == ["Buddy mode"]
    hardware.now[0] = 2000
    controller.step()
    assert controller.listening_shown and hardware.lcd == []
    assert submit(controller, "clear", "display", {"expression": "listening", "hold_s": 0})["result"] == "done"
    assert not controller.listening_shown


def test_ai_face_keeps_display_after_animation_and_expires_without_updates(hardware):
    c = hardware.controller
    c.eyes = SimpleNamespace(start=lambda *_: None, step=lambda *_: None)
    assert submit(c, "ai", "display", {"source": "perception", "expression": "happy", "hold_s": 3})["result"] == "accepted"
    hardware.now[0] = 3000
    c.step()
    assert c.lookup("ai")["result"] == "done"
    assert c.display_until is None and c.display_owned()
    assert c.status()["display_owner"] == "perception"
    reading = hardware.connect(b"GET /reading HTTP/1.1\r\n\r\n")
    hardware.pump()
    assert reading.json()["status"] == "valid"
    hardware.now[0] = 15_000
    c.step()
    assert not c.display_owned()
    assert c.status()["display_owner"] == "environment"


def test_reminder_preempts_ai_and_pending_face_resumes_without_overwriting_reminder(hardware):
    c = hardware.controller
    c.eyes = SimpleNamespace(start=lambda *_: None, step=lambda *_: None)
    submit(c, "ai", "display", {"source": "perception", "expression": "happy", "hold_s": 3})
    hardware.now[0] = 1000
    assert submit(c, "reminder", "display", {"lines": ["CO2 high"], "hold_s": 2})["result"] == "done"
    assert c.lookup("ai")["result"] == "done"
    assert hardware.lcd == ["CO2 high"] and c.status()["display_owner"] == "action"
    hardware.now[0] = 2000
    receipt = submit(c, "new-face", "display", {"source": "perception", "expression": "focus", "hold_s": 3})
    assert receipt["result"] == "busy" and receipt["reason"] == "display_priority"
    assert hardware.lcd == ["CO2 high"]
    hardware.now[0] = 3000
    c.step()
    assert hardware.lcd == [] and c.status()["display_owner"] == "perception"
    assert c.perception_shown_expression == "focus"
    hardware.now[0] = 16_999
    assert c.display_owned()
    hardware.now[0] = 17_000
    assert not c.display_owned()


def test_listening_preempts_ai_and_returns_to_face_after_listening_stops(hardware):
    c = hardware.controller
    c.eyes = SimpleNamespace(start=lambda *_: None, step=lambda *_: None)
    submit(c, "ai", "display", {"source": "perception", "expression": "happy", "hold_s": 3})
    hardware.now[0] = 100
    assert submit(c, "listen", "display", {"expression": "listening"})["result"] == "done"
    assert c.listening_shown and c.status()["display_owner"] == "listening"
    assert submit(c, "ai-2", "display", {"source": "perception", "expression": "focus", "hold_s": 3})["result"] == "busy"
    assert c.listening_shown
    submit(c, "stop-listen", "display", {"expression": "listening", "hold_s": 0})
    c.step()
    assert c.status()["display_owner"] == "perception" and not c.listening_shown


def test_ai_updates_do_not_interrupt_motor_and_retries_do_not_extend_lease(hardware):
    c = hardware.controller
    original = {"source": "perception", "expression": "focus", "hold_s": 1}
    submit(c, "ai", "display", original)
    hardware.now[0] = 1000
    c.step()
    submit(c, "motor", "gesture", {"name": "raise_hand", "hold_s": 1})
    active = c.active
    assert submit(c, "ai-busy", "display", original)["result"] == "busy"
    assert c.active is active and c.servo is not None
    lease = c.perception_display_until
    hardware.now[0] = 2000
    submit(c, "ai-busy", "display", original)
    assert c.perception_display_until == lease


@pytest.mark.parametrize("params", [
    {"source": "other", "expression": "focus"},
    {"source": "perception", "lines": ["text"], "expression": "focus"},
    {"source": "perception", "expression": "listening"},
    {"source": "perception", "expression": "focus", "hold_s": 0},
])
def test_invalid_ai_update_does_not_acquire_lease(hardware, params):
    c = hardware.controller
    assert submit(c, "bad-ai", "display", params)["result"] == "error"
    assert not c.perception_display_active()


def test_ai_render_failure_releases_lease_for_environment_fallback(hardware):
    def fail(_now):
        raise OSError("screen disconnected")

    c = hardware.controller
    c.eyes = SimpleNamespace(start=lambda *_: None, step=fail)
    submit(c, "ai-fail", "display", {"source": "perception", "expression": "happy", "hold_s": 3})
    c.step()
    assert c.lookup("ai-fail")["reason"] == "oled_write_failed"
    assert not c.display_owned()


def test_ai_lease_expiry_handles_micropython_tick_wrap(hardware):
    period = 1 << 30
    actuators.time.ticks_add = lambda a, b: (a + b) % period
    actuators.time.ticks_diff = lambda a, b: (a - b + period // 2) % period - period // 2
    c = hardware.controller
    hardware.now[0] = period - 5000
    submit(c, "ai-wrap", "display", {"source": "perception", "expression": "focus", "hold_s": 1})
    hardware.now[0] = period - 3500
    c.step()
    hardware.now[0] = 1000
    assert c.display_owned()
    hardware.now[0] = 10_000
    assert not c.display_owned()


def test_adxl345_tap_registers_queue_cursor_auth_and_actuator_guard(hardware):
    registers = {}
    source = 0

    def read(_, register, __):
        nonlocal source
        if register == 0:
            return b"\xe5"
        flags, source = source, 0
        return bytes((flags,))

    bus = SimpleNamespace(readfrom_mem=read, writeto_mem=lambda _, register, data: registers.update({register: data}))
    boot = "0123456789abcdef"
    sensor = adxl345.Accelerometer(bus, lambda: hardware.now[0], boot)
    controller = hardware.controller
    hardware.http.accelerometer = sensor
    controller.before_motion = lambda: sensor.step(hardware.now[0], True)

    def sample(flags=0):
        nonlocal source
        source = flags
        sensor.step(hardware.now[0], controller.tap_suppressed())

    def request(path, headers=b"X-StudyMate-Token: fixture\r\n"):
        socket = hardware.connect(b"GET " + path + b" HTTP/1.1\r\n" + headers + b"\r\n")
        hardware.pump()
        return socket

    sample()
    assert registers[0x1D] == bytes((adxl345.THRESH_TAP,))
    assert registers[0x21] == bytes((adxl345.DUR, adxl345.LATENT, adxl345.WINDOW))
    assert registers[0x2A] == bytes((adxl345.TAP_AXES,))
    sample(adxl345.SINGLE_TAP)
    hardware.now[0] = 50
    sample(adxl345.SINGLE_TAP | adxl345.DOUBLE_TAP)
    assert request(b"/taps", b"").json() == {"error": "unauthorized"}
    assert request(b"/taps?after=-1").json() == {"error": "invalid_tap_query"}
    assert request(b"/taps?after=1").json()["events"] == [{"seq": 2, "board_ms": 50, "kind": "double"}]
    assert request(b"/taps?after=90&boot_id=0000000000000000").json()["boot_id"] == boot
    assert len(request(b"/taps?after=90&boot_id=0000000000000000").json()["events"]) == 2

    assert submit(controller, "moving", "gesture", {"name": "raise_hand", "hold_s": 0})["result"] == "accepted"
    assert registers[0x2A] == b"\x00" and registers[0x2E] == b"\x00"
    sample(adxl345.SINGLE_TAP)
    controller.complete()
    hardware.now[0] += 999
    sample(adxl345.SINGLE_TAP)
    assert controller.tap_suppressed() and sensor.seq == 2
    hardware.now[0] += 1
    sample(adxl345.SINGLE_TAP)  # Clear the latch before arming.
    sample(adxl345.SINGLE_TAP)
    assert sensor.seq == 3
    assert submit(controller, "chime", "sound", {"name": "chime"})["result"] == "accepted"
    sample(adxl345.DOUBLE_TAP)
    assert controller.tap_suppressed() and sensor.seq == 3
    controller.complete()
    sample()
    for _ in range(adxl345.EVENT_LIMIT + 2):
        sample(adxl345.SINGLE_TAP)
    events = request(b"/taps?after=0").json()["events"]
    assert len(events) == adxl345.EVENT_LIMIT
    assert [event["seq"] for event in events] == list(range(sensor.seq - adxl345.EVENT_LIMIT + 1, sensor.seq + 1))


def test_missing_roboeyes_only_disables_legacy_animation(hardware, monkeypatch):
    monkeypatch.setitem(sys.modules, "roboeyes", None)
    controller = hardware.controller
    assert submit(controller, "blink", "display", {"expression": "blink"})["reason"] == "expression_unavailable"
    overlay = submit(controller, "overlay", "display", {"expression": "buddy", "lines": ["Buddy mode"]})
    assert overlay["result"] == "done" and hardware.lcd == ["Buddy mode"]


def test_expression_render_error_releases_display_and_keeps_http_running(hardware):
    def fail_step(_now):
        raise AttributeError("unsupported framebuffer method")

    controller = hardware.controller
    controller.eyes = SimpleNamespace(start=lambda *_: None, step=fail_step)
    assert submit(controller, "eyes", "display", {"expression": "happy"})["result"] == "accepted"
    request = hardware.connect(b"GET /reading HTTP/1.1\r\n\r\n")
    hardware.pump()
    assert controller.display_until is None and controller.lookup("eyes")["reason"] == "oled_write_failed"
    assert request.json()["status"] == "valid"


def test_display_gesture_deduplicates_and_deactivates_pwm(hardware):
    controller = hardware.controller
    display = submit(controller, "display", "display", {"lines": ["one", "two"], "hold_s": 20})
    assert display["result"] == "done" and hardware.lcd == ["one", "two"]
    assert submit(controller, "display", "display", {"lines": ["different"]}) == display
    assert hardware.lcd == ["one", "two"]
    gesture = submit(controller, "gesture", "gesture", {"name": "raise_hand", "hold_s": 3})
    assert gesture["result"] == "accepted" and controller.status()["actuators"]["servo"]["pwm_active"]
    assert submit(controller, "gesture", "gesture", {"name": "raise_hand"}) == gesture
    busy = submit(controller, "chime", "sound", {"name": "chime"})
    assert busy["result"] == "busy"
    reading = hardware.connect(b"GET /reading HTTP/1.1\r\n\r\n")
    hardware.pump(1000)
    assert reading.json() == {"seq": 1, "status": "valid"}
    assert hardware.pwm[-1].positions == [4915, 7209, 4915]
    assert hardware.pwm[-1].closed and not controller.status()["actuators"]["servo"]["pwm_active"]
    assert controller.lookup("gesture")["result"] == "done"
    assert submit(controller, "chime", "sound", {"name": "chime"}) == busy
    assert controller.display_until is not None
    hardware.now[0] = 20_000
    controller.step()
    assert controller.display_until is None


def test_action_invalid_params_expiry_and_bounded_deduplication(hardware):
    controller = hardware.controller
    assert submit(controller, "expired", "gesture", {"name": "raise_hand"}, 0)["result"] == "expired"
    assert submit(controller, "bad-display", "display", {"lines": ["test"], "hold_s": 0})["reason"] == "invalid_hold_s"
    assert submit(controller, "bad-gesture", "gesture", {"name": "raise_hand", "hold_s": 11})["reason"] == "invalid_hold_s"
    assert submit(controller, "bad-sound", "sound", {"name": "chime", "volume": True})["reason"] == "invalid_volume"
    for index in range(32):
        assert submit(controller, str(index), "display", {"lines": ["ok"]})["result"] == "done"
    assert controller.lookup("0")["result"] == "done" and controller.lookup("expired") is None
    assert len(controller.recent) == 32


def test_http_audio_stream_auth_bytes_readings_and_chime(hardware):
    controller = hardware.controller
    audio = bytes(range(256)) * 50
    body = (
        b"POST /audio HTTP/1.1\r\nX-StudyMate-Token: fixture\r\nX-Action-ID: clip\r\n"
        b"X-Expires-Ms: 30000\r\nContent-Length: " + str(len(audio)).encode() + b"\r\n\r\n"
    )
    denied = hardware.connect(body.replace(b": fixture", b": wrong") + audio[:3])
    hardware.pump()
    assert denied.output.startswith(b"HTTP/1.1 401") and controller.lookup("clip") is None
    receiver = hardware.connect(body + audio[:3], None, audio[3:121], audio[121:])
    hardware.pump(2)
    status = hardware.connect(b"GET /status HTTP/1.1\r\n\r\n")
    reading = hardware.connect(b"GET /reading HTTP/1.1\r\n\r\n")
    hardware.pump(300)
    assert reading.json()["status"] == "valid"
    assert status.json()["actuators"]["speaker"]["busy"]
    assert receiver.json()["result"] == "done" and receiver.json()["written_bytes"] == len(audio)
    started = len(hardware.audio)
    duplicate = hardware.connect(body + audio)
    hardware.pump()
    assert duplicate.json() == receiver.json() and len(hardware.audio) == started
    assert bytes(hardware.audio[-1].data[:len(audio)]) == audio and hardware.audio[-1].closed
    assert submit(controller, "sound", "sound", {"name": "chime", "volume": .02})["result"] == "accepted"
    hardware.pump(200)
    assert controller.lookup("sound")["written_bytes"] == 57_600 and hardware.audio[-1].closed

def test_board_chime_preserves_three_stereo_notes_and_fades(hardware):
    control = hardware.controller
    assert submit(control, "wave", "sound", {"name": "chime", "volume": .02})["result"] == "accepted"
    hardware.pump(150)
    samples = list(struct.iter_unpack("<hh", hardware.audio[-1].data[:actuators.SOUND_TOTAL]))
    assert len(samples) == 3 * actuators.TONE_FRAMES
    for tone, frequency in enumerate(actuators.CHIME_FREQUENCIES):
        start = tone * actuators.TONE_FRAMES
        note = samples[start:start + actuators.TONE_FRAMES]
        assert note[0] == note[-1] == (0, 0)
        for position, (left, right) in enumerate(note):
            fade = min(position, len(note) - 1 - position, 160) / 160
            ideal = int(32767 * .02 * fade * math.sin(2 * math.pi * frequency * position / actuators.RATE))
            assert left == right and abs(left - ideal) < 23
