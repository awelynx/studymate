"""Periodic SCD4x measurement on the shared Feather I²C bus."""

import time

ADDRESS = 0x62
PERIOD_MS = 5000
STOP_SETTLE_MS = 500


def crc(data):
    result = 0xFF
    for value in data:
        result ^= value
        for _ in range(8):
            result = ((result << 1) ^ (0x31 if result & 0x80 else 0)) & 0xFF
    return result


class CRCError(Exception):
    pass


def words(data):
    for offset in range(0, len(data), 3):
        pair = data[offset:offset + 2]
        if crc(pair) != data[offset + 2]:
            raise CRCError
        yield (pair[0] << 8) | pair[1]


def stop(bus):
    # The sensor can still be in periodic mode after a MicroPython reset.
    bus.writeto(ADDRESS, b"\x3f\x86")


def start(bus):
    bus.writeto(ADDRESS, b"\x21\xb1")


def read(bus):
    bus.writeto(ADDRESS, b"\xe4\xb8")
    time.sleep_ms(1)
    ready, = words(bus.readfrom(ADDRESS, 3))
    if ready & 0x07FF == 0:
        return None
    bus.writeto(ADDRESS, b"\xec\x05")
    time.sleep_ms(1)
    co2, temperature, humidity = words(bus.readfrom(ADDRESS, 9))
    return co2, -45 + 175 * temperature / 65535, 100 * humidity / 65535
