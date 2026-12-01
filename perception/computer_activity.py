
import ctypes
import time
import json

from ctypes import wintypes


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


class ComputerActivityMonitor:

    def __init__(self, active_threshold=5.0):
        self.active_threshold = active_threshold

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
