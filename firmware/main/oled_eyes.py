"""Play short RoboEyes expressions on the shared 128×32 display."""

import time

def draw_icon(oled, expression, y):
    oled = getattr(oled, "framebuf", oled)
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

    def show(self, _engine):
        self.oled.show()

    def start(self, expression, now):
        self.engine.set_mood(self.moods[expression])
        self.engine.open()
        self.blink_at = time.ticks_add(now, 700) if expression == "blink" else None

    def step(self, now):
        if self.blink_at is not None and time.ticks_diff(now, self.blink_at) >= 0:
            self.engine.blink()
            self.blink_at = None
        self.engine.update()
