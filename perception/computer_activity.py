
import ctypes
import json
import re
import subprocess
import sys
import time

from ctypes import wintypes

ACTIVE_THRESHOLD_SECONDS = 5.0


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


class ComputerActivityMonitor:

    def __init__(self, active_threshold=ACTIVE_THRESHOLD_SECONDS):
        self.active_threshold = active_threshold
        self.platform = sys.platform

        if self.platform == "darwin":
            self.next_idle_read = float("-inf")
            self.cached_idle_seconds = None
        if self.platform != "win32":
            return

        self.user32 = ctypes.windll.user32
        self.kernel32 = ctypes.windll.kernel32

        self.kernel32.GetTickCount.restype = (
            wintypes.DWORD
        )

        self.info = LASTINPUTINFO()
        self.info.cbSize = ctypes.sizeof(
            LASTINPUTINFO
        )

    def get_idle_seconds(self):
        if self.platform == "darwin":
            return self.get_macos_idle_seconds()
        if self.platform != "win32":
            return None

        success = self.user32.GetLastInputInfo(
            ctypes.byref(self.info)
        )

        if not success:
            return None

        current_tick = self.kernel32.GetTickCount()

        elapsed_ms = (
            current_tick - self.info.dwTime
        ) & 0xFFFFFFFF

        return elapsed_ms / 1000.0

    def get_macos_idle_seconds(self):
        now = time.monotonic()
        if now < self.next_idle_read:
            return self.cached_idle_seconds

        self.next_idle_read = now + 1
        self.cached_idle_seconds = None
        try:
            result = subprocess.run(
                ["/usr/sbin/ioreg", "-r", "-c", "IOHIDSystem", "-d", "1"],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                timeout=1,
            )
            match = re.search(
                r'^[ |\t]*"HIDIdleTime"[ \t]*=[ \t]*([0-9]+)[ \t]*$',
                result.stdout,
                re.MULTILINE,
            )
            if match:
                self.cached_idle_seconds = int(match.group(1)) / 1_000_000_000
        except (OSError, subprocess.SubprocessError, ValueError, OverflowError):
            pass
        return self.cached_idle_seconds

    def snapshot(self):
        idle = self.get_idle_seconds()

        return {
            "computer_signal_valid": idle is not None,
            "idle_seconds": (
                round(idle, 3)
                if idle is not None
                else None
            ),
            "recent_input": (
                idle < self.active_threshold
                if idle is not None
                else None
            ),
        }


def main():
    monitor = ComputerActivityMonitor()

    try:
        while True:
            print(json.dumps(monitor.snapshot()))
            time.sleep(1)

    except KeyboardInterrupt:
        print("Monitor stopped.")


if __name__ == "__main__":
    main()
