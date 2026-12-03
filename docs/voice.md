# 语音播报、麦克风和对话

## 固定播报与收音

安装 FFmpeg。示例配置使用 OpenAI 实时对话和 `marin` 声线。把 `OPENAI_API_KEY` 设在启动构建命令和服务的终端环境中，例如从个人 shell 配置导出。构建固定播报后，主板运行时可直接播放缓存。

```sh
uv run --locked sm voice build --provider openai --service-config examples/mvp-service.toml
```

两套固定语音缓存分开存于 Git 忽略的 `data/local/voice/`，各自按声线分目录。修改文案或声线后重跑构建，未变化的句子复用缓存。OpenAI 构建把固定文案发给 `gpt-realtime-2.1-mini` 朗读。默认 `voice_realtime_voice = "marin"`，另一个官方推荐预设为 `cedar`。其他预设有 `alloy`、`ash`、`ballad`、`coral`、`echo`、`sage`、`shimmer`、`verse`。 [OpenAI Realtime 声线](https://developers.openai.com/api/docs/guides/realtime-conversations#voice-options) · [官方合成迁移说明](https://developers.openai.com/api/docs/deprecations)

`voice_enabled` 默认关闭，用它控制播报。`voice_volume` 默认 `0.6`，`chime_volume` 默认 `0.2`，范围均为 0 到 1。映射表中单独指定的提示音 `volume` 优先于全局值。收音需要可选依赖组 `voice`。`voice_input` 默认 `"none"`，可选 `"board"` 或 `"mac"`。使用摄像头板时，先部署 Arduino 固件，通过 USB 运行 `sm devices find` 下发与主板相同的动作令牌。

提醒回应、自动接话和自检共用 sherpa-onnx 的 Silero VAD。模型只需下载一次，官方文件为 643,854 字节。`voice_vad_model` 可以指向已有的本机副本。 [sherpa-onnx 官方 VAD 示例](https://github.com/k2-fsa/sherpa-onnx/blob/master/python-api-examples/vad-with-non-streaming-asr.py)

```sh
mkdir -p data/local/voice/models
curl --fail --location https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx \
  --output data/local/voice/models/silero_vad.onnx
```

```sh
uv run --locked --extra model --extra perception --extra voice sm serve --mode live --service-config examples/mvp-service.toml
```

示例配置已打开播报和摄像头板收音。正式模式下配置的麦克风保持连接，服务在内存中保留最近约 600 毫秒给开窗前的环境判断。板载输入忙或离线时当次收音失败。提醒后的英文回应、本机对话和提醒自检需要本机 Hugging Face 缓存中的 `csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8` 模型，服务不会自动下载。若选择 Mac 收音，麦克风授权属于启动 `sm serve` 的终端或宿主应用，可在「系统设置 → 隐私与安全性 → 麦克风」里查看。提醒后的回应始终在本机识别，录音只在内存里处理。 [语音事件和健康状态](dashboard-service-contract.md#语音播报与回应)

在主板在线、当前麦克风和识别器已就绪且没有进行中会话时，可以手动运行声学链路自检。先用 `sm voice build --provider voicestudio` 准备 Demo Voice 测试音。**自检会让主板喇叭实际播放两句测试语音**，默认音量为 `0.15`。

```sh
uv run --locked sm voice selftest --service-config examples/mvp-service.toml --volume 0.15
```

自检只报告意图是否正确、词数、说话时长、播放回执后的耗时以及音量指标，不写反馈或转写。

自由语音对话和固定播报分别由 `voice_llm` 和 `voice_provider` 控制。

- **OpenAI 方案** `voice_llm = "openai_realtime"`、`voice_provider = "openai"`。`voice_realtime_input` 默认 `"audio"`，把问句音频发送给 OpenAI。选择 `"text"` 时，由本机 Parakeet 把问句转成文字后发送。这两种模式均使用实时接口生成 `marin` 语音，最近最多六条本地对话消息和按需工具结果也会发送。录音不落盘，转写和已播放的回复保存在本机对话记录。每日云端额度按服务时区重置，达到上限后暂停当天的新对话。
- **本机方案** `voice_llm = "ollama"`、`voice_provider = "voicestudio"`。运行 `ollama pull qwen3.5:9b`，安装 VoiceStudio 并保存声线，再运行 `sm voice build --provider voicestudio --service-config examples/mvp-service.toml`。默认模型 `qwen3.5:9b`，回环地址 `http://127.0.0.1:11434`。动态回复使用 `voice_name`（默认「雷塞」）和 `voice_dialogue_steps`（默认 8），固定句使用 `voice_steps`（默认 16）。VoiceStudio 后端由服务隔离启动并在退出时关闭。

在面板上按住说话，也可以在终端启动录音。

```sh
uv run --locked sm voice talk --service-config examples/mvp-service.toml
```

终端命令启动录音后按 Enter 结束，也可分开调用 `sm voice start` 和 `sm voice stop`。对话在基线与正式模式均可开启。 [语音对话契约](dashboard-service-contract.md#自由语音对话)

## 配置

| 配置项 | 示例值 |
| --- | --- |
| `voice_input` | `"board"` |
| `voice_llm` | `"openai_realtime"` |
| `voice_realtime_input` | `"audio"` |
| `voice_wake` | `"none"` |

## 新环境的识别模型缓存

Parakeet 从标准 Hugging Face 缓存加载。可用 Hugging Face CLI 下载四个模型文件。

```sh
uvx --from huggingface-hub hf download csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8 \
  --include encoder.int8.onnx --include decoder.int8.onnx --include joiner.int8.onnx --include tokens.txt
```

Silero 默认阈值为 0.25，最短语音为 32 ms，最短静音为 480 ms。模型放在本机缓存目录，可用 `voice_vad_model` 覆盖。检测和状态字段见 [语音接口契约](dashboard-service-contract.md#语音播报与回应)。
