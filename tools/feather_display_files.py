"""Back up or update only the two OLED-priority files over MicroPython USB REPL.

Use the serial-tool Python environment (pyserial required). Staged uploads are
compiled and hashed before replacement; previous files also stay on the board.
"""

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time

import serial

TARGETS = ("actuators.py", "main.py")
MONITORED = ("actuators.py", "main.py", "oled_eyes.py", "scd4x.py", "adxl345.py", "device_http.py",
             "action_http.py", "wifi_config.py", "action_config.py")
UNCHANGED = tuple(name for name in MONITORED if name not in TARGETS)


class Board:
    def __init__(self, port):
        self.serial = serial.Serial(port=None, baudrate=115200, timeout=.05, exclusive=True)
        self.serial.dtr = self.serial.rts = False
        self.serial.port = port

    def collect(self, seconds, ending=None):
        end, data = time.monotonic() + seconds, bytearray()
        while time.monotonic() < end:
            data.extend(self.serial.read(max(1, self.serial.in_waiting)))
            if ending and data.endswith(ending):
                break
        return bytes(data)

    def __enter__(self):
        self.serial.open()
        self.connection_log = self.collect(2)
        for _ in range(3):
            self.serial.write(b"\x02\x03\x03")
            self.collect(.3)
            self.serial.write(b"\x01")
            if b"raw REPL" in self.collect(2, b">"):
                self.execute("import gc, ubinascii, os\nimport hashlib\ngc.collect()")
                return self
        self.__exit__(None, None, None)
        raise RuntimeError("Could not enter raw REPL; no files uploaded")

    def __exit__(self, *_):
        if self.serial.is_open:
            self.serial.write(b"\x02")
            self.collect(.2)
            self.serial.write(b"\x04")
            self.restart_log = self.collect(3)
            self.serial.close()

    def execute(self, source, timeout=10):
        self.serial.write(source.encode() + b"\x04")
        output = self.collect(timeout, b"\x04>")
        if not output.startswith(b"OK") or not output.endswith(b"\x04>"):
            raise RuntimeError("Raw REPL framing error")
        result, error, _ = output[2:-1].split(b"\x04", 2)
        if error:
            raise RuntimeError("Board command failed: " + error.decode(errors="replace"))
        return result.decode().strip()

    def hashes(self, names):
        expression = "{n:ubinascii.hexlify(hashlib.sha256(open(n,'rb').read()).digest()).decode() for n in %r}" % (tuple(names),)
        return json.loads(self.execute("import json\ngc.collect()\nprint(json.dumps(" + expression + "))"))

    def read(self, name):
        count = int(self.execute("_f=open(%r,'rb')\nprint(os.stat(%r)[6])" % (name, name)))
        result = bytearray()
        while len(result) < count:
            result.extend(base64.b64decode(self.execute("print(ubinascii.b2a_base64(_f.read(512)).decode())")))
        self.execute("_f.close()\ndel _f\ngc.collect()")
        return bytes(result)

    def write_stage(self, name, data):
        stage = name + ".display-priority-new"
        self.execute("_f=open(%r,'wb')" % stage)
        for offset in range(0, len(data), 384):
            encoded = base64.b64encode(data[offset:offset + 384]).decode()
            self.execute("_f.write(ubinascii.a2b_base64(%r))" % encoded)
        self.execute("_f.close()\ndel _f\ngc.collect()\n_c=compile(open(%r,'rb').read(),%r,'exec')\ndel _c\ngc.collect()" % (stage, name))
        if self.hashes((stage,))[stage] != hashlib.sha256(data).hexdigest():
            raise RuntimeError("Staged file checksum mismatch: " + name)


def backup(board, targets=TARGETS):
    folder = Path("data/local/hardware-backups") / (
        "display-priority-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    )
    folder.mkdir(parents=True, exist_ok=False)
    hashes = board.hashes(MONITORED)
    for name in dict.fromkeys(targets + ("main.py", "scd4x.py")):
        data = board.read(name)
        if hashlib.sha256(data).hexdigest() != hashes[name]:
            raise RuntimeError("Backup checksum mismatch: " + name)
        (folder / name).write_bytes(data)
    (folder / "manifest.json").write_text(json.dumps({"hashes": hashes, "targets": list(targets)}, indent=2) + "\n")
    Path("data/local/display-priority-backup-path.txt").write_text(str(folder) + "\n")
    print("Verified original file backup:", folder)
    return folder


def deploy(board, folder, targets=TARGETS):
    manifest = json.loads((folder / "manifest.json").read_text())
    if list(targets) != manifest.get("targets", list(TARGETS)):
        raise RuntimeError("Requested files do not match the backup target list")
    monitored = tuple(manifest["hashes"])
    unchanged = tuple(name for name in monitored if name not in targets)
    if board.hashes(monitored) != manifest["hashes"]:
        raise RuntimeError("Board files changed since backup; no update performed")
    for name in targets:
        board.write_stage(name, Path("firmware/main", name).read_bytes())
    tag = folder.name.removeprefix("display-priority-")
    old = {name: name + ".before-priority-" + tag for name in targets}
    code = "_old=%r\n_moved=[]\ntry:\n" % old
    code += " for n in _old:\n  os.rename(n,_old[n])\n  _moved.append(n)\n"
    code += " for n in _old:\n  os.rename(n+'.display-priority-new',n)\n"
    code += "except:\n for n in _moved:\n  if n in os.listdir(): os.remove(n)\n  os.rename(_old[n],n)\n raise\n"
    board.execute(code)
    try:
        if board.hashes(unchanged) != {name: manifest["hashes"][name] for name in unchanged}:
            raise RuntimeError("An unrelated file checksum changed")
        expected = {name: hashlib.sha256(Path("firmware/main", name).read_bytes()).hexdigest() for name in targets}
        if board.hashes(targets) != expected:
            raise RuntimeError("Installed file checksum mismatch")
    except Exception:
        board.execute("for n,b in %r.items():\n os.remove(n)\n os.rename(b,n)" % old)
        raise
    (folder / "deployment.json").write_text(json.dumps({"installed": expected, "board_backups": old}, indent=2) + "\n")
    print("Installed and verified:", ", ".join(targets))
    print("All other monitored board files and credentials unchanged.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("backup", "deploy"))
    parser.add_argument("--port", default="/dev/cu.usbserial-5B8E6152521")
    parser.add_argument("--files", nargs="+", choices=("actuators.py", "main.py", "oled_eyes.py"), default=list(TARGETS))
    args = parser.parse_args()
    with Board(args.port) as board:
        if args.command == "backup":
            backup(board, tuple(args.files))
        else:
            deploy(board, Path(Path("data/local/display-priority-backup-path.txt").read_text().strip()), tuple(args.files))


if __name__ == "__main__":
    main()
