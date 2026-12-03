
import network
import socket
import time
import jpeg

from camera import Camera, GrabMode, PixelFormat, FrameSize

SSID = "Columbia University"
LAPTOP_IP = "10.206.222.152"
PORT = 8080


def connect_wifi():
    wlan = network.WLAN(network.WLAN.IF_STA)
    wlan.active(True)

    if not wlan.isconnected():
        wlan.disconnect()
        wlan.config(reconnects=0)

        nets = wlan.scan()
        aps = [n for n in nets if n[0] == SSID.encode()]

        if not aps:
            raise RuntimeError("WiFi not found")

        best_ap = max(aps, key=lambda n: n[3])
        wlan.connect(SSID, bssid=best_ap[1])

        start = time.ticks_ms()

        while not wlan.isconnected():
            if time.ticks_diff(time.ticks_ms(), start) > 20000:
                wlan.disconnect()
                raise RuntimeError("WiFi connection timeout")

            time.sleep_ms(200)

    print("WiFi connected:", wlan.ifconfig())
    return wlan


def main():
    wlan = connect_wifi()

    cam = Camera(
        pixel_format=PixelFormat.RGB565,
        frame_size=FrameSize.QVGA,
        fb_count=1,
        grab_mode=GrabMode.WHEN_EMPTY
    )

    enc = jpeg.Encoder(
        height=240,
        width=320,
        pixel_format="RGB565_BE",
        quality=70
    )

    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((wlan.ifconfig()[0], PORT))
    server.listen(2)
    server.settimeout(2)

    print("Camera server ready")
    print("URL: http://%s:%d/frame" % (wlan.ifconfig()[0], PORT))

    count = 0
    started = time.ticks_ms()

    try:
        # Limit this initial test to five minutes.
        while time.ticks_diff(time.ticks_ms(), started) < 1800000:

            try:
                client, addr = server.accept()
            except OSError as e:
                if e.args[0] in (11, 110, 116):
                    continue
                raise

            try:
                client.settimeout(3)

                if addr[0] != LAPTOP_IP:
                    continue

                request = b""

                while b"\r\n\r\n" not in request:
                    chunk = client.recv(512)

                    if not chunk:
                        break

                    request += chunk

                    if len(request) > 2048:
                        break

                if not request.startswith(b"GET /frame "):
                    continue

                img = cam.capture()

                if img is None:
                    client.write(
                        b"HTTP/1.1 503 Service Unavailable\r\n"
                        b"Content-Length: 0\r\n"
                        b"Connection: close\r\n\r\n"
                    )
                    continue

                try:
                    jpg = enc.encode(img)
                finally:
                    cam.free_buffer()

                header = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: image/jpeg\r\n"
                    "Content-Length: %d\r\n"
                    "Cache-Control: no-store\r\n"
                    "Connection: close\r\n\r\n"
                ) % len(jpg)

                client.write(header.encode())
                client.write(jpg)

                count += 1

                if count % 10 == 0:
                    print("Frames sent:", count)

            except OSError as e:
                print("Client error:", e)

            finally:
                client.close()

    finally:
        server.close()
        wlan.disconnect()
        wlan.active(False)
        print("Camera server stopped")


if __name__ == "__main__":
    main()
