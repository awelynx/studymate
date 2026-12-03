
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



def open_listener(wlan):
    server = socket.socket()
    try:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((wlan.ifconfig()[0], PORT))
        server.listen(1)
        server.settimeout(2)
    except OSError:
        server.close()
        raise
    return server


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

    server = open_listener(wlan)

    print("MJPEG server ready")
    print("URL: http://%s:%d/stream" %
          (wlan.ifconfig()[0], PORT))

    started = time.ticks_ms()

    try:
        while time.ticks_diff(
            time.ticks_ms(), started
        ) < 1800000:

            if server is None:
                try:
                    wlan = connect_wifi()
                    server = open_listener(wlan)
                    print("MJPEG listener recovered:", wlan.ifconfig()[0])
                except (OSError, RuntimeError) as e:
                    print("MJPEG listener recovery failed:", e)
                    time.sleep_ms(1000)
                    continue

            try:
                client, addr = server.accept()

            except OSError as e:
                if e.args[0] in (11, 110, 116):
                    continue
                if e.args[0] == 128:
                    print("MJPEG listener disconnected; reopening")
                    server.close()
                    server = None
                    continue
                raise

            try:
                client.settimeout(5)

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

                if not request.startswith(
                    b"GET /stream "
                ):
                    continue

                print("Stream connected:", addr)

                client.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: multipart/x-mixed-replace; boundary=frame\r\n"
                    b"Cache-Control: no-store\r\n"
                    b"Connection: close\r\n\r\n"
                )

                count = 0
                start = time.ticks_ms()

                while wlan.isconnected() and time.ticks_diff(
                    time.ticks_ms(), started
                ) < 1800000:

                    img = cam.capture()

                    if img is None:
                        time.sleep_ms(50)
                        continue

                    try:
                        jpg = enc.encode(img)
                    finally:
                        cam.free_buffer()

                    header = (
                        "--frame\r\n"
                        "Content-Type: image/jpeg\r\n"
                        "Content-Length: %d\r\n\r\n"
                    ) % len(jpg)

                    client.write(header.encode())
                    client.write(jpg)
                    client.write(b"\r\n")

                    count += 1

                    if count % 20 == 0:
                        elapsed = time.ticks_diff(
                            time.ticks_ms(), start
                        )

                        if elapsed > 0:
                            print(
                                "Server FPS:",
                                20000 / elapsed
                            )

                        start = time.ticks_ms()

            except OSError as e:
                print("Stream disconnected:", e)

            finally:
                client.close()

    finally:
        if server is not None:
            server.close()
        wlan.disconnect()
        wlan.active(False)
        print("MJPEG server stopped")


if __name__ == "__main__":
    main()
