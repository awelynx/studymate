# 硬件清单、接线与设备接入

## 硬件清单

| 硬件 | 数量 | 用途与状态 |
| --- | --- | --- |
| Adafruit Feather ESP32 V2 | 1 | 主板，采集环境数据，驱动屏幕、舵机和扬声器 |
| OLED FeatherWing 128×32 | 1 | 显示环境读数与提醒，A/B/C 键预留 |
| SCD4x 转接板 | 1 | 测 CO₂、温度和相对湿度。采购单标 SCD40，实物子型号待确认 |
| Miuzei MS18 9 g 微型舵机 | 1 只接入 | 驱动玩偶举手，空载测试通过 |
| MAX98357A I²S 功放 + 4 Ω 喇叭 | 各 1 | 播放提示音和语音，试播通过 |
| Seeed XIAO ESP32-S3 Sense | 1 套 | 扩展板自带 OV3660 摄像头、PDM 麦克风和 microSD 卡槽 |
| 面包板、杜邦线、USB 数据线、外置稳压 5 V 电源 | 按台架布置 | 分线、两块板供电与调试、舵机和功放供电 |
| 独立软掌开关 | 预留 1 个输入 | 反馈入口，接线和验证待做 |

## 逐引脚接线

| 模块 | 模块端或线色 | 接到 | 备注 |
| --- | --- | --- | --- |
| OLED、SCD4x | 两块模块的 `SCL` | Feather `SCL` / GPIO20 | 并接，共用 100 kHz I²C |
| OLED、SCD4x | 两块模块的 `SDA` | Feather `SDA` / GPIO22 | OLED `0x3C`，SCD4x `0x62` |
| OLED、SCD4x | OLED `3V`、SCD4x `VDD` | Feather `3V` | 当前实测转接板用 3.3 V |
| OLED、SCD4x | 两块模块的 `GND` | Feather `GND` | 两块模块与主板共地 |
| MS18 舵机 | 橙黄 `Signal` | Feather `A5` / GPIO4 | 50 Hz PWM |
| MS18 舵机 | 红 `V+`、深棕 `GND` | 外置 5 V 正极、电源负极 | 电源负极连 Feather `GND` |
| MAX98357A | 蓝 `BCL` / `BCLK` | Feather `A1` / GPIO25 | 位时钟 |
| MAX98357A | 绿 `LRC` / `LRCLK` | Feather `MO` / GPIO19 | 左右声道时钟 |
| MAX98357A | 黄 `DIN` | Feather `MI` / GPIO21 | 当前固件将 GPIO21 配置为数据输出 |
| MAX98357A | 红 `V` / `VIN`、黑 `G` / `GND` | 外置 5 V 正极、电源负极 | 电源负极连 Feather `GND` |
| 喇叭 | 两根扬声器线 | 功放 `SPK+`、`SPK−` | 两根线都接功放输出，均保持浮地 |
| XIAO 摄像头和麦克风 | Sense 扩展板连接器 | XIAO 板对板连接器 | 扩展板内部走线。PDM 时钟 GPIO42、数据 GPIO41 |
| OLED A/B/C 键 | `A`、`B`、`C` | Feather GPIO15、32、14 | 四线接法只连接显示。按键预留 |
| 独立软掌开关 | 开关两端 | Feather `D33` / GPIO33 与 `GND` | 预留，内部上拉，按下为低电平 |

两块板各自用 USB 供电。舵机和功放用外置稳压 5 V，外置电源与 Feather 共地，正极分开。换线前先断开 USB 和外置电源。Feather 已用 6 个信号 GPIO，加上预留的三个 OLED 按键和一个软掌输入，总计 10 个。课程 ADXL345 的旧接法占用 GPIO19、21、33，接回前需重新分配。[固件部署与主板动作](../firmware/README.md#主板动作) · [XIAO 摄像头和麦克风](../firmware/camera/README.md#http-与-usb)

## 设备联网、发现与鉴权

主板 `main` 对应 Adafruit Feather ESP32 V2，负责 CO₂、温度、湿度和板上 OLED。摄像头板 `camera` 对应 Seeed XIAO ESP32-S3 Sense，按需提供 MJPEG 和经令牌鉴权的麦克风 PCM。[固件备份和部署步骤](../firmware/README.md)

两块板与 Mac 接入同一 Wi‑Fi。示例配置用 `environment_source = "device"` 开启板端轮询，服务默认使用两块板的 mDNS 主机名。部署后用 USB 连接两块板，等板子联网后运行：

```sh
uv run sm devices find
```

`sm devices find` 把当前板端地址写入被 Git 忽略的 `data/local/devices.toml`，并重启通过 REPL 查询的 MicroPython 板以恢复开机程序。Arduino 摄像头板通过 USB CDC 查询，运行时无需重启。显式配置 `main_url`、`camera_url` 时优先使用显式值。仅显式设置 `camera_url` 可单独轮询摄像头板。设备和信号可在 `GET /dashboard/devices` 查看，板子掉线时环境视为缺失，恢复联网后继续采集。Agent 服务仍只监听回环地址。 [设备接口契约](dashboard-service-contract.md#设备和信号)

动作和麦克风令牌也通过 `sm devices find` 配置。首次运行会生成令牌，通过 USB 同步给发现的主板、Arduino 摄像头板，并写入本机私有配置。正式模式 `sm serve --mode live` 可按决策发送主板动作。开发面板的手动测试也可在 baseline 模式使用。语音默认关闭，用 `voice_enabled = true` 开启。下例替换短休息动作组，其他组沿用默认映射。

```toml
voice_enabled = false

[action_map.short_rest]
display = { lines = ["Short break?", "2-5 min"], hold_s = 20 }
gesture = { name = "raise_hand", hold_s = 3 }
sound = { name = "chime", volume = 0.02 }
voice = "Would you like a short break?"
```

[动作接口契约](dashboard-service-contract.md#动作与回执) · [固件接线与部署](../firmware/README.md#主板动作)

## 仅核对设备连接

启动时加 `--no-perception` 可以保留设备轮询并关闭托管感知。个人状态在无来源时为 unknown。通过开发面板「设备」页或 `GET /dashboard/devices` 核对在线状态、固件版本和动作就绪情况。板上动作的协议、回执、接线、备份和回滚见 [板端固件文档](../firmware/README.md)。
