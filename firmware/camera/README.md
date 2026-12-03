# StudyMate 摄像头板

Seeed XIAO ESP32-S3 Sense 上电后加入 Wi‑Fi，发布 `studymate-camera.local` 和兼容旧配置的 `studymate-xiao.local`。Wi‑Fi 断开后会重连。Mac 通过 HTTP 主动取流。板端只在 RAM 中保留发送所需的帧与音频分块。

## 构建与烧录

在仓库根目录执行。缺少 Arduino CLI 时先运行 `brew install arduino-cli`。脚本固定 Arduino-ESP32 3.3.13，包含相同版本的 ESP_I2S、ESPmDNS、Preferences、WiFi 及随板卡包发布的 esp32-camera 和 ESP-IDF HTTP 服务器。板型是 XIAO ESP32-S3，启用 OPI PSRAM 和硬件 USB CDC。

```sh
firmware/camera/arduino.sh build
```

只做离线编译时可以直接用空白示例。在烧录前，用 `install -m 600 firmware/camera/camera_secrets.example.h firmware/camera/camera_secrets.h` 创建本地配置，填写 Wi‑Fi 名称、密码和动作令牌。复用 `data/local/devices.toml` 中已有的主板动作令牌。也可以通过下方的 USB 命令配置令牌。构建产物和板卡工具链在被 Git 忽略的 `data/local/camera-arduino/`，烧录产物也包含该次构建的凭据。

备份现有固件后将 `CAMERA_USB` 设置为摄像头板的串口设备，再执行：

```sh
firmware/camera/arduino.sh upload "$CAMERA_USB"
```

## HTTP 与 USB

| 请求 | 行为 |
| --- | --- |
| `GET /status`，8080 | 保留原有字段及麦克风字段。`chip_temp_c` 为芯片内部温度，`stream_seconds` 为当前视频连接持续秒数，空闲时为 0。`last_stream_end` 为上次视频连接结束原因，`reset_reason` 为本次启动的复位原因。两路设备状态在第一次尝试采集前为 `null`。帧数和音频字节数在本次启动内累计。 |
| `GET /stream`，8080 | 原生 JPEG 的 MJPEG 流，默认 320×240，上限 10 帧/秒。单观看者，忙时返回 HTTP 503 和 `stream_busy`。连接结束后停止摄像头时钟，OV3660 和 OV5640 还会进入软件待机。只收音时摄像头保持停机。 |
| `GET /audio`，端口取自 `/status`（默认 8081） | HTTP 分块传输 16 kHz、16 位、单声道、小端有符号 PCM。响应头是 `X-Audio-Format: pcm_s16le`、`X-Audio-Sample-Rate: 16000`、`X-Audio-Channels: 1`。`X-StudyMate-Token` 缺失或无效时返回 HTTP 401。单收听者，忙时返回 HTTP 503 和 `busy`。连接结束后释放麦克风。 |

首次取流时初始化相机驱动。后续连接复用驱动的 DMA 通道。空闲时关采集、切断传感器时钟并丢弃已排队的帧，避免下一位观看者收到上次连接的画面。

在 [camera_settings.h](camera_settings.h) 修改 `cameraFrameSize` 和 `videoMaxFps` 调整视频分辨率和帧率上限。修改 `microphoneGain` 可调整固定数字增益，默认 1.0 倍，超过 16 位范围的样本会被限幅。PDM 麦克风使用 GPIO42 时钟和 GPIO41 数据。[Seeed 摄像头示例](https://wiki.seeedstudio.com/xiao_esp32s3_camera_usage/) · [Seeed 麦克风示例](https://wiki.seeedstudio.com/xiao_esp32s3_sense_mic/) · [Arduino I2S API](https://docs.espressif.com/projects/arduino-esp32/en/latest/api/i2s.html)

保护常量与相机配置放在同一个头文件。每次视频连接最长 `videoMaxSeconds`（默认 300 秒），达到上限后结束响应，`last_stream_end` 为 `max_duration`。芯片达到 `videoStopTempC`（默认 75°C）时主动结束视频并记录为 `over_temp`。两种保护触发后均至少冷却 `videoCooldownSeconds`（默认 30 秒），过热时还需降到 `videoResumeTempC`（默认 65°C）以下。冷却期内返回 HTTP 503、`error: cooling`、`remaining_seconds`、`thermal_hold` 和 `Retry-After`。固定冷却期结束后若仍未降到恢复阈值，`remaining_seconds` 为 0，`thermal_hold` 为 `true`。修改这些常量后重新构建和烧录。

固件使用 Arduino 板卡包内的 ESP-IDF 温度接口覆盖保护阈值。ESP32-S3 的 −10 至 80°C 量程标称误差小于 1°C，保护使用 75°C 和 65°C 的原定值。读不到温度时 `chip_temp_c` 为 `null`，视频暂停。主循环和音视频任务由板卡包的任务看门狗监控。内部读数用于保护芯片，外壳温度需要另外测量。[Espressif 温度传感器说明](https://docs.espressif.com/projects/esp-idf/en/v5.2.5/esp32s3/api-reference/peripherals/temp_sensor.html)

上电联网后运行 `uv run sm devices find`，会查询摄像头板的当前地址和端口，并同步动作令牌。令牌通过 USB 写入板端 NVS，重启后继续使用，优先于构建时的默认值。USB CDC 以 115200 波特工作。`STUDYMATE_INFO` 查询两个 HTTP 端口和当前地址。`STUDYMATE_TOKEN <hex>` 写入十六进制编码的令牌并返回确认。查询和写入均以换行结尾，运行中的 Arduino 摄像头板无需重启。通过 USB 查询现有 MicroPython 板时仍使用原有流程。

## 备份与刷回 MicroPython

首次切换前，将摄像头板切到 ROM 下载模式。若软件控制台无法切换，可断开摄像头板 USB，按住 BOOT，再接上 USB 并松开 BOOT。重新枚举并将 `CAMERA_USB` 设置为这时的 USB Serial/JTAG 端口。用构建脚本安装的 esptool 读取整片闪存，保持下载模式以供校验。备份含板端本地配置。[Seeed 下载模式说明](https://wiki.seeedstudio.com/noport_upload_fails/)

```sh
ESPTOOL=data/local/camera-arduino/toolchain/packages/esp32/tools/esptool_py/5.3.1/esptool
CAMERA_BACKUP=data/local/hardware-backups/camera-pre-arduino.bin
umask 077
mkdir -p data/local/hardware-backups
"$ESPTOOL" --chip esp32s3 --port "$CAMERA_USB" --baud 115200 --before no-reset --after no-reset read-flash 0 ALL "$CAMERA_BACKUP"
wc -c < "$CAMERA_BACKUP"
shasum -a 256 "$CAMERA_BACKUP" > "$CAMERA_BACKUP.sha256"
"$ESPTOOL" --chip esp32s3 --port "$CAMERA_USB" --baud 115200 --before no-reset --after no-reset verify-flash 0 "$CAMERA_BACKUP"
```

如 USB 大块读取中断，可用 esptool 分段读取全部范围，再对拼接后的整片备份执行 `verify-flash`。实测用 esptool 5.3.1 和 1 KiB 传输包可读出完整的 8 MiB。

板子保持在 ROM 下载模式时，可以用 esptool 烧录 Arduino CLI 生成的四个映像：

```sh
BUILD=data/local/camera-arduino/build
"$ESPTOOL" --chip esp32s3 --port "$CAMERA_USB" --baud 115200 --before no-reset --after hard-reset write-flash \
  --flash-mode keep --flash-freq keep --flash-size keep \
  0x0 "$BUILD/camera.ino.bootloader.bin" 0x8000 "$BUILD/camera.ino.partitions.bin" \
  0xe000 "$BUILD/boot_app0.bin" 0x10000 "$BUILD/camera.ino.bin"
```

烧录成功后如果应用未启动，普通拔插摄像头板 USB。刷回旧固件前，重新进入 ROM 下载模式并设置 `CAMERA_USB`。先校验备份，再从地址 0 原样写回：

```sh
shasum -a 256 -c "$CAMERA_BACKUP.sha256"
"$ESPTOOL" --chip esp32s3 --port "$CAMERA_USB" --baud 115200 --before no-reset --after hard-reset write-flash --flash-mode keep --flash-freq keep --flash-size keep 0 "$CAMERA_BACKUP"
```

原有应用源码在 [legacy-micropython](legacy-micropython/README.md)。整片备份恢复后，板子会以旧固件自动运行。
