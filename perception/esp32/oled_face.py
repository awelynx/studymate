
import time
import math


class OLEDFace:

    EXPRESSIONS = (
        "neutral",
        "happy",
        "supportive",
        "surprised",
        "listening",
        "thinking",
        "speaking",
        "reminder",
        "standby",
    )

    def __init__(self, oled):

        self.oled = oled
        self.expression = "neutral"
        self.started_at = time.ticks_ms()
        self.last_draw = None

    def set_expression(self, expression):

        if expression not in self.EXPRESSIONS:
            expression = "neutral"

        if expression != self.expression:

            self.expression = expression
            self.started_at = time.ticks_ms()
            self.last_draw = None

    def rounded_eye(self, cx, cy, w=24, h=22):

        x = cx - w // 2
        y = cy - h // 2

        # Rounded rectangle using pixel rows.
        for row in range(h):

            edge = min(row, h - 1 - row)

            if edge == 0:
                inset = 4
            elif edge == 1:
                inset = 2
            elif edge == 2:
                inset = 1
            else:
                inset = 0

            self.oled.hline(
                x + inset,
                y + row,
                w - 2 * inset,
                1
            )

    def closed_eye(self, cx, cy):

        self.oled.fill_rect(
            cx - 12, cy, 24, 3, 1
        )

    def happy_eye(self, cx, cy):

        for dx in range(-12, 13):

            y = int(
                cy - 10 + dx * dx / 12
            )

            self.oled.vline(
                cx + dx, y, 4, 1
            )

    def supportive_eye(self, cx, side):

        self.rounded_eye(cx, 17, 24, 22)

        # Shape the upper edge.
        for dx in range(-12, 12):

            height = int(
                5 - side * dx / 3
            )

            self.oled.vline(
                cx + dx, 6, height, 0
            )

    def surprised_eye(self, cx):

        # Outer oval.
        for y in range(-13, 14):

            width = int(
                11 * math.sqrt(
                    max(0, 1 - (y / 13) ** 2)
                )
            )

            self.oled.hline(
                cx - width,
                16 + y,
                2 * width + 1,
                1
            )

        # Inner black oval.
        for y in range(-8, 9):

            width = int(
                6 * math.sqrt(
                    max(0, 1 - (y / 8) ** 2)
                )
            )

            self.oled.hline(
                cx - width,
                16 + y,
                2 * width + 1,
                0
            )

    def draw_neutral(self, elapsed):

        # Natural blink every four seconds.
        blink = elapsed % 4000 < 150

        for cx in (38, 90):

            if blink:
                self.closed_eye(cx, 15)
            else:
                self.rounded_eye(cx, 16)

    def draw_happy(self):

        for cx in (38, 90):
            self.happy_eye(cx, 17)

    def draw_supportive(self):

        self.supportive_eye(38, 1)
        self.supportive_eye(90, -1)

    def draw_surprised(self):

        for cx in (38, 90):
            self.surprised_eye(cx)

    def draw_listening(self, elapsed):

        for cx in (38, 90):
            self.rounded_eye(cx, 16, 23, 26)

        # Animated listening indicator.
        bars = (elapsed // 150) % 3 + 1

        for i in range(bars):

            h = 6 + i * 5

            self.oled.vline(
                111 + i * 4,
                16 - h // 2,
                h,
                1
            )

    def draw_thinking(self, elapsed):

        offset = 5 if (elapsed // 800) % 2 else -5

        for cx in (38, 90):

            self.rounded_eye(
                cx + offset, 12, 20, 18
            )

        dots = (elapsed // 300) % 3 + 1

        for i in range(dots):

            self.oled.fill_rect(
                54 + i * 9, 27, 3, 3, 1
            )

    def draw_speaking(self, elapsed):

        for cx in (38, 90):
            self.rounded_eye(cx, 11, 22, 18)

        # Animated speech waveform.
        for i in range(5):

            phase = elapsed / 100 + i

            h = 2 + int(
                abs(math.sin(phase)) * 8
            )

            self.oled.fill_rect(
                49 + i * 7,
                26 - h // 2,
                3,
                h,
                1
            )

    def draw_reminder(self, elapsed):

        for cx in (38, 90):
            self.rounded_eye(cx, 16)

        if (elapsed // 400) % 2 == 0:
            self.oled.text("!", 116, 12, 1)

    def draw_standby(self, elapsed):

        for cx in (38, 90):
            self.closed_eye(cx, 17)

        offset = (elapsed // 300) % 5

        self.oled.text(
            "z", 111, 5 - offset, 1
        )

    def update(self):

        now = time.ticks_ms()

        # Limit display refresh to 10 FPS.
        if self.last_draw is not None:

            if time.ticks_diff(
                now, self.last_draw
            ) < 100:
                return

        self.last_draw = now

        elapsed = time.ticks_diff(
            now, self.started_at
        )

        self.oled.fill(0)

        if self.expression == "happy":
            self.draw_happy()

        elif self.expression == "supportive":
            self.draw_supportive()

        elif self.expression == "surprised":
            self.draw_surprised()

        elif self.expression == "listening":
            self.draw_listening(elapsed)

        elif self.expression == "thinking":
            self.draw_thinking(elapsed)

        elif self.expression == "speaking":
            self.draw_speaking(elapsed)

        elif self.expression == "reminder":
            self.draw_reminder(elapsed)

        elif self.expression == "standby":
            self.draw_standby(elapsed)

        else:
            self.draw_neutral(elapsed)

        self.oled.show()


def demo():

    from machine import Pin, SoftI2C
    import ssd1306

    i2c = SoftI2C(
        sda=Pin(5),
        scl=Pin(6),
        freq=100000
    )

    oled = ssd1306.SSD1306_I2C(
        128, 32, i2c, addr=0x3C
    )

    face = OLEDFace(oled)

    while True:

        for expression in face.EXPRESSIONS:

            print("Expression:", expression)

            face.set_expression(expression)

            start = time.ticks_ms()

            while time.ticks_diff(
                time.ticks_ms(), start
            ) < 5000:

                face.update()
                time.sleep_ms(20)


if __name__ == "__main__":
    demo()
