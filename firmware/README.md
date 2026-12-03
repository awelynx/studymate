# StudyMate 板端固件

主板 `main` 使用 Adafruit Feather ESP32 V2 和 MicroPython 1.26.0。在同一组 I²C 上驱动 SCD4x 和 OLED。摄像头板 `camera` 使用 Seeed XIAO ESP32-S3 Sense 和 Arduino-ESP32，部署和回滚步骤见 [摄像头板](camera/README.md)。

## 主板 USB 备份与部署

在仓库根目录设置 `MAIN_USB` 为主板串口设备，设置 `WIFI_CONFIG` 为本机已有的 Wi‑Fi 配置文件。文件格式见 [Wi-Fi 示例](shared/wifi_config.example.py)，把实际文件放在 `data/local/` 等未入库的位置。可用 `uvx mpremote connect list` 查串口。

先备份主板上的文件：

```sh
mkdir -p data/local/hardware-backups/pre-install/main
uvx mpremote connect "$MAIN_USB" fs cp -r :/ data/local/hardware-backups/pre-install/main/
```

主板使用台架上已安装的 `ssd1306.py`。全新板可先通过 `uvx mpremote connect "$MAIN_USB" mip install ssd1306` 安装 MicroPython SSD1306 驱动。复制 Wi‑Fi 配置和程序，然后软重启：

```sh
uvx mpremote connect "$MAIN_USB" fs cp "$WIFI_CONFIG" :/wifi_config.py
uvx mpremote connect "$MAIN_USB" fs cp firmware/shared/device_http.py firmware/main/scd4x.py firmware/main/main.py firmware/main/actuators.py firmware/main/action_http.py :/ + reset
```

主板上电自动运行 `main.py`，使用主机名 `studymate-feather`。若 Mac 无法解析板子的主机名，联网后运行 `uv run sm devices find`。命令会查询已插入并能识别的 USB 串口，将地址保存到 `data/local/devices.toml`，并重启通过 REPL 查询的 MicroPython 板以恢复自动运行。等待板子重新联网后再启动或重启 Agent。

主板监听 80 并提供 `/status`、`/reading`。摄像头板监听 8080 并提供 `/status`、`/stream`，另通过 `/status` 公布 `/audio` 端口。接口字段见 [设备和信号](../docs/dashboard-service-contract.md#设备和信号)。

## 主板动作

部署后通过 USB 运行 `uv run sm devices find`，同步主板的 `action_config.py` 和本机的 `data/local/devices.toml`，供动作请求鉴权。首次使用时生成令牌。

- `POST /action` 接受 `{id, kind, params, expires_ms}`。`X-StudyMate-Token` 无效时返回 HTTP 401。相对有效期从板端接收 HTTP 请求开始计算。动作已开始执行时按自身时长结束。
- `display` 接受最多两行 16 位可打印 ASCII 字符及 1 至 60 秒的 `hold_s`，默认 20 秒。OLED 写入完成即返回 `done`，保留文字期间可以执行下一条动作。超时后恢复读数页面。
- `gesture` 接受 `name: "raise_hand"` 和 0 至 10 秒的 `hold_s`，默认 3 秒。GPIO4 输出 50 Hz PWM，返回静止位并等待台架实测的回位时间后关闭 PWM。空载脉宽见 `firmware/main/actuators.py` 的 `REST_NS`（1.50 ms）与 `RAISED_NS`（1.65 ms）。调整时每次只小幅修改对应的纳秒常量，先拆摇臂空载确认方向和行程，再接负载。舵机用外置 5 V，电源负端与板共地。
- `sound` 接受 `name: "chime"` 与 0 至 1 的 `volume`，默认 0.2。音符为 523、659 和 784 Hz，总长 0.9 秒。I²S 的 BCLK、LRCLK、DIN 分别接 GPIO25、19、21，功放用共地外置 5 V。
- `POST /audio` 接受 16 kHz、16 bit、小端双声道原始 PCM，最长 10 秒。请求头为 `X-StudyMate-Token`、`X-Action-ID`、`X-Expires-Ms` 和标准 `Content-Length`。网络和 I²S 分块处理，`written_bytes` 记录实际写入的 PCM 字节数。声音和动作期间仍处理 SCD4x 测量与 HTTP 读数。
- `GET /action/<id>` 返回 `accepted`、`done`、`busy`、`expired` 或 `error`。忙时不排队。当前开机最近 32 个已结束的 ID 和正在执行的 ID 会去重，GET 读取结果不需要令牌。动作 POST 的业务结果使用 HTTP 200，协议错误使用 HTTP 400。
- `/status` 附带 `last_action` 和 `actuators`。动作回执的 `completed_ms` 是板端开机后的毫秒数，`reason` 给出错误码。初始化状态表示板端驱动已启动。舵机没有位置反馈，功放没有声音回读。按键仍未接入。
