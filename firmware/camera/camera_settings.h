#pragma once

#include <esp_camera.h>

constexpr framesize_t cameraFrameSize = FRAMESIZE_QVGA;
constexpr unsigned videoMaxFps = 10;
constexpr unsigned videoMaxSeconds = 300;
constexpr unsigned videoCooldownSeconds = 30;
constexpr float videoStopTempC = 75.0f;
constexpr float videoResumeTempC = 65.0f;
constexpr float microphoneGain = 1.0f;
