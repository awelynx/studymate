"""Fetch the exact model assets used by the perception modules."""

import hashlib
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import HTTPRedirectHandler, build_opener


MODEL_DIR = Path(__file__).resolve().parent / "models"
MEDIAPIPE = "https://storage.googleapis.com/mediapipe-models"
OPENCV_ZOO = (
    "https://media.githubusercontent.com/media/opencv/opencv_zoo/"
    "48b10fa505aeb51fbd127fc60a5c660040e823b7/models"
)


@dataclass(frozen=True)
class Model:
    name: str
    url: str
    size: int
    sha256: str


MODELS = (
    Model(
        "pose_landmarker_lite.task",
        f"{MEDIAPIPE}/pose_landmarker/pose_landmarker_lite/float16/1/pose_landmarker_lite.task",
        5_777_746,
        "59929e1d1ee95287735ddd833b19cf4ac46d29bc7afddbbf6753c459690d574a",
    ),
    Model(
        "face_landmarker.task",
        f"{MEDIAPIPE}/face_landmarker/face_landmarker/float16/1/face_landmarker.task",
        3_758_596,
        "64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff",
    ),
    Model(
        "face_detection_yunet_2023mar.onnx",
        f"{OPENCV_ZOO}/face_detection_yunet/face_detection_yunet_2023mar.onnx",
        232_589,
        "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    ),
    Model(
        "face_recognition_sface_2021dec.onnx",
        f"{OPENCV_ZOO}/face_recognition_sface/face_recognition_sface_2021dec.onnx",
        38_696_353,
        "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
    ),
)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(NoRedirects())


def download_model(directory, model):
    destination = directory / model.name
    if destination.is_file() and destination.stat().st_size == model.size:
        with destination.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() == model.sha256:
                return

    temporary = None
    try:
        digest = hashlib.sha256()
        size = 0
        with OPENER.open(model.url, timeout=30) as response, NamedTemporaryFile(
            dir=directory, prefix=f".{model.name}.", suffix=".part", delete=False,
        ) as file:
            temporary = Path(file.name)
            while chunk := response.read(64 * 1024):
                size += len(chunk)
                if size > model.size:
                    raise ValueError(f"download exceeds the expected {model.size} bytes")
                digest.update(chunk)
                file.write(chunk)
        if size != model.size:
            raise ValueError(f"expected {model.size} bytes, received {size}")
        if digest.hexdigest() != model.sha256:
            raise ValueError("SHA-256 mismatch")
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    for model in MODELS:
        try:
            download_model(MODEL_DIR, model)
        except (OSError, ValueError) as error:
            sys.exit(f"{model.name}: {error}")
        print(f"{model.name}: verified ({model.size:,} bytes)")


if __name__ == "__main__":
    main()
