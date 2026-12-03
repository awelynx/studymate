"""Camera board boot entry point: read-only status and on-demand MJPEG."""

import gc
import time

from device_http import Device, LOOP_MS, reply, request_path

DEVICE = "camera"
PORT = 8080
HOSTNAME = "studymate-xiao"
WIDTH, HEIGHT = 160, 120
MJPEG = (b"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\n"
         b"Cache-Control: no-store\r\nConnection: close\r\n\r\n")


class Stream:
    def __init__(self, device):
        self.device = device
        self.socket = self.camera = self.encoder = None
        self.camera_ok = None
        self.frames_sent = 0
        self.frame_at = None
        self.frame_interval = None

    def open(self, client):
        from camera import Camera, FrameSize, GrabMode, PixelFormat
        from jpeg import Encoder

        try:
            self.camera = Camera(
                data_pins=[15, 17, 18, 16, 14, 12, 11, 48], xclk_pin=10, pclk_pin=13,
                vsync_pin=38, href_pin=47, sda_pin=40, scl_pin=39, xclk_freq=20000000,
                pixel_format=PixelFormat.RGB565, frame_size=FrameSize.QQVGA,
                fb_count=1, grab_mode=GrabMode.WHEN_EMPTY,
            )
            self.encoder = Encoder(width=WIDTH, height=HEIGHT, pixel_format="RGB565_BE", quality=70, rotation=0)
        except (OSError, RuntimeError, MemoryError):
            self.camera_ok = False
            self.device.last_error = "camera_start_failed"
            self.close()
            reply(client, {"error": "camera_start_failed"}, "503 Service Unavailable")
            return
        self.socket = client
        self.frame_interval = None
        self.socket.write(MJPEG)

    def send_frame(self):
        try:
            frame = self.camera.capture()
            if frame is None or len(frame) != WIDTH * HEIGHT * 2:
                raise ValueError("camera_frame_missing")
            try:
                jpeg = self.encoder.encode(frame)
            finally:
                self.camera.free_buffer()
        except (ValueError, OSError, RuntimeError, MemoryError):
            self.camera_ok = False
            self.device.last_error = "camera_frame_failed"
            self.close()
            return
        try:
            self.socket.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpeg))
            self.socket.write(jpeg)
            self.socket.write(b"\r\n")
        except OSError:
            self.close()
            return
        now = self.device.uptime_ms
        if self.frame_at is not None and self.frames_sent and self.frame_interval is not None:
            self.frame_interval = now - self.frame_at
        else:
            self.frame_interval = 0
        self.frame_at = now
        self.frames_sent += 1
        self.camera_ok = True

    def status(self):
        age = None if self.frame_at is None else self.device.uptime_ms - self.frame_at
        return {
            "camera_ok": self.camera_ok, "has_viewer": self.socket is not None,
            "frames_sent": self.frames_sent, "last_frame_age_ms": age,
            "width": WIDTH, "height": HEIGHT,
            "fps": round(1000 / self.frame_interval, 2) if self.socket is not None and self.frame_interval else None,
        }

    def close(self):
        if self.socket is not None:
            self.socket.close()
        if self.camera is not None:
            self.camera.deinit()
        self.socket = self.camera = self.encoder = None
        gc.collect()


def run():
    device = Device(DEVICE, HOSTNAME, PORT)
    stream = Stream(device)
    while True:
        if not device.wifi():
            if stream.socket is not None:
                stream.close()
            time.sleep_ms(LOOP_MS)
            continue
        client = device.accept()
        if client is not None:
            try:
                path = request_path(client)
                if path == b"/status":
                    reply(client, dict(device.status(), **stream.status()))
                elif path == b"/stream" and stream.socket is None:
                    stream.open(client)
                elif path == b"/stream":
                    reply(client, {"error": "stream_busy"}, "503 Service Unavailable")
                else:
                    reply(client, {"error": "not_found"}, "404 Not Found")
            except (OSError, MemoryError):
                if stream.socket is client:
                    stream.close()
            finally:
                if stream.socket is not client:
                    client.close()
        if stream.socket is not None:
            stream.send_frame()
        time.sleep_ms(LOOP_MS)


if __name__ == "__main__":
    run()
