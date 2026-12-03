"""Cooperative OLED, PWM and I²S actions for the Feather main board."""

import math
import struct
import time

try:
    import micropython
except ImportError:
    class micropython:
        @staticmethod
        def viper(function):
            return function

    def ptr16(buffer):
        return memoryview(buffer).cast("H")

REST_NS = 1_500_000
RAISED_NS = 1_650_000
SERVO_PERIOD_NS = 20_000_000
SERVO_SETTLE_MS = 750  # Full move at the bench before PWM was removed.
SERVO_START_MS = 65
RATE = 16_000
PCM_LIMIT = 10 * RATE * 4
CHUNK_BYTES = 1024
I2S_BUFFER_BYTES = 4096
I2S_TAIL_BYTES = 8192
I2S_TAIL_MS = 100
CHIME_FREQUENCIES = (523, 659, 784)
CHIME_STEPS = tuple(round(frequency * (1 << 24) / RATE) for frequency in CHIME_FREQUENCIES)
TONE_FRAMES = RATE * 3 // 10
SOUND_TOTAL = len(CHIME_FREQUENCIES) * TONE_FRAMES * 4
RECENT_IDS = 32
PERCEPTION_LEASE_MS = 15000
ACTUATORS = {"display": "oled", "gesture": "servo", "sound": "speaker", "audio": "speaker"}
CUSTOM_EXPRESSIONS = ("supportive", "surprised", "thinking", "relaxed", "reminder", "standby")
ANIMATED_EXPRESSIONS = ("blink", "happy", "tired") + CUSTOM_EXPRESSIONS
EXPRESSIONS = ANIMATED_EXPRESSIONS + ("listening", "focus", "buddy")
SERVO_TAP_GUARD_MS = 1000
DRIVER_ERRORS = (OSError, RuntimeError, ValueError, MemoryError)
DISPLAY_ERRORS = DRIVER_ERRORS + (ImportError, AttributeError)


def chime_wave():
    wave = bytearray(512)
    for index in range(256):
        sample = int(32767 * math.sin(2 * math.pi * index / 256))
        struct.pack_into("<H", wave, index * 2, sample + 32767)
    return wave


CHIME_WAVE = chime_wave()


@micropython.viper
def write_chime_frames(buffer, wave, offset: int, position: int, frames: int, step: int, amplitude: int):
    samples = ptr16(buffer)
    sine = ptr16(wave)
    tone_frames = int(TONE_FRAMES)
    for index in range(frames):
        frame = position + index
        phase = ((frame * step) >> 16) & 255
        value = ((int(sine[phase]) - 32767) * amplitude) >> 15
        fade = frame
        if tone_frames - 1 - frame < fade:
            fade = tone_frames - 1 - frame
        if fade < 160:
            # 205 / 32768 approximates 1 / 160 for the edge envelope.
            value = (value * fade * 205) >> 15
        sample = value & 65535
        center = (offset + index) * 2
        samples[center] = sample
        samples[center + 1] = sample


def valid_id(value):
    return isinstance(value, str) and 1 <= len(value) <= 64 and all(
        "a" <= letter <= "z" or "A" <= letter <= "Z" or "0" <= letter <= "9" or letter in "-_"
        for letter in value
    )


def validate_params(kind, params):
    if not isinstance(params, dict):
        raise ValueError("invalid_params")
    if kind == "display":
        if set(params) - {"lines", "expression", "hold_s", "source"}:
            raise ValueError("invalid_params")
        if "source" in params:
            if params["source"] != "perception":
                raise ValueError("invalid_source")
            if (
                "lines" in params or params.get("expression") not in EXPRESSIONS
                or (params.get("expression") == "listening" and params.get("hold_s") in (None, 0))
                or params.get("expression") == "reminder"
            ):
                raise ValueError("invalid_perception_display")
        expression = params.get("expression")
        if "expression" in params and expression not in EXPRESSIONS:
            raise ValueError("invalid_expression")
        if expression == "listening" and "hold_s" not in params and "lines" not in params:
            return params
        lines = params.get("lines", [] if expression else None)
        if not isinstance(lines, list) or len(lines) > 2 or not all(
            isinstance(line, str) and len(line) <= 16 and all(32 <= ord(char) <= 126 for char in line)
            for line in lines
        ):
            raise ValueError("invalid_lines")
        if expression == "listening" and params.get("hold_s") == 0 and "lines" not in params:
            if type(params["hold_s"]) in (int, float):
                return params
        field, default, low, high = ("hold_s", 20, 1, 60) if "lines" in params else ("hold_s", 3, 1, 10)
    elif kind == "gesture":
        if set(params) - {"name", "hold_s"} or params.get("name") != "raise_hand":
            raise ValueError("invalid_gesture")
        field, default, low, high = "hold_s", 3, 0, 10
    elif kind == "sound":
        if set(params) - {"name", "volume"} or params.get("name") != "chime":
            raise ValueError("invalid_sound")
        field, default, low, high = "volume", 0.2, 0, 1
    else:
        raise ValueError("invalid_kind")
    value = params.get(field, default)
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError("invalid_" + field)
    return dict(params, **{field: value})


class Actions:
    def __init__(self, device, oled, pin, pwm, i2s, *, before_motion=None):
        self.device, self.oled, self.pin, self.pwm, self.i2s = device, oled, pin, pwm, i2s
        self.ready = {"oled": oled is not None, "servo": False, "speaker": False}
        self.init_errors = {"oled": None if oled is not None else "oled_missing", "servo": None, "speaker": None}
        self.recent, self.order, self.last = {}, [], {}
        self.active = None
        self.last_action = None
        self.display_until = None
        self.display_source = None
        self.perception_display_until = None
        self.perception_expression = self.perception_shown_expression = None
        self.eyes = None
        self.listening = self.listening_shown = False
        self.servo = self.audio = None
        self.servo_tap_guard_until = None
        self.before_motion = before_motion
        for name, construct in (("servo", self.open_servo), ("speaker", self.open_audio)):
            try:
                driver = construct()
                driver.deinit()
                self.ready[name] = True
            except DRIVER_ERRORS:
                self.init_errors[name] = name + "_init_failed"

    def perception_display_active(self):
        if self.perception_display_until is None:
            return False
        if time.ticks_diff(self.perception_display_until, time.ticks_ms()) > 0:
            return True
        self.clear_perception_display()
        return False

    def clear_perception_display(self):
        self.perception_display_until = None
        self.perception_expression = self.perception_shown_expression = None
        if self.display_source == "perception":
            self.display_source = None

    def refresh_perception_display(self, expression):
        self.perception_expression = expression
        self.perception_display_until = time.ticks_add(time.ticks_ms(), PERCEPTION_LEASE_MS)

    def display_owned(self):
        return (
            self.display_until is not None or self.listening_shown
            or self.perception_display_active()
        )

    def interrupt_perception_display(self):
        if self.display_source != "perception":
            return
        if self.active is not None and self.active["kind"] == "display":
            self.complete()
        self.display_until = None
        self.display_source = None

    def update_perception_display(self):
        if not self.perception_display_active():
            return
        if self.listening or self.display_until is not None or self.active is not None:
            return
        if self.display_source != "perception" or self.perception_shown_expression != self.perception_expression:
            self.draw_display(self.perception_expression, ())
            self.display_source = "perception"
            self.perception_shown_expression = self.perception_expression

    def open_servo(self):
        if self.pwm is None:
            raise RuntimeError("PWM unavailable")
        return self.pwm(self.pin(4), freq=50, duty_u16=0)

    def open_audio(self):
        if self.i2s is None:
            raise RuntimeError("I2S unavailable")
        return self.i2s(
            0, sck=self.pin(25), ws=self.pin(19), sd=self.pin(21), mode=self.i2s.TX,
            bits=16, format=self.i2s.STEREO, rate=RATE, ibuf=I2S_BUFFER_BYTES,
        )

    def status(self):
        active_actuator = ACTUATORS[self.active["kind"]] if self.active else None
        actuators = {}
        for name in self.ready:
            actuators[name] = {
                "initialized": self.ready[name],
                "initialization_error": self.init_errors[name],
                "busy": active_actuator == name,
                "last_action": self.last.get(name),
            }
        actuators["servo"]["pwm_active"] = self.servo is not None
        return {
            "uptime_ms": self.device.uptime_ms,
            "last_action": self.last_action,
            "actuators": actuators,
            "perception_display_active": self.perception_display_active(),
            "display_owner": self.display_source or "environment",
        }

    def lookup(self, action_id):
        if self.active is not None and self.active["id"] == action_id:
            return self.receipt(action_id, self.active["kind"], "accepted")
        return self.recent.get(action_id)

    def receipt(self, action_id, kind, result, reason=None, written=None):
        return {
            "id": action_id, "kind": kind, "result": result, "reason": reason,
            "completed_ms": None if result == "accepted" else self.device.uptime_ms,
            "written_bytes": written,
        }

    def finish(self, action_id, kind, result, reason=None, written=None):
        receipt = self.receipt(action_id, kind, result, reason, written)
        if len(self.order) == RECENT_IDS:
            del self.recent[self.order.pop(0)]
        self.order.append(action_id)
        self.recent[action_id] = self.last_action = receipt
        name = ACTUATORS.get(kind)
        if name is not None:
            self.last[name] = receipt
        return receipt

    def validate_start(self, action_id, kind, expires_ms, received, *, allow_busy=False):
        previous = self.lookup(action_id)
        if previous is not None:
            return previous
        if type(expires_ms) is not int:
            return self.finish(action_id, kind, "error", "invalid_expires_ms")
        if expires_ms <= time.ticks_diff(time.ticks_ms(), received):
            return self.finish(action_id, kind, "expired", "expired")
        if self.active is not None and not allow_busy:
            return self.finish(action_id, kind, "busy", "busy")
        return None

    def submit(self, action_id, kind, params, expires_ms, received):
        is_perception = kind == "display" and isinstance(params, dict) and params.get("source") == "perception"
        listening = (
            kind == "display" and isinstance(params, dict) and params.get("expression") == "listening"
            and "lines" not in params and params.get("hold_s") in (None, 0)
        )
        preempt_perception = kind == "display" and not is_perception and self.display_source == "perception"
        previous = self.validate_start(
            action_id, kind, expires_ms, received,
            allow_busy=listening or is_perception or preempt_perception,
        )
        if previous is not None:
            return previous
        try:
            params = validate_params(kind, params)
        except ValueError as error:
            return self.finish(action_id, kind, "error", str(error))
        name = ACTUATORS[kind]
        if not self.ready[name]:
            return self.finish(action_id, kind, "error", self.init_errors[name])
        # A reminder may interrupt an AI animation, never an active motor/audio
        # operation. AI updates renew their lease while a higher owner is busy.
        if preempt_perception and not listening and self.active is not None and self.active["kind"] != "display":
            return self.finish(action_id, kind, "busy", "busy")
        now = time.ticks_ms()
        try:
            if kind == "display":
                expression = params.get("expression")
                if is_perception:
                    self.refresh_perception_display(expression)
                    if self.listening or (
                        self.display_until is not None and self.display_source != "perception"
                    ):
                        return self.finish(action_id, kind, "busy", "display_priority")
                    if self.active is not None:
                        if self.active["kind"] != "display" or self.display_source != "perception":
                            return self.finish(action_id, kind, "busy", "display_priority")
                        self.interrupt_perception_display()
                elif preempt_perception:
                    self.interrupt_perception_display()
                if listening:
                    self.listening = params.get("hold_s") != 0
                    self.update_listening()
                    return self.finish(action_id, kind, "done")
                self.listening_shown = False
                if expression in ANIMATED_EXPRESSIONS and "lines" not in params:
                    if self.eyes is None:
                        try:
                            from oled_eyes import Eyes
                            self.eyes = Eyes(self.oled)
                        except ImportError:
                            if is_perception:
                                self.clear_perception_display()
                            return self.finish(action_id, kind, "error", "expression_unavailable")
                        except (AttributeError, ValueError):
                            if is_perception:
                                self.clear_perception_display()
                            return self.finish(action_id, kind, "error", "oled_write_failed")
                    self.eyes.start(expression, now)
                    self.display_until = time.ticks_add(now, int(params["hold_s"] * 1000))
                    self.active = {"id": action_id, "kind": kind, "phase": "expression"}
                    self.display_source = "perception" if is_perception else "action"
                    if is_perception:
                        self.perception_shown_expression = expression
                    return self.receipt(action_id, kind, "accepted")
                self.draw_display(expression, params.get("lines", ()))
                self.display_until = time.ticks_add(now, int(params["hold_s"] * 1000))
                self.display_source = "perception" if is_perception else "action"
                if is_perception:
                    self.perception_shown_expression = expression
                return self.finish(action_id, kind, "done")
            if self.before_motion is not None:
                self.before_motion()
            if kind == "gesture":
                self.servo = self.open_servo()
                self.set_servo(REST_NS)
                self.active = {
                    "id": action_id, "kind": kind, "phase": "raise", "hold_ms": int(params["hold_s"] * 1000),
                    "due": time.ticks_add(now, SERVO_START_MS),
                }
            else:
                self.audio = self.open_audio()
                self.active = self.audio_action(action_id, kind, volume=params["volume"])
        except DISPLAY_ERRORS:
            if is_perception:
                self.clear_perception_display()
                self.display_until = None
            if kind != "display":
                self.close_drivers()
            return self.finish(action_id, kind, "error", name + "_write_failed")
        return self.receipt(action_id, kind, "accepted")

    def audio_action(self, action_id, kind, volume=0):
        return {
            "id": action_id, "kind": kind, "phase": "play", "written": 0, "amplitude": int(32767 * volume),
            "buffer": bytearray(CHUNK_BYTES), "tail": I2S_TAIL_BYTES,
        }

    def tap_suppressed(self):
        if self.servo is not None or self.audio is not None:
            return True
        if self.servo_tap_guard_until is not None:
            if time.ticks_diff(time.ticks_ms(), self.servo_tap_guard_until) < 0:
                return True
            self.servo_tap_guard_until = None
        return False

    def draw_display(self, expression, lines):
        self.oled.fill(0)
        top = 0
        if expression is not None:
            from oled_eyes import draw_icon

            draw_icon(self.oled, expression, 2 if lines else 10)
            top = 16
        for row, line in enumerate(lines):
            self.oled.text(line, 0, top + row * 8)
        self.oled.show()

    def update_listening(self):
        if self.display_until is None and self.listening and not self.listening_shown:
            self.draw_display("listening", ())
            self.listening_shown = True
            self.display_source = "listening"
        elif not self.listening:
            self.listening_shown = False
            if self.display_source == "listening":
                self.display_source = None

    def start_audio(self, action_id, length, expires_ms, received):
        previous = self.validate_start(action_id, "audio", expires_ms, received)
        if previous is not None:
            return previous
        if type(length) is not int or length <= 0 or length > PCM_LIMIT or length % 4:
            return self.finish(action_id, "audio", "error", "invalid_audio_length")
        if not self.ready["speaker"]:
            return self.finish(action_id, "audio", "error", self.init_errors["speaker"])
        try:
            if self.before_motion is not None:
                self.before_motion()
            self.audio = self.open_audio()
            self.active = self.audio_action(action_id, "audio")
        except DRIVER_ERRORS:
            self.close_drivers()
            return self.finish(action_id, "audio", "error", "speaker_init_failed")
        return self.receipt(action_id, "audio", "accepted")

    def set_servo(self, pulse_ns):
        self.servo.duty_u16(round(pulse_ns * 65535 / SERVO_PERIOD_NS))

    def close_drivers(self):
        # Always clear references even if an unplugged or failed driver rejects deinit.
        ok = True
        for driver in (self.servo, self.audio):
            if driver is not None:
                try:
                    driver.deinit()
                except DRIVER_ERRORS:
                    ok = False
        if self.servo is not None:
            self.servo_tap_guard_until = time.ticks_add(time.ticks_ms(), SERVO_TAP_GUARD_MS)
        self.servo = self.audio = None
        return ok

    def complete(self, reason=None):
        action = self.active
        self.active = None
        if not self.close_drivers() and reason is None:
            reason = "driver_deinit_failed"
        return self.finish(
            action["id"], action["kind"], "error" if reason else "done", reason, action.get("written"),
        )

    def feed_audio(self, data, *, final):
        active = self.active
        try:
            self.write_audio(active, data)
        except DRIVER_ERRORS:
            return self.complete("speaker_write_failed")
        if final:
            active["phase"] = "tail"
        return None

    def write_audio(self, active, data):
        count = self.audio.write(data)
        active["written"] += count
        if count != len(data):
            raise OSError("short I2S write")

    def chime_chunk(self, active):
        data = active["buffer"]
        start = active["written"] // 4
        frames = min(len(data), SOUND_TOTAL - active["written"]) // 4
        offset = 0
        while offset < frames:
            tone, position = divmod(start + offset, TONE_FRAMES)
            count = min(frames - offset, TONE_FRAMES - position)
            write_chime_frames(data, CHIME_WAVE, offset, position, count, CHIME_STEPS[tone], active["amplitude"])
            offset += count
        self.write_audio(active, memoryview(data)[:frames * 4])
        if active["written"] == SOUND_TOTAL:
            active["buffer"] = bytearray(CHUNK_BYTES)
            active["phase"] = "tail"

    def step(self):
        now = time.ticks_ms()
        if self.display_until is not None and time.ticks_diff(now, self.display_until) >= 0:
            self.display_until = None
            if self.display_source == "action":
                self.display_source = None
        try:
            self.update_listening()
            self.update_perception_display()
        except DISPLAY_ERRORS:
            self.listening = self.listening_shown = False
            self.clear_perception_display()
            self.display_source = None
            self.device.last_error = "oled_write_failed"
        active = self.active
        if active is None:
            return
        phase = active["phase"]
        kind = active["kind"]
        try:
            if kind == "display":
                if self.display_until is None:
                    self.complete()
                else:
                    try:
                        self.eyes.step(now)
                    except (AttributeError, ValueError):
                        self.display_until = None
                        if self.display_source == "perception":
                            self.clear_perception_display()
                        self.complete("oled_write_failed")
            elif kind == "gesture":
                if time.ticks_diff(now, active["due"]) < 0:
                    return
                if phase == "raise":
                    self.set_servo(RAISED_NS)
                    active["phase"] = "hold"
                    active["due"] = time.ticks_add(now, active["hold_ms"])
                elif phase == "hold":
                    self.set_servo(REST_NS)
                    active["phase"] = "return"
                    active["due"] = time.ticks_add(now, SERVO_SETTLE_MS)
                else:
                    self.complete()
            elif kind == "sound" and phase == "play":
                self.chime_chunk(active)
            elif phase == "tail":
                chunk = min(active["tail"], CHUNK_BYTES)
                if self.audio.write(memoryview(active["buffer"])[:chunk]) != chunk:
                    raise OSError("short I2S write")
                active["tail"] -= chunk
                if active["tail"] == 0:
                    active["phase"] = "drain"
                    active["due"] = time.ticks_add(time.ticks_ms(), I2S_TAIL_MS)
            elif phase == "drain" and time.ticks_diff(now, active["due"]) >= 0:
                self.complete()
        except DRIVER_ERRORS:
            if kind == "display":
                self.display_until = None
                if self.display_source == "perception":
                    self.clear_perception_display()
            self.complete(ACTUATORS[kind] + "_write_failed")
