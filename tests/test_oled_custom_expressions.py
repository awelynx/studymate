from types import SimpleNamespace

import pytest

from firmware.main import actuators, oled_eyes


class Frame:
    def __init__(self):
        self.pixels, self.texts, self.shows = set(), [], 0

    def fill(self, value):
        assert value == 0
        self.pixels.clear()
        self.texts.clear()

    def fill_rect(self, x, y, width, height, value):
        for px in range(x, x + width):
            for py in range(y, y + height):
                assert 0 <= px < 128 and 0 <= py < 32
                if value:
                    self.pixels.add((px, py))
                else:
                    self.pixels.discard((px, py))

    def hline(self, x, y, width, value):
        self.fill_rect(x, y, width, 1, value)

    def vline(self, x, y, height, value):
        self.fill_rect(x, y, 1, height, value)

    def text(self, text, x, y, value=1):
        assert 0 <= x <= 120 and 0 <= y <= 24
        self.texts.append((text, x, y, value))

    def show(self):
        self.shows += 1

    def signature(self):
        return frozenset(self.pixels), tuple(self.texts)


def test_six_expressions_are_distinct_and_fit_both_display_layouts():
    assert actuators.CUSTOM_EXPRESSIONS == oled_eyes.CUSTOM_EXPRESSIONS
    for compact, y in [(False, 4), (True, 2)]:
        signatures = []
        for expression in oled_eyes.CUSTOM_EXPRESSIONS:
            frame = Frame()
            oled_eyes.draw_custom(frame, expression, y, compact=compact, elapsed=0)
            signatures.append(frame.signature())
        assert len(set(signatures)) == 6


@pytest.mark.parametrize("expression", ["thinking", "relaxed", "reminder", "standby"])
def test_time_dependent_custom_expression_changes_frames(expression):
    signatures = []
    for elapsed in [0, 500, 900]:
        frame = Frame()
        oled_eyes.draw_custom(frame, expression, 4, elapsed=elapsed)
        signatures.append(frame.signature())
    assert len(set(signatures)) >= 2


def test_custom_animation_obeys_frame_rate_limit(monkeypatch):
    monkeypatch.setattr(oled_eyes, "time", SimpleNamespace(ticks_diff=lambda a, b: a - b))
    eyes = oled_eyes.Eyes.__new__(oled_eyes.Eyes)
    eyes.oled = Frame()
    eyes.last_draw = None
    eyes.start("thinking", 0)
    eyes.step(0)
    eyes.step(50)
    assert eyes.oled.shows == 1
    eyes.step(100)
    assert eyes.oled.shows == 2
