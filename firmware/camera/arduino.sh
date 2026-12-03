#!/usr/bin/env bash
set -euo pipefail

sketch="$(cd "$(dirname "$0")" && pwd)"
state="$(cd "$sketch/../.." && pwd)/data/local/camera-arduino"
build="$state/build"
core=esp32:esp32@3.3.13
board=esp32:esp32:XIAO_ESP32S3:PSRAM=opi,USBMode=hwcdc,CDCOnBoot=default,UploadSpeed=460800

umask 077
mkdir -p "$state"
export ARDUINO_DIRECTORIES_DATA="$state/toolchain"
export ARDUINO_DIRECTORIES_DOWNLOADS="$state/downloads"
export ARDUINO_DIRECTORIES_USER="$state/user"
cli=(arduino-cli --config-file "$sketch/arduino-cli.yaml")

compile() {
    if [[ ! -d "$ARDUINO_DIRECTORIES_DATA/packages/esp32/hardware/esp32/${core##*@}" ]]; then
        "${cli[@]}" core update-index
        "${cli[@]}" core install "$core"
    fi
    "${cli[@]}" compile --fqbn "$board" --build-path "$build" "$sketch"
}

case "${1:-}" in
    build)
        compile
        ;;
    upload)
        if [[ $# != 2 || ! -f "$sketch/camera_secrets.h" ]]; then
            printf '%s\n' 'Upload requires a USB port and a populated camera_secrets.h.' >&2
            exit 2
        fi
        compile
        "${cli[@]}" upload --fqbn "$board" --port "$2" --input-dir "$build" "$sketch"
        ;;
    *)
        printf '%s\n' 'Usage: firmware/camera/arduino.sh build | upload USB_PORT' >&2
        exit 2
        ;;
esac
