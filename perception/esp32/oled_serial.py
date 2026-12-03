
import sys
import select
import time

from machine import Pin, SoftI2C
import ssd1306

from oled_face import OLEDFace


def run():

    i2c = SoftI2C(
        sda=Pin(5),
        scl=Pin(6),
        freq=100000
    )

    oled = ssd1306.SSD1306_I2C(
        128, 32, i2c, addr=0x3C
    )

    face = OLEDFace(oled)
    face.set_expression("standby")

    poller = select.poll()
    poller.register(sys.stdin, select.POLLIN)

    buffer = ""
    discard = False

    last_received = time.ticks_ms()

    print("OLED_READY")

    try:

        while True:

            # Read serial input without blocking
            # the OLED animation loop.
            for _ in range(64):

                events = poller.poll(0)

                if not events:
                    break

                if not events[0][1] & select.POLLIN:
                    break

                char = sys.stdin.read(1)

                if not char:
                    break

                if char in ("\n", "\r"):

                    command = buffer.strip()
                    buffer = ""

                    if discard:
                        discard = False
                        continue

                    if command.startswith("FACE "):

                        expression = command[5:].strip()

                        if expression in face.EXPRESSIONS:

                            face.set_expression(expression)

                            last_received = time.ticks_ms()

                            print("OK", expression)

                elif not discard:

                    if len(buffer) < 64:
                        buffer += char
                    else:
                        buffer = ""
                        discard = True

            # Communication timeout protection.
            if time.ticks_diff(
                time.ticks_ms(), last_received
            ) > 3000:

                face.set_expression("standby")

            face.update()

            time.sleep_ms(20)

    finally:

        face.set_expression("standby")
        face.update()


if __name__ == "__main__":
    run()
