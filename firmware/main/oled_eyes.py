"""Play short RoboEyes expressions on the shared 128×32 display."""

import time

CUSTOM_EXPRESSIONS = ("supportive", "surprised", "thinking", "relaxed", "reminder", "standby")


def draw_custom(oled, expression, y, compact=False, elapsed=None):
    spread, width, height = (10, 12, 10) if compact else (26, 24, 22)
    offset = 0
    if expression == "thinking":
        offset = 0 if elapsed is None else (-5 if elapsed // 800 % 2 == 0 else 5)
        height -= 2 if compact else 6

    for side in (-1, 1):
        cx = 64 + side * spread + offset
        left = cx - width // 2
        if expression == "surprised":
            for row in range(height):
                edge = min(row, height - 1 - row)
                half = min(width // 2 - 1, 1 + edge * 2)
                oled.hline(cx - half, y + row, 2 * half + 1, 1)
                if edge >= 2 and half >= 3:
                    oled.hline(cx - half + 2, y + row, 2 * half - 3, 0)
        elif expression == "standby":
            oled.fill_rect(left, y + height // 2, width, 2, 1)
        elif expression == "relaxed":
            lift = 1 if elapsed is not None and elapsed // 700 % 2 else 0
            for dx in range(width):
                curve = abs(dx - width // 2) * 3 // width
                oled.vline(left + dx, y + height // 2 + curve - lift, 3, 1)
        else:
            for row in range(height):
                inset = max(0, 3 - min(row, height - 1 - row))
                oled.hline(left + inset, y + row, width - 2 * inset, 1)
            if expression == "supportive":
                for dx in range(width):
                    slope = (dx if side == -1 else width - 1 - dx) // 3
                    oled.vline(left + dx, y, 1 + slope, 0)

    if expression == "thinking":
        dots = 3 if elapsed is None else elapsed // 300 % 3 + 1
        size = 2 if compact else 3
        for index in range(dots):
            oled.fill_rect(55 + index * 8, y + height + 2, size, size, 1)
    elif expression == "reminder" and (elapsed is None or elapsed // 400 % 2 == 0):
        x = 84 if compact else 113
        oled.vline(x, y + 2, 5, 1)
        oled.vline(x, y + 8, 1, 1)
    elif expression == "standby":
        x = 82 if compact else 110
        rise = 0 if elapsed is None else elapsed // 300 % 5
        oled.text("z", x, y + 4 - rise, 1)


def draw_icon(oled, expression, y):
    oled = getattr(oled, "framebuf", oled)
    if expression in CUSTOM_EXPRESSIONS:
        draw_custom(oled, expression, y, compact=True)
        return
    for x in (48, 68):
        if expression == "tired":
            oled.fill_rect(x, y + 4, 12, 4, 1)
        elif expression in ("buddy", "happy"):
            oled.fill_rect(x + 2, y + 2, 8, 3, 1)
            oled.fill_rect(x, y + 5, 3, 5, 1)
            oled.fill_rect(x + 9, y + 5, 3, 5, 1)
        elif expression == "focus":
            oled.fill_rect(x, y + 3, 12, 7, 1)
        else:
            oled.fill_rect(x + 1, y, 10, 12, 1)
            oled.fill_rect(x, y + 2, 12, 8, 1)
            if expression == "listening":
                oled.fill_rect(x + 5, y + 4, 3, 4, 0)


class Eyes:
    def __init__(self, oled):
        from roboeyes import DEFAULT, HAPPY, TIRED, RoboEyes

        self.oled = oled
        self.moods = {"blink": DEFAULT, "happy": HAPPY, "tired": TIRED}
        framebuffer = getattr(oled, "framebuf", oled)
        self.engine = RoboEyes(framebuffer, 128, 32, frame_rate=10, on_show=self.show)
        self.engine.eyes_width(28, 28)
        self.engine.eyes_height(24, 24)
        self.engine.eyes_radius(6, 6)
        self.engine.eyes_spacing(12)
        self.engine.set_position(DEFAULT)
        self.blink_at = None
        self.expression = None
        self.started_at = None
        self.last_draw = None

    def show(self, _engine):
        self.oled.show()

    def start(self, expression, now):
        self.expression = expression
        self.started_at = now
        if expression in CUSTOM_EXPRESSIONS:
            self.blink_at = None
            return
        self.engine.set_mood(self.moods[expression])
        self.engine.open()
        self.blink_at = time.ticks_add(now, 700) if expression == "blink" else None

    def step(self, now):
        if self.last_draw is not None and time.ticks_diff(now, self.last_draw) < 100:
            return
        self.last_draw = now
        if self.expression in CUSTOM_EXPRESSIONS:
            self.oled.fill(0)
            draw_custom(
                getattr(self.oled, "framebuf", self.oled),
                self.expression,
                4,
                elapsed=time.ticks_diff(now, self.started_at),
            )
            self.oled.show()
            return
        if self.blink_at is not None and time.ticks_diff(now, self.blink_at) >= 0:
            self.engine.blink()
            self.blink_at = None
        self.engine.update()
