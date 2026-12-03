
import time
import cv2
import numpy as np
import requests

from urllib3.exceptions import HTTPError


URL = "http://10.206.202.243:8080/stream"


def main():
    session = requests.Session()
    session.trust_env = False

    fps = 0.0

    try:
        while True:
            try:
                print("Connecting to camera...")

                with session.get(
                    URL,
                    stream=True,
                    timeout=(5, 8)
                ) as response:

                    response.raise_for_status()

                    print("Stream connected")

                    raw = response.raw
                    count = 0
                    start = time.monotonic()

                    while True:

                        line = raw.readline(4096)

                        if not line:
                            raise ConnectionError(
                                "Stream closed"
                            )

                        if line.strip() != b"--frame":
                            continue

                        length = None

                        while True:
                            line = raw.readline(4096)

                            if not line:
                                raise ConnectionError(
                                    "Incomplete header"
                                )

                            if line == b"\r\n":
                                break

                            if line.lower().startswith(
                                b"content-length:"
                            ):
                                length = int(
                                    line.split(b":", 1)[1]
                                )

                        if length is None or not (
                            0 < length <= 200000
                        ):
                            raise ValueError(
                                "Invalid frame length"
                            )

                        data = raw.read(length)

                        if len(data) != length:
                            raise ConnectionError(
                                "Incomplete JPEG"
                            )

                        frame = cv2.imdecode(
                            np.frombuffer(
                                data,
                                dtype=np.uint8
                            ),
                            cv2.IMREAD_COLOR
                        )

                        if frame is None:
                            continue

                        count += 1
                        elapsed = (
                            time.monotonic() - start
                        )

                        if elapsed >= 1:
                            fps = count / elapsed
                            count = 0
                            start = time.monotonic()

                        preview = cv2.resize(
                            frame, (640, 480)
                        )

                        cv2.putText(
                            preview,
                            f"MJPEG FPS: {fps:.2f}",
                            (15, 30),
                            cv2.FONT_HERSHEY_SIMPLEX,
                            0.8,
                            (0, 255, 0),
                            2
                        )

                        cv2.imshow(
                            "StudyMate MJPEG Camera",
                            preview
                        )

                        if cv2.waitKey(1) & 0xFF == ord("q"):
                            return

            except (
                requests.RequestException,
                HTTPError,
                OSError,
                ValueError
            ) as e:

                print("Stream error:", e)
                print("Reconnecting in 2 seconds...")

                if cv2.waitKey(1) & 0xFF == ord("q"):
                    return

                time.sleep(2)

    except KeyboardInterrupt:
        print("Preview stopped")

    finally:
        session.close()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
