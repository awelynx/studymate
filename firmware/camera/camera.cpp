#include <Arduino.h>
#include <ESP_I2S.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include <WiFi.h>
#include <driver/gpio.h>
#include <driver/temperature_sensor.h>
#include <esp_http_server.h>
#include <esp_random.h>
#include <esp_rom_gpio.h>
#include <esp_system.h>
#include <esp_task_wdt.h>
#include <esp_timer.h>
#include <inttypes.h>
#include <lwip/sockets.h>
#include <mdns.h>
#include <soc/gpio_sig_map.h>

#include <algorithm>
#include <atomic>
#include <cmath>

#include "camera_settings.h"
#if __has_include("camera_secrets.h")
#include "camera_secrets.h"
#else
#include "camera_secrets.example.h"
#endif

// Camera HAL entry points from the esp32-camera library bundled with the pinned core.
extern "C" {
void cam_start(void);
void cam_stop(void);
camera_fb_t *cam_take(TickType_t timeout);
}

namespace {
constexpr char hostname[] = "studymate-camera";
constexpr char legacyHostname[] = "studymate-xiao";
constexpr char fwVersion[] = "2.0.0";
constexpr uint16_t videoPort = 8080;
constexpr uint16_t audioPort = 8081;
constexpr uint32_t sampleRate = 16000;
constexpr size_t tokenMaxLength = 128;
constexpr unsigned wifiRetryMs = 5000;
constexpr unsigned temperatureSampleMs = 250;
constexpr gpio_num_t cameraClockPin = GPIO_NUM_10;
constexpr unsigned videoFrameIntervalMs = (1000 + videoMaxFps - 1) / videoMaxFps;

static_assert(cameraFrameSize >= FRAMESIZE_96X96 && cameraFrameSize < FRAMESIZE_INVALID);
static_assert(videoMaxFps > 0 && videoMaxFps <= 10);
static_assert(videoMaxSeconds > 0 && videoCooldownSeconds > 0 && videoResumeTempC < videoStopTempC);
static_assert(microphoneGain > 0 && microphoneGain <= 32);
static_assert(sizeof(initialActionToken) <= tokenMaxLength + 1);

enum class Health { unknown, ok, failed };

struct DeviceStatus {
    Health camera = Health::unknown;
    Health mic = Health::unknown;
    bool hasViewer = false;
    bool hasListener = false;
    uint64_t frames = 0;
    uint64_t lastFrameMs = 0;
    uint64_t frameIntervalMs = 0;
    uint64_t audioBytes = 0;
    unsigned wifiReconnects = 0;
    const char *lastError = nullptr;
    float chipTempC = NAN;
    uint64_t streamStartMs = 0;
    uint64_t coolingUntilMs = 0;
    const char *lastStreamEnd = nullptr;
    bool thermalHold = false;
};

portMUX_TYPE statusLock = portMUX_INITIALIZER_UNLOCKED;
DeviceStatus deviceStatus;
char bootId[17];
const char *resetReason = nullptr;
temperature_sensor_handle_t temperatureSensor = nullptr;
char actionToken[tokenMaxLength + 1] = {};
Preferences preferences;
bool preferencesReady = false;
bool cameraInitialized = false;
char usbCommand[sizeof("STUDYMATE_TOKEN ") + 2 * tokenMaxLength] = {};
size_t usbLength = 0;
bool usbOverflow = false;

httpd_handle_t videoServer = nullptr;
httpd_handle_t audioServer = nullptr;
IPAddress networkAddress;
bool connectedBefore = false;
bool mdnsRunning = false;
std::atomic<bool> networkReady{false};
std::atomic<unsigned> networkGeneration{0};

uint64_t uptimeMs() {
    return esp_timer_get_time() / 1000;
}

const char *resetReasonName(esp_reset_reason_t reason) {
    switch (reason) {
        case ESP_RST_POWERON: return "power_on";
        case ESP_RST_EXT: return "external";
        case ESP_RST_SW: return "software";
        case ESP_RST_PANIC: return "panic";
        case ESP_RST_INT_WDT: return "interrupt_watchdog";
        case ESP_RST_TASK_WDT: return "task_watchdog";
        case ESP_RST_WDT: return "watchdog";
        case ESP_RST_DEEPSLEEP: return "deep_sleep";
        case ESP_RST_BROWNOUT: return "brownout";
        case ESP_RST_SDIO: return "sdio";
        case ESP_RST_USB: return "usb";
        case ESP_RST_JTAG: return "jtag";
        case ESP_RST_EFUSE: return "efuse";
        case ESP_RST_PWR_GLITCH: return "power_glitch";
        case ESP_RST_CPU_LOCKUP: return "cpu_lockup";
        default: return "unknown";
    }
}

void sampleTemperature() {
    float value = NAN;
    if (temperatureSensor && temperature_sensor_get_celsius(temperatureSensor, &value) != ESP_OK) {
        value = NAN;
    }
    portENTER_CRITICAL(&statusLock);
    deviceStatus.chipTempC = value;
    portEXIT_CRITICAL(&statusLock);
}

void startTemperatureSensor() {
    // Arduino's temperatureRead() asks the driver for 10–50 C. Select the
    // Arduino-ESP32 SDK range that also covers the video protection thresholds.
    const temperature_sensor_config_t config = TEMPERATURE_SENSOR_CONFIG_DEFAULT(10, 80);
    if (temperature_sensor_install(&config, &temperatureSensor) == ESP_OK &&
        temperature_sensor_enable(temperatureSensor) != ESP_OK) {
        temperature_sensor_uninstall(temperatureSensor);
        temperatureSensor = nullptr;
    }
    sampleTemperature();
}

void recordError(const char *error) {
    portENTER_CRITICAL(&statusLock);
    deviceStatus.lastError = error;
    portEXIT_CRITICAL(&statusLock);
}

const char *jsonHealth(Health health) {
    return health == Health::unknown ? "null" : health == Health::ok ? "true" : "false";
}

const char *jsonBool(bool value) {
    return value ? "true" : "false";
}

void responseHeaders(httpd_req_t *request, const char *type) {
    httpd_resp_set_type(request, type);
    httpd_resp_set_hdr(request, "Cache-Control", "no-store");
    httpd_resp_set_hdr(request, "Connection", "close");
}

esp_err_t jsonError(httpd_req_t *request, const char *status, const char *error) {
    responseHeaders(request, "application/json");
    httpd_resp_set_status(request, status);
    char body[80];
    snprintf(body, sizeof(body), "{\"error\":\"%s\"}", error);
    return httpd_resp_sendstr(request, body);
}

esp_err_t statusHandler(httpd_req_t *request) {
    portENTER_CRITICAL(&statusLock);
    const DeviceStatus snapshot = deviceStatus;
    portEXIT_CRITICAL(&statusLock);

    const uint64_t now = uptimeMs();
    char rssi[16] = "null";
    char error[48] = "null";
    char age[24] = "null";
    char fps[24] = "null";
    char temp[24] = "null";
    char streamEnd[32] = "null";
    if (WiFi.isConnected()) {
        snprintf(rssi, sizeof(rssi), "%" PRId32, WiFi.RSSI());
    }
    if (snapshot.lastError) {
        snprintf(error, sizeof(error), "\"%s\"", snapshot.lastError);
    }
    if (snapshot.frames) {
        snprintf(age, sizeof(age), "%" PRIu64, now - snapshot.lastFrameMs);
    }
    if (snapshot.hasViewer && snapshot.frameIntervalMs) {
        snprintf(fps, sizeof(fps), "%.2f", 1000.0 / snapshot.frameIntervalMs);
    }
    if (std::isfinite(snapshot.chipTempC)) {
        snprintf(temp, sizeof(temp), "%.2f", snapshot.chipTempC);
    }
    if (snapshot.lastStreamEnd) {
        snprintf(streamEnd, sizeof(streamEnd), "\"%s\"", snapshot.lastStreamEnd);
    }
    const uint64_t streamSeconds = snapshot.hasViewer ? (now - snapshot.streamStartMs) / 1000 : 0;

    char body[768];
    snprintf(body, sizeof(body),
             "{\"device\":\"camera\",\"fw_version\":\"%s\",\"boot_id\":\"%s\","
             "\"uptime_s\":%" PRIu64 ",\"rssi_dbm\":%s,\"free_mem\":%u,"
             "\"wifi_reconnects\":%u,\"last_error\":%s,\"camera_ok\":%s,\"has_viewer\":%s,"
             "\"frames_sent\":%" PRIu64 ",\"last_frame_age_ms\":%s,\"width\":%u,\"height\":%u,\"fps\":%s,"
             "\"mic_ok\":%s,\"mic_has_listener\":%s,\"mic_sample_rate\":%u,"
             "\"audio_bytes_sent\":%" PRIu64 ",\"audio_port\":%u,\"chip_temp_c\":%s,"
             "\"stream_seconds\":%" PRIu64 ",\"last_stream_end\":%s,\"reset_reason\":\"%s\"}",
             fwVersion, bootId, now / 1000, rssi, ESP.getFreeHeap(), snapshot.wifiReconnects, error,
             jsonHealth(snapshot.camera), jsonBool(snapshot.hasViewer), snapshot.frames, age,
             (unsigned) resolution[cameraFrameSize].width, (unsigned) resolution[cameraFrameSize].height, fps,
             jsonHealth(snapshot.mic), jsonBool(snapshot.hasListener), sampleRate, snapshot.audioBytes,
             (unsigned) audioPort, temp, streamSeconds, streamEnd, resetReason);
    responseHeaders(request, "application/json");
    return httpd_resp_sendstr(request, body);
}

bool startCamera() {
    if (cameraInitialized) {
        esp_rom_gpio_connect_out_signal(cameraClockPin, CAM_CLK_IDX, false, false);
        delay(10);
        sensor_t *sensor = esp_camera_sensor_get();
        if (sensor && (sensor->id.PID == OV3660_PID || sensor->id.PID == OV5640_PID) &&
            sensor->set_reg(sensor, 0x3008, 0x40, 0) != 0) {
            return false;
        }
        cam_start();
        return true;
    }

    camera_config_t config{};
    config.pin_pwdn = -1;
    config.pin_reset = -1;
    config.pin_xclk = cameraClockPin;
    config.pin_sccb_sda = 40;
    config.pin_sccb_scl = 39;
    config.pin_d0 = 15;
    config.pin_d1 = 17;
    config.pin_d2 = 18;
    config.pin_d3 = 16;
    config.pin_d4 = 14;
    config.pin_d5 = 12;
    config.pin_d6 = 11;
    config.pin_d7 = 48;
    config.pin_vsync = 38;
    config.pin_href = 47;
    config.pin_pclk = 13;
    config.xclk_freq_hz = 20000000;
    config.ledc_timer = LEDC_TIMER_0;
    config.ledc_channel = LEDC_CHANNEL_0;
    config.pixel_format = PIXFORMAT_JPEG;
    config.frame_size = cameraFrameSize;
    config.jpeg_quality = 12;
    config.fb_count = 1;
    config.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
    config.fb_location = CAMERA_FB_IN_PSRAM;
    cameraInitialized = esp_camera_init(&config) == ESP_OK;
    return cameraInitialized;
}

bool networkAvailable(unsigned generation) {
    return networkReady.load() && networkGeneration.load() == generation;
}

void stopCameraClock() {
    // Explicitly detach the S3 LCD_CAM clock from the sensor pin. This also
    // covers driver versions that leave GPIO10 muxed to XCLK after deinit.
    gpio_reset_pin(cameraClockPin);
    esp_rom_gpio_connect_out_signal(cameraClockPin, SIG_GPIO_OUT_IDX, false, false);
    gpio_set_level(cameraClockPin, 0);
    gpio_set_direction(cameraClockPin, GPIO_MODE_OUTPUT);
}

void stopCamera() {
    // Retain the initialized DMA channel across viewers. The audio driver can allocate
    // and release its own channel without changing which channel the camera will resume on.
    cam_stop();
    sensor_t *sensor = esp_camera_sensor_get();
    if (sensor && (sensor->id.PID == OV3660_PID || sensor->id.PID == OV5640_PID) &&
        sensor->set_reg(sensor, 0x3008, 0x40, 0x40) != 0) {
        recordError("camera_standby_failed");
    }
    stopCameraClock();
    // A one-buffer camera can already have queued its next frame before the socket closed.
    // Discard that frame rather than sending it to the next viewer.
    if (camera_fb_t *queued = cam_take(pdMS_TO_TICKS(25))) {
        esp_camera_fb_return(queued);
    }
}

const char *videoProtection(uint64_t deadline, bool &thermalHold) {
    portENTER_CRITICAL(&statusLock);
    const float temperature = deviceStatus.chipTempC;
    portEXIT_CRITICAL(&statusLock);
    if (!std::isfinite(temperature) || temperature >= videoStopTempC) {
        thermalHold = true;
        return std::isfinite(temperature) ? "over_temp" : "temperature_unavailable";
    }
    return uptimeMs() >= deadline ? "max_duration" : nullptr;
}

void streamVideo(httpd_req_t *request, unsigned generation) {
    portENTER_CRITICAL(&statusLock);
    const uint64_t deadline = deviceStatus.streamStartMs + uint64_t(videoMaxSeconds) * 1000;
    portEXIT_CRITICAL(&statusLock);
    if (!startCamera()) {
        stopCameraClock();
        portENTER_CRITICAL(&statusLock);
        deviceStatus.camera = Health::failed;
        deviceStatus.lastError = "camera_start_failed";
        deviceStatus.lastStreamEnd = "camera_start_failed";
        portEXIT_CRITICAL(&statusLock);
        jsonError(request, "503 Service Unavailable", "camera_start_failed");
        return;
    }

    responseHeaders(request, "multipart/x-mixed-replace; boundary=frame");
    uint64_t previousFrameMs = 0;
    const char *end = "wifi_disconnected";
    bool thermalHold = false;
    bool protectedEnd = false;
    while (networkAvailable(generation)) {
        esp_task_wdt_reset();
        if (const char *reason = videoProtection(deadline, thermalHold)) {
            end = reason;
            protectedEnd = true;
            break;
        }
        camera_fb_t *frame = esp_camera_fb_get();
        esp_task_wdt_reset();
        if (const char *reason = videoProtection(deadline, thermalHold)) {
            if (frame) {
                esp_camera_fb_return(frame);
            }
            end = reason;
            protectedEnd = true;
            break;
        }
        if (!frame || frame->format != PIXFORMAT_JPEG || frame->len == 0) {
            if (frame) {
                esp_camera_fb_return(frame);
            }
            portENTER_CRITICAL(&statusLock);
            deviceStatus.camera = Health::failed;
            deviceStatus.lastError = "camera_frame_failed";
            portEXIT_CRITICAL(&statusLock);
            if (!previousFrameMs) {
                jsonError(request, "503 Service Unavailable", "camera_frame_failed");
            }
            end = "camera_frame_failed";
            break;
        }
        char part[100];
        const int size = snprintf(part, sizeof(part),
                                  "--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %zu\r\n\r\n", frame->len);
        const bool sent = httpd_resp_send_chunk(request, part, size) == ESP_OK &&
                          httpd_resp_send_chunk(request, reinterpret_cast<const char *>(frame->buf), frame->len) == ESP_OK &&
                          httpd_resp_send_chunk(request, "\r\n", 2) == ESP_OK;
        esp_camera_fb_return(frame);
        if (!sent) {
            end = "client_disconnected";
            break;
        }
        const uint64_t now = uptimeMs();
        portENTER_CRITICAL(&statusLock);
        deviceStatus.camera = Health::ok;
        deviceStatus.frames++;
        deviceStatus.lastFrameMs = now;
        deviceStatus.frameIntervalMs = previousFrameMs ? now - previousFrameMs : 0;
        portEXIT_CRITICAL(&statusLock);
        previousFrameMs = now;
        const uint64_t remainingMs = deadline > now ? deadline - now : 0;
        delay(std::min<uint64_t>(videoFrameIntervalMs, remainingMs));
    }
    stopCamera();
    portENTER_CRITICAL(&statusLock);
    deviceStatus.lastStreamEnd = end;
    if (protectedEnd) {
        deviceStatus.coolingUntilMs = uptimeMs() + uint64_t(videoCooldownSeconds) * 1000;
        deviceStatus.thermalHold = thermalHold;
    }
    portEXIT_CRITICAL(&statusLock);
    if (protectedEnd && previousFrameMs && httpd_resp_send_chunk(request, "--frame--\r\n", 11) == ESP_OK) {
        httpd_resp_send_chunk(request, nullptr, 0);
    }
}

void streamAudio(httpd_req_t *request, unsigned generation) {
    I2SClass microphone;
    microphone.setPort(I2S_NUM_0);
    microphone.setPinsPdmRx(42, 41);
    microphone.setTimeout(250);
    if (!microphone.begin(I2S_MODE_PDM_RX, sampleRate, I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO)) {
        portENTER_CRITICAL(&statusLock);
        deviceStatus.mic = Health::failed;
        deviceStatus.lastError = "mic_start_failed";
        portEXIT_CRITICAL(&statusLock);
        jsonError(request, "503 Service Unavailable", "mic_start_failed");
        return;
    }

    // Signed, little-endian PCM. Use explicit headers because audio/L16 is big-endian.
    responseHeaders(request, "application/octet-stream");
    httpd_resp_set_hdr(request, "X-Audio-Format", "pcm_s16le");
    httpd_resp_set_hdr(request, "X-Audio-Sample-Rate", "16000");
    httpd_resp_set_hdr(request, "X-Audio-Channels", "1");
    int16_t pcm[640];
    bool captured = false;
    while (networkAvailable(generation)) {
        esp_task_wdt_reset();
        const size_t count = microphone.readBytes(reinterpret_cast<char *>(pcm), sizeof(pcm));
        if (count != sizeof(pcm)) {
            portENTER_CRITICAL(&statusLock);
            deviceStatus.mic = Health::failed;
            deviceStatus.lastError = "mic_read_failed";
            portEXIT_CRITICAL(&statusLock);
            if (!captured) {
                jsonError(request, "503 Service Unavailable", "mic_read_failed");
            }
            break;
        }
        captured = true;
        if (microphoneGain != 1.0f) {
            for (auto &sample : pcm) {
                sample = std::clamp(static_cast<int>(sample * microphoneGain), INT16_MIN, INT16_MAX);
            }
        }
        const bool sent = httpd_resp_send_chunk(request, reinterpret_cast<const char *>(pcm), count) == ESP_OK;
        portENTER_CRITICAL(&statusLock);
        deviceStatus.mic = Health::ok;
        if (sent) {
            deviceStatus.audioBytes += count;
        }
        portEXIT_CRITICAL(&statusLock);
        if (!sent) {
            break;
        }
    }
}

void finishRequest(httpd_req_t *request) {
    // Prevent another HTTP request on this socket once ownership returns to the server.
    const int socket = httpd_req_to_sockfd(request);
    if (socket >= 0) {
        shutdown(socket, SHUT_RDWR);
    }
    httpd_req_async_handler_complete(request);
}

template <bool audio>
void streamTask(void *argument) {
    auto *request = static_cast<httpd_req_t *>(argument);
    const unsigned generation = networkGeneration.load();
    esp_task_wdt_add(nullptr);
    if (audio) {
        streamAudio(request, generation);
    } else {
        streamVideo(request, generation);
    }
    finishRequest(request);
    portENTER_CRITICAL(&statusLock);
    (audio ? deviceStatus.hasListener : deviceStatus.hasViewer) = false;
    portEXIT_CRITICAL(&statusLock);
    esp_task_wdt_delete(nullptr);
    vTaskDelete(nullptr);
}

esp_err_t coolingResponse(httpd_req_t *request, unsigned seconds, bool thermalHold) {
    char retry[16];
    char body[96];
    snprintf(retry, sizeof(retry), "%u", std::max(1U, seconds));
    snprintf(body, sizeof(body), "{\"error\":\"cooling\",\"remaining_seconds\":%u,\"thermal_hold\":%s}",
             seconds, jsonBool(thermalHold));
    responseHeaders(request, "application/json");
    httpd_resp_set_status(request, "503 Service Unavailable");
    httpd_resp_set_hdr(request, "Retry-After", retry);
    return httpd_resp_sendstr(request, body);
}

bool authorized(httpd_req_t *request) {
    char token[tokenMaxLength + 1];
    if (httpd_req_get_hdr_value_str(request, "X-StudyMate-Token", token, sizeof(token)) != ESP_OK) {
        return false;
    }
    const size_t length = strlen(token);
    portENTER_CRITICAL(&statusLock);
    const size_t expected = strlen(actionToken);
    unsigned difference = length ^ expected;
    for (size_t i = 0; i < expected; i++) {
        difference |= actionToken[i] ^ (i < length ? token[i] : 0);
    }
    portEXIT_CRITICAL(&statusLock);
    return expected && difference == 0;
}

template <bool audio>
esp_err_t streamHandler(httpd_req_t *request) {
    if (audio && !authorized(request)) {
        return jsonError(request, "401 Unauthorized", "unauthorized");
    }
    if (!networkReady.load()) {
        return jsonError(request, "503 Service Unavailable", "wifi_disconnected");
    }
    portENTER_CRITICAL(&statusLock);
    bool &active = audio ? deviceStatus.hasListener : deviceStatus.hasViewer;
    const bool busy = active;
    const uint64_t now = uptimeMs();
    unsigned coolingSeconds = 0;
    bool thermalHold = false;
    bool validTemperature = true;
    if (!audio && !busy) {
        const float temperature = deviceStatus.chipTempC;
        validTemperature = std::isfinite(temperature);
        if (!deviceStatus.thermalHold && validTemperature && temperature >= videoStopTempC) {
            deviceStatus.thermalHold = true;
            deviceStatus.coolingUntilMs = now + uint64_t(videoCooldownSeconds) * 1000;
        }
        if (deviceStatus.thermalHold && validTemperature && temperature < videoResumeTempC) {
            deviceStatus.thermalHold = false;
        }
        thermalHold = deviceStatus.thermalHold;
        if (deviceStatus.coolingUntilMs > now) {
            coolingSeconds = (deviceStatus.coolingUntilMs - now + 999) / 1000;
        }
        if (!coolingSeconds && !thermalHold && validTemperature) {
            deviceStatus.frameIntervalMs = 0;
            deviceStatus.streamStartMs = now;
        }
    }
    active = busy || (!coolingSeconds && !thermalHold && validTemperature);
    portEXIT_CRITICAL(&statusLock);
    if (busy) {
        return jsonError(request, "503 Service Unavailable", audio ? "busy" : "stream_busy");
    }
    if (coolingSeconds || thermalHold) {
        return coolingResponse(request, coolingSeconds, thermalHold);
    }
    if (!validTemperature) {
        return jsonError(request, "503 Service Unavailable", "temperature_unavailable");
    }

    httpd_req_t *async = nullptr;
    if (httpd_req_async_handler_begin(request, &async) == ESP_OK) {
        if (xTaskCreate(streamTask<audio>, audio ? "pcm" : "mjpeg", 6144, async, 4, nullptr) == pdPASS) {
            return ESP_OK;
        }
        jsonError(async, "503 Service Unavailable", "stream_start_failed");
        finishRequest(async);
    }
    portENTER_CRITICAL(&statusLock);
    active = false;
    deviceStatus.lastError = "stream_start_failed";
    portEXIT_CRITICAL(&statusLock);
    return async ? ESP_OK : jsonError(request, "503 Service Unavailable", "stream_start_failed");
}

bool startHttp(httpd_handle_t &server, uint16_t port) {
    httpd_config_t config = HTTPD_DEFAULT_CONFIG();
    config.server_port = port;
    config.ctrl_port += port - videoPort;
    config.max_open_sockets = 4;
    config.max_resp_headers = 6;
    config.recv_wait_timeout = 1;
    config.send_wait_timeout = 1;
    httpd_uri_t status{};
    status.uri = "/status";
    status.method = HTTP_GET;
    status.handler = statusHandler;
    httpd_uri_t stream{};
    stream.uri = port == videoPort ? "/stream" : "/audio";
    stream.method = HTTP_GET;
    stream.handler = port == videoPort ? streamHandler<false> : streamHandler<true>;
    if (httpd_start(&server, &config) != ESP_OK) {
        return false;
    }
    if ((port == videoPort && httpd_register_uri_handler(server, &status) != ESP_OK) ||
        httpd_register_uri_handler(server, &stream) != ESP_OK) {
        httpd_stop(server);
        server = nullptr;
        return false;
    }
    return true;
}

void updateNetwork() {
    const IPAddress current = WiFi.isConnected() ? WiFi.localIP() : IPAddress();
    if (current != networkAddress) {
        networkReady.store(false);
        networkGeneration.fetch_add(1);
        if (mdnsRunning) {
            MDNS.end();
            mdnsRunning = false;
        }
        networkAddress = current;
        if (current != IPAddress()) {
            portENTER_CRITICAL(&statusLock);
            deviceStatus.wifiReconnects += connectedBefore;
            portEXIT_CRITICAL(&statusLock);
            connectedBefore = true;
            networkReady.store(true);
        }
    }

    static uint32_t lastRetry = 0;
    const uint32_t now = millis();
    if (now - lastRetry < wifiRetryMs) {
        return;
    }
    lastRetry = now;
    if (!networkReady.load()) {
        if (wifiSsid[0]) {
            WiFi.reconnect();
        }
        return;
    }

    if ((!videoServer && !startHttp(videoServer, videoPort)) ||
        (!audioServer && !startHttp(audioServer, audioPort))) {
        recordError("http_listen_failed");
    }
    if (!mdnsRunning) {
        mdns_ip_addr_t legacy{};
        legacy.addr.type = ESP_IPADDR_TYPE_V4;
        legacy.addr.u_addr.ip4.addr = static_cast<uint32_t>(current);
        mdnsRunning = MDNS.begin(hostname) && MDNS.addService("http", "tcp", videoPort) &&
                      mdns_delegate_hostname_add(legacyHostname, &legacy) == ESP_OK;
        if (!mdnsRunning) {
            MDNS.end();
            recordError("mdns_start_failed");
        }
    }
}

int hexDigit(char value) {
    if (value >= '0' && value <= '9') {
        return value - '0';
    }
    if (value >= 'a' && value <= 'f') {
        return value - 'a' + 10;
    }
    return -1;
}

bool setToken(const char *hex) {
    const size_t length = strlen(hex);
    if (!preferencesReady || !length || length % 2 || length > 2 * tokenMaxLength) {
        return false;
    }
    char decoded[tokenMaxLength + 1] = {};
    for (size_t i = 0; i < length / 2; i++) {
        const int high = hexDigit(hex[2 * i]);
        const int low = hexDigit(hex[2 * i + 1]);
        if (high < 0 || low < 0) {
            return false;
        }
        const int value = (high << 4) | low;
        if (value < 33 || value > 126) {
            return false;
        }
        decoded[i] = value;
    }
    if (strcmp(actionToken, decoded) == 0) {
        return true;
    }
    if (preferences.putString("action_token", decoded) != length / 2) {
        recordError("token_write_failed");
        return false;
    }
    portENTER_CRITICAL(&statusLock);
    memcpy(actionToken, decoded, sizeof(decoded));
    portEXIT_CRITICAL(&statusLock);
    return true;
}

void handleUsb() {
    while (Serial.available()) {
        const int next = Serial.read();
        if (next == '\r') {
            continue;
        }
        if (next == '\n') {
            usbCommand[usbLength] = '\0';
            constexpr char prefix[] = "STUDYMATE_TOKEN ";
            if (!usbOverflow && strcmp(usbCommand, "STUDYMATE_INFO") == 0) {
                const String address = networkReady.load() ? networkAddress.toString() : "-";
                Serial.printf("STUDYMATE_USB camera %u %s %u\n", videoPort, address.c_str(), audioPort);
            } else if (!usbOverflow && strncmp(usbCommand, prefix, sizeof(prefix) - 1) == 0) {
                Serial.println(setToken(usbCommand + sizeof(prefix) - 1) ? "STUDYMATE_TOKEN_OK" : "STUDYMATE_TOKEN_ERROR");
            }
            usbLength = 0;
            usbOverflow = false;
        } else if (usbLength < sizeof(usbCommand) - 1) {
            usbCommand[usbLength++] = next;
        } else {
            usbOverflow = true;
        }
    }
}
}  // namespace

void setup() {
    Serial.begin(115200);
    enableLoopWDT();
    resetReason = resetReasonName(esp_reset_reason());
    stopCameraClock();
    startTemperatureSensor();
    const uint32_t first = esp_random();
    const uint32_t second = esp_random();
    snprintf(bootId, sizeof(bootId), "%08" PRIx32 "%08" PRIx32, first, second);

    memcpy(actionToken, initialActionToken, sizeof(initialActionToken));
    preferencesReady = preferences.begin("studymate", false);
    if (preferencesReady && preferences.isKey("action_token")) {
        preferences.getString("action_token", actionToken, sizeof(actionToken));
    }
    WiFi.persistent(false);
    WiFi.setHostname(hostname);
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    if (wifiSsid[0]) {
        WiFi.begin(wifiSsid, wifiPassword);
    } else {
        recordError("wifi_config_missing");
    }
}

void loop() {
    static uint32_t lastTemperature = 0;
    const uint32_t now = millis();
    if (now - lastTemperature >= temperatureSampleMs) {
        sampleTemperature();
        lastTemperature = now;
    }
    updateNetwork();
    handleUsb();
    delay(20);
}
