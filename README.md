# StudyMate

StudyMate 是 Columbia EECS 4764 的桌面学习助理。本机感知和决策服务结合学习状态、会话记录与环境读数，在适当的停顿提供短休、通风或收尾建议。

```mermaid
flowchart LR
  Webcam["本机摄像头与键鼠活动"] --> Perception["本机感知"]
  Camera["XIAO ESP32-S3 Sense"] -->|MJPEG| Relay["本机共享视频转发"]
  Relay --> Perception
  Relay --> Panel["开发面板"]
  Camera -->|麦克风 PCM| Service["本机服务"]
  Perception -->|状态快照| Service
  Main["Feather ESP32 V2"] -->|环境读数、加速度、拍打| Service
  Service -->|OLED、舵机、提示音、语音| Main
  Service <-->|API 与实时事件| Panel
  Service <-->|会话、反馈、画像与适配器| DB["本机 SQLite"]
```

## 功能

| 功能 | 实现 |
| --- | --- |
| 桌面设备 | Feather 主板连接 SCD4x、ADXL345、OLED、舵机和扬声器。XIAO 摄像头板提供视频和麦克风输入。 |
| 感知与视频 | 本机摄像头与键鼠空闲信号提供学习状态。开发面板与感知可共享 XIAO 的一路视频转发。本人登记持久化，服务重启后自动加载。 |
| 交互模式 | 单次拍打开始或结束连续对话，双次拍打切换模式。专注模式的自动提醒只使用 OLED 文字和表情，陪伴模式按配置使用 OLED、舵机、提示音与语音。 |
| 本机连续语音 | Silero 分段、Parakeet 识别、Ollama 处理对话。本地句向量与 Ollama 识别英文指令，可开始、暂停或继续学习、切换模式及查询会话统计。 |
| 本机决策与记忆 | XGBoost 底座结合硬规则生成建议。段后整理使用有效反馈拟合个人适配器，通过历史回放检查后热更新。结构化会话、文字小结与有依据的画像保存在本机。 |
| 开发面板与录屏视图 | 开发面板显示感知、设备、三轴加速度、决策、实时回执、会话和画像，支持手动触发设备动作及选择声线。独立的 `/#/record` 提供全屏演示视图。 |
| 演示参数 | 演示配置缩短建议间隔和离座计时，降低生成小结的时长门槛。演示会话和决策带有专用标记，个人画像和适配器训练排除演示数据。 |

## 快速开始

准备 uv 和 Node.js 20+，在仓库根目录运行一条命令启动带合成信号的离线演示。

```sh
npm --prefix web ci && npm --prefix web run build && uv run --locked sm --db data/local/demo.sqlite3 serve --fake
```

打开 [开发面板](http://127.0.0.1:8710/) 或 [录屏视图](http://127.0.0.1:8710/#/record)。

### 接入硬件

环境与学习节奏模块的显示优先级、跨电脑状态转发、实板联调和数据采集见 [反馈联调说明](docs/feedback-integration.md)。

1. 按接线表部署主板和摄像头板固件，并将电脑和两块板接入同一网络。用 USB 连接两块板，运行 `uv run --locked sm devices find` 完成设备登记及鉴权配置。 [硬件接线](docs/hardware.md) · [固件部署](firmware/README.md)
2. 安装 FFmpeg。macOS 上使用 XGBoost 时安装 `libomp`。运行 `npm --prefix web ci && npm --prefix web run build` 构建面板，再运行 `uv run --locked --extra perception python -m perception.download_models` 准备感知模型。 [感知与登记](docs/perception.md)
3. 按语音文档安装本机识别模型、Ollama 与语音合成后端，然后构建固定播报。将示例配置复制到本机，设置声线并使用同一份配置构建播报和启动服务。该配置使用摄像头板麦克风和本机语音引擎。 [语音配置](docs/voice.md)

```sh
uv run --locked --extra model --extra perception --extra voice sm serve --service-config data/local/voice-service.toml --mode live
```

在开发面板的「视频和感知」区块确认画面并点击「登记本人」，在页面顶部的「连接和设备」区块核对麦克风与板端输出状态。要开启连续语音对话，从顶栏打开「对话」，切换到「连续对话」并开启「对话模式」，也可单次拍打。短时演示可用 `examples/demo-service.toml` 创建本机配置。

## 评估

- XGBoost 底座在 vignettes-v2 的 2,000 张同分布合成情景卡上取得 99.70% 准确率，误打扰率为 0.44%。 [模型评估](docs/model-selection.md)
- 在八个种子的合成用户模拟中，适配器使用前十段会话学习，在第十一段将四类非对照用户的平均误打扰率由 7.99% 降至 3.51%，动作一致率由 79.33% 升至 82.06%。 [实验设计](data/personas-v1/EXPERIMENT.md) · [结果和学习曲线](data/personas-v1/RESULTS.md)

## 数据与隐私

摄像头画面、人脸裁剪和语音录音在内存中处理。本人登记只保存特征向量与登记元数据，文件权限为 `0600`。学习事件、会话记录、画像、适配器、对话转写和已播放的回复可写入本机 SQLite。选择可选的云端语音配置时，转写或音频与必要的对话上下文按配置发送到语音服务。 [语音配置](docs/voice.md)

会后小结、画像提议和文字对话将所需的会话记录及上下文交给当前使用的文字模型后端，其中 `codex_cli` 经 Codex CLI 将这些输入发送给云端模型，`fake` 在本机运行且不外发这些数据。

## 开发与部署

| 目录 | 内容 |
| --- | --- |
| `src/studymate/agent/` | 本机服务、决策、会话、记忆与语音 |
| `perception/` | 本机感知、身份登记、校准与预览 |
| `firmware/` | 主板 MicroPython 固件与摄像头板 Arduino 固件 |
| `web/` | React、TypeScript 和 Vite 开发面板 |
| `data/`、`experiments/` | 合成数据、实验设计与评估 |

[服务与开发](docs/development.md) · [服务契约](docs/dashboard-service-contract.md) · [测试](docs/testing.md) · [基线采集](docs/baseline-collection.md)
