
import time
import cv2
import numpy as np
import requests

URL = "http://10.206.202.243:8080/frame"


def main():
    session = requests.Session()
    session.trust_env = False

    count = 0
    fps = 0.0
    start = time.monotonic()

    try:
        while True:

            response = session.get(URL, timeout=5)
            response.raise_for_status()

            data = np.frombuffer(
                response.content,
                dtype=np.uint8
            )

            frame = cv2.imdecode(
                data,
                cv2.IMREAD_COLOR
            )

            if frame is None:
                print("Invalid JPEG")
                continue

            count += 1

            elapsed = time.monotonic() - start

            if elapsed >= 1:
                fps = count / elapsed
                count = 0
                start = time.monotonic()

            # Enlarge the preview window only.
            preview = cv2.resize(frame, (640, 480))

            cv2.putText(
                preview,
                f"WiFi FPS: {fps:.2f}",
                (15, 30),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.8,
                (0, 255, 0),
                2
            )

            cv2.imshow(
                "StudyMate XIAO Camera",
                preview
            )

            if cv2.waitKey(1) & 0xFF == ord("q"):
                break

    except requests.RequestException as e:
        print("Network error:", e)

    finally:
        session.close()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
