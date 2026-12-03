# StudyMate 板端固件

主板 `main` 使用 Adafruit Feather ESP32 V2 和 MicroPython 1.26.0。在同一组 I²C 上驱动 SCD4x 和 OLED。摄像头板 `camera` 使用 Seeed XIAO ESP32-S3 Sense 和 Arduino-ESP32，部署和回滚步骤见 [摄像头板](camera/README.md)。

## 主板 USB 备份与部署

在仓库根目录设置 `MAIN_USB` 为主板串口设备，设置 `WIFI_CONFIG` 为本机已有的 Wi‑Fi 配置文件。文件格式见 [Wi-Fi 示例](shared/wifi_config.example.py)，把实际文件放在 `data/local/` 等未入库的位置。可用 `uvx mpremote connect list` 查串口。

先备份主板上的文件：

```sh
mkdir -p data/local/hardware-backups/pre-install/main
uvx mpremote connect "$MAIN_USB" fs cp -r :/ data/local/hardware-backups/pre-install/main/
```

主板需要 `ssd1306.py`。可通过 `uvx mpremote connect "$MAIN_USB" mip install ssd1306` 安装 MicroPython SSD1306 驱动。复制 Wi‑Fi 配置和程序，然后软重启：

```sh
uvx mpremote connect "$MAIN_USB" fs cp "$WIFI_CONFIG" :/wifi_config.py
uvx mpremote connect "$MAIN_USB" fs cp firmware/shared/device_http.py firmware/main/scd4x.py firmware/main/adxl345.py firmware/main/main.py firmware/main/actuators.py firmware/main/action_http.py firmware/main/oled_eyes.py :/ + reset
```

主板上电自动运行 `main.py`，使用主机名 `studymate-feather`。若 Mac 无法解析板子的主机名，联网后运行 `uv run sm devices find`。命令会查询已插入并能识别的 USB 串口，将地址保存到 `data/local/devices.toml`，并重启通过 REPL 查询的 MicroPython 板以恢复自动运行。等待板子重新联网后再启动或重启 Agent。

主板监听 80 并提供 `/status`、`/reading`。摄像头板监听 8080 并提供 `/status`、`/stream`，另通过 `/status` 公布 `/audio` 端口。接口字段见 [设备和信号](../docs/dashboard-service-contract.md#设备和信号)。

可选 ADXL345 通过 `GET /motion` 返回 `valid` 和按 X、Y、Z 排列的 `axes_g`。模块并接在 I²C 总线的 `0x53`，使用 25 Hz 输出、±4 g 量程和全分辨率。配置传感器时可返回 `warming_up`，读不到芯片时返回 `unavailable`。面板设备页约每秒读取最新一组。

固件读取 ADXL345 的 `INT_SOURCE` 并将单击或双击放入队列。参数集中在 `firmware/main/adxl345.py`，阈值 3.25 g，脉冲最长 20 ms，双击间隔的屏蔽期为 40 ms，随后有 200 ms 窗口开始第二次拍打。三个轴均参与检测。主板禁用舵机运动期间、运动结束后 1 秒以及扬声器播放期间的检测。令牌及序号格式见[服务契约](../docs/dashboard-service-contract.md#设备页三轴加速度)。参数单位和采样机制见 [ADXL345 数据手册](https://www.analog.com/media/en/technical-documentation/data-sheets/adxl345.pdf)。

## 主板动作

部署后通过 USB 运行 `uv run sm devices find`，同步主板的 `action_config.py` 和本机的 `data/local/devices.toml`，供动作请求鉴权。首次使用时生成令牌。

- `POST /action` 接受 `{id, kind, params, expires_ms}`。`X-StudyMate-Token` 无效时返回 HTTP 401。相对有效期从板端接收 HTTP 请求开始计算。动作已开始执行时按自身时长结束。
- `display` 接受最多两行 16 位可打印 ASCII 字符及 1 至 60 秒的 `hold_s`，默认 20 秒。OLED 写入完成即返回 `done`，保留文字期间可以执行下一条动作。超时后恢复读数页面。
- `display` 也可发送 `expression: "blink"`、`"happy"` 或 `"tired"`，省略 `lines`。`hold_s` 为 1 至 10 秒，默认 3 秒。动作在固件主循环内以最高 10 FPS 播放，结束后返回 `done` 并恢复读数页面。
- `listening`、`focus` 和 `buddy` 表情可单独显示，表情也可与 `lines` 同帧显示。组合显示写入 OLED 后立即返回 `done`，使用普通文字的时长范围。单独发送 `{"expression":"listening"}` 时保持监听图标，发送 `{"expression":"listening","hold_s":0}` 时清除该状态。临时文字和表情可覆盖监听图标，时长结束后恢复当前监听状态。
- `gesture` 接受 `name: "raise_hand"` 和 0 至 10 秒的 `hold_s`，默认 3 秒。GPIO4 输出 50 Hz PWM，返回静止位并等待配置的回位时间后关闭 PWM。本玩偶保留装壳测试后的大幅度：`REST_NS` 为 1.50 ms，`RAISED_NS` 为 2.20 ms；实际角度取决于舵机和机械安装。其他装配应先固定机身、从小幅行程验证，再调整该常量。舵机用外置 5 V，电源负端与板共地。
- `sound` 接受 `name: "chime"` 与 0 至 1 的 `volume`，默认 0.2。音符为 523、659 和 784 Hz，总长 0.9 秒。I²S 的 BCLK、LRCLK、DIN 分别接 GPIO25、19、21，功放用共地外置 5 V。
- `POST /audio` 接受 16 kHz、16 bit、小端双声道原始 PCM，最长 10 秒。请求头为 `X-StudyMate-Token`、`X-Action-ID`、`X-Expires-Ms` 和标准 `Content-Length`。网络和 I²S 分块处理，`written_bytes` 记录实际写入的 PCM 字节数。声音和动作期间仍处理 SCD4x 测量与 HTTP 读数。
- `GET /action/<id>` 返回 `accepted`、`done`、`busy`、`expired` 或 `error`。忙时不排队。当前开机最近 32 个已结束的 ID 和正在执行的 ID 会去重，GET 读取结果不需要令牌。动作 POST 的业务结果使用 HTTP 200，协议错误使用 HTTP 400。
- `/status` 附带 `last_action` 和 `actuators`。动作回执的 `completed_ms` 是板端开机后的毫秒数，`reason` 给出错误码。初始化状态表示板端驱动已启动。

## 主板 OLED 表情

板端现支持原有六种表情及 `supportive`、`surprised`、`thinking`、`relaxed`、`reminder`、`standby` 六种独立效果。仅播放表情时使用 `expression` 与 `hold_s`；动画过程中环境采样和 HTTP 继续运行。`reminder` 和 `standby` 为普通显示／控制表情，不作为 `source: "perception"` 的常驻 AI 背景租约请求。

感知桥接的显示请求需在 `params` 中设置 `source: "perception"`，每个新的有效请求续租 15 秒。显示优先级为提醒／监听、AI 表情、环境页面。动画完成后保留表情，租约过期后恢复环境页；提醒或监听结束时，仍有效的 AI 表情会恢复。感知请求遇到高优先级显示会返回 `busy`、原因 `display_priority`，同时缓存最新表情并续租。相同动作 ID 重试不续租。传感器采样和 HTTP 数据接口持续运行。`GET /status` 的 `display_owner` 表示当前显示方，`perception_display_active` 表示 AI 租约是否仍有效。

从仓库根目录部署。沿用上文设置的 `MAIN_USB`，并先备份主板现有文件。表情使用 [MicroPython RoboEyes（GPL‑3.0）](https://github.com/mchobby/micropython-roboeyes/tree/f3e609f8a1f5dcb8d2b4c86860246edf795edb39) 和 [FBGFX 的 `fbutil.py`](https://github.com/mchobby/esp8266-upy/blob/503a3502515821e9531d8ae05dbe752b339c22a1/FBGFX/lib/fbutil.py)。

```sh
mkdir -p data/local/roboeyes-upstream
curl -fsSLo data/local/roboeyes-upstream/roboeyes.py https://raw.githubusercontent.com/mchobby/micropython-roboeyes/f3e609f8a1f5dcb8d2b4c86860246edf795edb39/lib/roboeyes.py
curl -fsSLo data/local/roboeyes-upstream/fbutil.py https://raw.githubusercontent.com/mchobby/esp8266-upy/503a3502515821e9531d8ae05dbe752b339c22a1/FBGFX/lib/fbutil.py
uvx mpremote connect "$MAIN_USB" fs cp data/local/roboeyes-upstream/roboeyes.py data/local/roboeyes-upstream/fbutil.py firmware/main/oled_eyes.py firmware/main/actuators.py :/ + reset
```

恢复备份中的 `actuators.py` 并重启可回到升级前的屏幕行为。未安装表情依赖时，文字显示仍可用，表情请求返回 `expression_unavailable`。
