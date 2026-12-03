# 摄像头板

摄像头板是 Seeed XIAO ESP32-S3 Sense，使用 Sense 扩展板上的 OV3660。固件沿用台架实测的 20 MHz XCLK 和 QQVGA（160×120）RGB565 模式，再用 `jpeg.Encoder` 以 `RGB565_BE` 输入转换为 JPEG。每帧后等待 200 ms，实际帧率包含采集和编码耗时。数据脚与同步脚完整列在 [启动代码](main.py)。

刷回之前的运行状态请用 [整片备份](../README.md#备份与刷回-micropython)。板端已经运行带 `camera` 和 `jpeg` 模块的 MicroPython 1.27.0 时，也可通过 USB 更新应用。先设置 `CAMERA_USB` 与本地的 `WIFI_CONFIG`，再从仓库根目录执行：

```sh
uvx mpremote connect "$CAMERA_USB" fs cp "$WIFI_CONFIG" :/wifi_config.py
uvx mpremote connect "$CAMERA_USB" fs cp firmware/shared/device_http.py firmware/camera/legacy-micropython/main.py :/ + reset
```
