# StudyMate

StudyMate 是 Columbia EECS 4764 的 AIoT 项目，用本机感知和桌面设备判断学习状态，在合适时机给出休息、收尾或通风建议。

```mermaid
flowchart LR
  Local["本机摄像头与键鼠活动"] -->|画面与空闲时长| Perception["本机感知"]
  Camera["摄像头板"] -->|可选视频| Perception
  Camera -->|麦克风 PCM| Agent["Agent 服务<br/>决策、记忆、对话、语音"]
  Perception -->|状态快照| Agent
  Main["主板"] -->|CO₂、温湿度、动作回执| Agent
  Agent -->|屏幕、舵机、提示音与语音| Main
  Agent -->|API、事件流、实时预览| Panel["开发面板"]
  Panel -->|登记、会话控制、反馈、对话| Agent
  Agent -->|音频或文字、必要的对话与工具结果| Cloud["OpenAI"]
  Cloud -->|转写与语音回复| Agent
```

## 目录

| 目录 | 内容 |
| --- | --- |
| `src/studymate/agent/` | Agent 服务、规则和模型接入、会话记录、对话及语音。 |
| `perception/` | 本机相机、身份登记、状态识别、校准与预览。 |
| `firmware/main/` | 主板 MicroPython 固件，采集环境读数并执行桌面动作。 |
| `firmware/camera/` | 摄像头板 Arduino 固件，提供视频预览和麦克风收音。 |
| `web/` | React、TypeScript 和 Vite 开发面板。 |
| `models/decision/` | XGBoost MVP 模型与模型卡。 |
| `experiments/` | 决策模型路线比较、训练及评估记录。 |
| `data/` | 入库内容为课程合成情景卡、固定划分和生成说明。 |
| `docs/` | 接口契约、设计、部署说明和验收记录。 |

## 快速开始

在包含 `web/` 面板源码的仓库根目录运行下列命令。

### 不接硬件

准备 uv 和 Node.js 20+。面板由服务直接托管，个人状态和环境读数为内置模拟数据，对话使用离线假模型。

```sh
npm --prefix web ci && npm --prefix web run build && uv run --locked sm --db data/local/demo.sqlite3 serve --fake
```

打开 [开发面板](http://127.0.0.1:8710/)。

### 接真实硬件演示

1. 准备 uv、Node.js 20+ 和 FFmpeg。macOS 上的 XGBoost 需要 `brew install libomp`。在个人 shell 配置中导出 `OPENAI_API_KEY`，启动服务的终端会继承它。 [语音模型与缓存](docs/voice.md)
2. 按[硬件清单与逐引脚接线表](docs/hardware.md)接好外设，将已烧录的主板和摄像头板连到与电脑相同的 Wi-Fi。用 USB 接入两板并运行 `uv run --locked sm devices find`，登记设备地址并配置动作和收音的鉴权令牌。[固件部署](firmware/README.md)
3. 构建面板 `npm --prefix web ci && npm --prefix web run build`，下载感知模型 `uv run --locked --extra perception python -m perception.download_models`。需要语音时，按语音文档准备 Silero、Parakeet 和固定播报缓存。 [感知与校准](docs/perception.md) · [语音准备](docs/voice.md)

```sh
uv run --locked --extra model --extra perception --extra voice sm serve --service-config examples/mvp-service.toml --mode live
```

首次访问摄像头时，macOS 会向启动服务的终端应用申请权限。打开 [开发面板](http://127.0.0.1:8710/) 后，完成登记，再决定是否使用语音。

1. 在「监控」页确认相机画面中是本人，然后点「登记本人」。每次感知进程重启后都需要重新登记。
2. 需要语音时，在「设备」页核对收音和对话已就绪，再打开对话抽屉使用「按住说话」。示例配置已开启播报和自由对话。

## 功能

| 功能 | 实现 |
| --- | --- |
| 粗粒度状态识别 | 结合本机摄像头和键鼠空闲时间识别学习、停顿与离座。完成个人校准后使用完整分类器。 |
| XGBoost MVP 模型（基于 v2 情景数据） | 结合会话、环境和历史信号给出提醒建议。在 v2 同分布情景测试集上的准确率为 99.70%。 [模型选型](docs/model-selection.md) |
| 主板动作 | OLED 显示、舵机举手和提示音。 |
| 提醒语音与回应 | 主板播放语音提醒，摄像头板采集回答，本机将回答分类为接受或暂缓。 |
| OpenAI 实时语音对话 | 在面板按住说话，由主板播放回复。 |
| 记忆与画像 | 保存结构化会话与段后小结，将有依据的个人画像用于后续会话。 |
| 开发面板 | 查看设备、感知和决策，管理会话并提交反馈。 |
| 两块板的固件 | 主板读取环境传感器和执行动作，摄像头板提供视频和麦克风接口。 [固件文档](firmware/README.md) |

## 隐私

画面在内存分析和本机预览，登记特征在感知进程内存保留。录音只在内存处理。学习事件、会话记录、画像、对话转写和已播放的回复可写入本机 SQLite。

OpenAI 自由语音在默认 `audio` 模式发送采集到的对话音频。`text` 模式发送本机 Parakeet 转写，服务还可能发送有限的近期对话及请求的工具结果。固定语音首次建缓存会发送要朗读的固定文字。摄像头画面和提醒回应都在本机处理。文字对话及段后整理可将必要的文字上下文交给配置的模型处理。

OpenAI 密钥放个人 shell 配置。板端地址和鉴权令牌只放本机忽略的 `data/local/devices.toml`，板端 Wi-Fi 设置按固件文档保存在私有配置。

## 开发

```sh
uv run --locked pytest -q
uv run --locked --extra model --extra perception --extra voice pytest -q
npm --prefix web ci && npm --prefix web test
```

第一条是默认依赖环境，第二条涵盖模型、感知与语音扩展。前端测试需要 `web/` 面板源码。服务调试、Vite 热更新、训练和导出见 [开发文档](docs/development.md)。

[服务契约](docs/dashboard-service-contract.md) · [测试与验证](docs/testing.md) · [固件部署](firmware/README.md) · [基线采集](docs/baseline-collection.md) · [模型选型](docs/model-selection.md)

## 项目背景

相同的键鼠空闲时长可能对应纸笔学习或离座。项目结合个人状态、环境读数和会话记录，为桌面学习提供提醒和反馈。 [设计与评估](docs/agent-mvp-design.md#评估方法)
