"""Find the attached StudyMate boards over USB without scanning the LAN."""

import ipaddress
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import subprocess
import tempfile
import time
import tomllib

LOCAL_DEVICES = Path("data/local/devices.toml")
ARDUINO_CAMERA_USB_ID = "303a:1001"
BOARD_USB_IDS = {"1a86:55d4", "10c4:ea60", "303a:4001", ARDUINO_CAMERA_USB_ID}
USB_QUERY = """
import network
with open("main.py") as application:
    properties = {}
    for line in application:
        if line.startswith(("DEVICE = ", "PORT = ")):
            key, value = line.strip().split(" = ", 1)
            properties[key] = value.strip(chr(34))
if properties.get("DEVICE") in ("main", "camera") and "PORT" in properties:
    wlan = network.WLAN(network.STA_IF)
    address = wlan.ifconfig()[0] if wlan.isconnected() else "-"
    print("STUDYMATE_USB", properties["DEVICE"], properties["PORT"], address)
"""


def local_config(path=LOCAL_DEVICES):
    if not path.exists():
        return {}
    return tomllib.loads(path.read_text(encoding="utf-8"))


def local_urls(path=LOCAL_DEVICES):
    document = local_config(path)
    return {key: document[key] for key in ("main_url", "camera_url") if key in document}


def mpremote(*args):
    program = ("mpremote",) if shutil.which("mpremote") else ("uvx", "mpremote")
    try:
        return subprocess.run([*program, *args], capture_output=True, text=True, timeout=12)
    except (OSError, subprocess.TimeoutExpired):
        return None


def provision_main_token(port, token):
    # Pass the secret in a private file, never in a process argument or CLI output.
    with tempfile.TemporaryDirectory(prefix="studymate-token-") as directory:
        config = Path(directory, "action_config.py")
        with open(config, "x", encoding="utf-8", opener=private_file) as output:
            output.write("TOKEN = " + repr(token) + "\n")
        result = mpremote("connect", port, "resume", "fs", "cp", str(config), ":/action_config.py")
        return result is not None and result.returncode == 0


def private_file(path, flags):
    return os.open(path, flags, 0o600)


def arduino_camera(port, token):
    """Query the ESP32-S3 hardware CDC console without entering its bootloader."""
    try:
        import termios
        import tty
    except ImportError:
        return None

    try:
        fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return None

    def exchange(command, marker):
        termios.tcflush(fd, termios.TCIFLUSH)
        if os.write(fd, command) != len(command):
            return None
        pending = bytearray()
        deadline = time.monotonic() + 1
        while (remaining := deadline - time.monotonic()) > 0:
            if not select.select([fd], [], [], remaining)[0]:
                break
            data = os.read(fd, 512)
            if not data:
                break
            pending.extend(data)
            while b"\n" in pending:
                line, _, pending = pending.partition(b"\n")
                fields = line.split()
                if fields and fields[0] == marker:
                    return fields
            if len(pending) > 512:
                pending.clear()
        return None

    try:
        previous = termios.tcgetattr(fd)
        try:
            tty.setraw(fd, termios.TCSANOW)
            settings = termios.tcgetattr(fd)
            settings[4:6] = [termios.B115200, termios.B115200]
            termios.tcsetattr(fd, termios.TCSANOW, settings)
            fields = exchange(b"\nSTUDYMATE_INFO\n", b"STUDYMATE_USB")
            if fields is None or len(fields) != 5 or fields[1] != b"camera":
                return None
            try:
                http_port = fields[2].decode("ascii")
                address = fields[3].decode("ascii")
                if not 1 <= int(fields[4]) <= 65535:
                    return None
            except ValueError:
                return None
            command = b"STUDYMATE_TOKEN " + token.encode("utf-8").hex().encode("ascii") + b"\n"
            try:
                provisioned = exchange(command, b"STUDYMATE_TOKEN_OK") == [b"STUDYMATE_TOKEN_OK"]
            except (OSError, termios.error):
                provisioned = False
            return http_port, address, provisioned
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, previous)
    except (OSError, termios.error):
        return None
    finally:
        os.close(fd)


def write_local_config(path, settings):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            for key, value in settings.items():
                print(f"{key} = {json.dumps(value)}", file=output)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def find_devices(path=LOCAL_DEVICES):
    listed = mpremote("connect", "list")
    if listed is None or listed.returncode:
        raise ValueError("无法运行 mpremote，请安装 MicroPython 的 mpremote 或 uvx")
    candidates = [
        (fields[0], fields[2].lower()) for line in listed.stdout.splitlines() if len(fields := line.split()) >= 3
        and fields[2].lower() in BOARD_USB_IDS
    ]
    if not candidates:
        raise ValueError("未发现 USB 串口，请插入主板和摄像头板后重试")

    found, unavailable = {}, set()
    settings = local_config(path)
    token = settings.get("main_action_token")
    if not isinstance(token, str) or not token:
        token = secrets.token_urlsafe(32)
    saved_token = False
    for port, usb_id in candidates:
        if usb_id == ARDUINO_CAMERA_USB_ID:
            camera = arduino_camera(port, token)
            if camera is not None:
                http_port, address, provisioned = camera
                saved_token |= provisioned
                if provisioned:
                    save_board_url(found, unavailable, "camera", http_port, address)
                else:
                    unavailable.add("camera")
            continue
        result = mpremote("connect", port, "resume", "exec", USB_QUERY)
        if result is None or result.returncode:
            continue
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) != 4 or fields[0] != "STUDYMATE_USB" or fields[1] not in ("main", "camera"):
                continue
            _, device, http_port, address = fields
            provisioned = device != "main" or provision_main_token(port, token)
            saved_token |= device == "main" and provisioned
            # Access to the raw REPL interrupts main.py. Resume a recognized board by rebooting.
            reset = mpremote("connect", port, "resume", "reset")
            if reset is None or reset.returncode and device != "camera":
                unavailable.add(device)
                break
            if not provisioned:
                unavailable.add(device)
                break
            save_board_url(found, unavailable, device, http_port, address)
            break

    if found or saved_token:
        if saved_token:
            settings["main_action_token"] = token
        write_local_config(path, settings | found)
    return set(found), unavailable


def save_board_url(found, unavailable, device, port, address):
    try:
        port = int(port)
        ipv4 = ipaddress.IPv4Address(address)
        if ipv4.is_unspecified or not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        unavailable.add(device)
    else:
        suffix = "" if port == 80 else f":{port}"
        found[f"{device}_url"] = f"http://{ipv4}{suffix}"
