from collections import deque
import json
import math
import struct
import sys
from types import SimpleNamespace

import pytest

from firmware.main import actuators


@pytest.fixture
def hardware(monkeypatch):
    now = [0]
    clock = SimpleNamespace(ticks_ms=lambda: now[0], ticks_add=lambda left, right: left + right,
                            ticks_diff=lambda left, right: left - right)
    monkeypatch.setattr(actuators, "time", clock)
    monkeypatch.setitem(sys.modules, "actuators", actuators)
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
    oled = SimpleNamespace(fill=lambda _: lcd.clear(), text=lambda line, *_: lcd.append(line), show=lambda: None)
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
        controller=controller, lcd=lcd, pwm=PWM.instances, audio=Audio.instances, now=now,
        connect=lambda *chunks: (connections.append(sock := Socket(*chunks)), sock)[1], pump=pump,
    )


def submit(controls, action_id, kind, params, expires_ms=30_000):
    return controls.submit(action_id, kind, params, expires_ms, actuators.time.ticks_ms())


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
    assert hardware.pwm[-1].positions == [4915, 5407, 4915]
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
