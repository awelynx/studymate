"""Shared MicroPython Wi-Fi, uptime and HTTP helpers."""

import binascii
import gc
import json
import network
import os
import socket
import time

FW_VERSION = "1.0.0"
BOOT_ID = binascii.hexlify(os.urandom(8)).decode()
HTTP_TIMEOUT_S = 2
WIFI_RETRY_MS = 5000
LOOP_MS = 200


class Device:
    def __init__(self, device, hostname, port):
        self.device = device
        self.hostname = hostname
        self.port = port
        self.wlan = None
        self.server = None
        self.last_tick = time.ticks_ms()
        self.uptime_ms = 0
        self.next_attempt = self.last_tick
        self.online_once = False
        self.connected = False
        self.wifi_reconnects = 0
        self.last_error = None

    def clock_ms(self):
        return self.uptime_ms + time.ticks_diff(time.ticks_ms(), self.last_tick)

    def wifi(self):
        now = time.ticks_ms()
        self.uptime_ms += time.ticks_diff(now, self.last_tick)
        self.last_tick = now
        if self.wlan is not None and self.wlan.isconnected():
            if not self.connected:
                self.wifi_reconnects += int(self.online_once)
                self.online_once = True
                self.connected = True
            return True
        self.connected = False
        if self.server is not None:
            self.server.close()
            self.server = None
        if time.ticks_diff(now, self.next_attempt) < 0:
            return False
        self.next_attempt = time.ticks_add(now, WIFI_RETRY_MS)
        gc.collect()
        try:
            from wifi_config import PASSWORD, SSID

            if self.wlan is None:
                network.hostname(self.hostname)
                self.wlan = network.WLAN(network.STA_IF)
            if self.wlan.active():
                if self.wlan.status() == network.STAT_CONNECTING:
                    return False
                self.wlan.active(False)
            network.hostname(self.hostname)
            self.wlan.active(True)
            self.wlan.connect(SSID, PASSWORD)
        except ImportError:
            self.last_error = "wifi_config_missing"
        except (OSError, MemoryError):
            self.last_error = "wifi_start_failed"
            if self.wlan is not None:
                try:
                    self.wlan.active(False)
                except (OSError, MemoryError):
                    pass
            gc.collect()
        return False

    def status(self):
        rssi = None
        if self.connected:
            try:
                rssi = self.wlan.status("rssi")
            except OSError:
                pass
        return {
            "device": self.device, "fw_version": FW_VERSION, "boot_id": BOOT_ID,
            "uptime_s": self.uptime_ms // 1000, "rssi_dbm": rssi,
            "free_mem": gc.mem_free(), "wifi_reconnects": self.wifi_reconnects,
            "last_error": self.last_error,
        }

    def accept(self):
        if self.server is None:
            server = None
            try:
                server = socket.socket()
                server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                server.bind(("", self.port))
                server.listen(1)
                server.setblocking(False)
                self.server = server
            except (OSError, MemoryError):
                if server is not None:
                    server.close()
                self.last_error = "http_listen_failed"
                return None
        try:
            client, _ = self.server.accept()
        except OSError:
            return None
        client.settimeout(HTTP_TIMEOUT_S)
        return client


def request_path(client):
    line = client.readline(512)
    fields = line.split()
    if len(fields) != 3 or fields[0] != b"GET":
        return None
    for _ in range(16):
        header = client.readline(512)
        if header in (b"\r\n", b"\n", b""):
            break
    return fields[1].split(b"?", 1)[0]


def reply(client, value, status="200 OK"):
    body = json.dumps(value).encode()
    client.write(("HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                  "Cache-Control: no-store\r\nConnection: close\r\n\r\n" % (status, len(body))).encode())
    client.write(body)
