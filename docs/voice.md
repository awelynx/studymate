# 语音播报、麦克风和对话

## 固定播报与收音

安装 FFmpeg。示例配置使用本机对话和 VoiceStudio。先把示例配置复制到 `data/local/voice-service.toml`，再在 VoiceStudio 保存所需声线，将本机配置的 `voice_name` 设为该名称。用同一份配置构建固定播报和启动服务。

```sh
mkdir -p data/local
cp -n examples/mvp-service.toml data/local/voice-service.toml
```

编辑 `voice_name` 后运行。

```sh
uv run --locked sm voice build --provider voicestudio --service-config data/local/voice-service.toml
```

固定语音缓存分开存于 Git 忽略的 `data/local/voice/`，按引擎和声线分目录。修改文案或声线后重跑构建，未变化的句子复用缓存。运行时可通过 [声线接口](dashboard-service-contract.md#声线和试听) 选择 VoiceStudio 保存的声线或已安装的 Kokoro 英文声线。选择保存于当前服务数据库，启动时优先于文件中的默认值。

选用 OpenAI 时，在构建与服务的终端环境中设定 `OPENAI_API_KEY`，并用 `sm voice build --provider openai` 构建固定播报。该可选引擎把固定文案发送给配置的实时模型朗读。默认 `voice_realtime_voice = "marin"`，其他预设有 `cedar`、`alloy`、`ash`、`ballad`、`coral`、`echo`、`sage`、`shimmer`、`verse`。 [可选 OpenAI Realtime 配置的声线](https://developers.openai.com/api/docs/guides/realtime-conversations#voice-options)

`voice_enabled` 默认关闭，用它控制播报。`voice_volume` 默认 `0.6`，`chime_volume` 默认 `0.2`，范围均为 0 到 1。映射表中单独指定的提示音 `volume` 优先于全局值。收音需要可选依赖组 `voice`。`voice_input` 默认 `"none"`，可选 `"board"` 或 `"mac"`。使用摄像头板时，先部署 Arduino 固件，通过 USB 运行 `sm devices find` 下发与主板相同的动作令牌。

提醒回应、自动接话和自检共用 sherpa-onnx 的 Silero VAD。模型只需下载一次，官方文件为 643,854 字节。`voice_vad_model` 可以指向已有的本机副本。 [sherpa-onnx 官方 VAD 示例](https://github.com/k2-fsa/sherpa-onnx/blob/master/python-api-examples/vad-with-non-streaming-asr.py)

```sh
mkdir -p data/local/voice/models
curl --fail --location https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx \
  --output data/local/voice/models/silero_vad.onnx
```

```sh
uv run --locked --extra model --extra perception --extra voice sm serve --mode live --service-config data/local/voice-service.toml
```

示例配置已打开播报和摄像头板收音。正式模式下配置的麦克风保持连接，服务在内存中保留最近约 600 毫秒给开窗前的环境判断。板载输入忙或离线时当次收音失败。提醒后的英文回应、本机对话和提醒自检需要本机 Hugging Face 缓存中的 `csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8` 模型，服务不会自动下载。若选择 Mac 收音，麦克风授权属于启动 `sm serve` 的终端或宿主应用，可在「系统设置 → 隐私与安全性 → 麦克风」里查看。提醒后的回应始终在本机识别，录音只在内存里处理。 [语音事件和健康状态](dashboard-service-contract.md#语音播报与回应)

在主板在线、当前麦克风和识别器已就绪且没有进行中会话时，可以手动运行声学链路自检。先用 `sm voice build --provider voicestudio` 准备自检测试音。**自检会让主板喇叭实际播放两句测试语音**，默认音量为 `0.15`。

```sh
uv run --locked sm voice selftest --service-config data/local/voice-service.toml --volume 0.15
```

自检只报告意图是否正确、词数、说话时长、播放回执后的耗时以及音量指标，不写反馈或转写。

自由语音对话和固定播报分别由 `voice_llm` 和 `voice_provider` 控制。

- **可选 OpenAI 配置** `voice_llm = "openai_realtime"`、`voice_provider = "openai"`。`voice_realtime_input` 默认 `"audio"`，把问句音频发送给 OpenAI。选择 `"text"` 时，由本机 Parakeet 把问句转成文字后发送。这两种模式均使用实时接口生成 `marin` 语音，最近最多六条本地对话消息和按需工具结果也会发送。录音不落盘，转写和已播放的回复保存在本机对话记录。
- **本机方案** `voice_llm = "ollama"`、`voice_provider = "voicestudio"`。运行 `ollama pull qwen3.5:9b`，安装 VoiceStudio 并保存声线，再运行 `sm voice build --provider voicestudio --service-config data/local/voice-service.toml`。默认模型 `qwen3.5:9b`，回环地址 `http://127.0.0.1:11434`。动态回复使用本机配置的 `voice_name` 和 `voice_dialogue_steps`（默认 8），固定句使用 `voice_steps`（默认 16）。VoiceStudio 后端由服务隔离启动并在退出时关闭。

在面板上按住说话，也可以在终端启动录音。

```sh
uv run --locked sm voice talk --service-config data/local/voice-service.toml
```

终端命令启动录音后按 Enter 结束，也可分开调用 `sm voice start` 和 `sm voice stop`。对话在基线与正式模式均可开启。 [语音对话契约](dashboard-service-contract.md#自由语音对话)

## 配置

| 配置项 | 示例值 |
| --- | --- |
| `voice_input` | `"board"` |
| `voice_llm` | `"ollama"` |
| `voice_realtime_input` | `"audio"` |
| `voice_wake` | `"none"` |
| `voice_conversation_engine` | `"local"`（可切换为 `"openai_realtime"`） |
| `voice_intent_model_dir` | `data/local/voice/models/all-MiniLM-L6-v2` |
| `voice_intent_threshold` | `0.72`（相似度下限） |
| `voice_intent_margin` | `0.12`（与第二候选意图的相似度差下限） |
| `voice_conversation_history_max_chars` | `8000`（本地引擎发送的近期完整轮次正文上限） |
| `voice_conversation_voicestudio_steps` | 本机连续语音合成步数。省略时使用 `voice_dialogue_steps` |
| `voice_conversation_first_sentence_words` | 本地回复首句的词数上限，默认 15 |
| `voice_conversation_idle_s` | `60`（无语音自动结束，秒） |
| `voice_conversation_max_s` | `600`（单次对话上限，秒） |
| `voice_conversation_echo_guard_ms` | `400`（扬声器播放后的收音保护，毫秒） |
| `voice_conversation_preroll_ms` | `600`（本地连续对话在语音触发前保留的音频，毫秒） |
| `voice_conversation_vad_silence_ms` | `700`（本地连续对话的 Silero 端点静音，毫秒） |
| `voice_conversation_tail_ms` | `200`（本地连续对话在端点后送给识别器的额外音频，毫秒） |

连续语音对话默认使用本机 Silero、Parakeet、`voice_llm_model` 和 VoiceStudio，使用配置的 `voice_name` 和 `voice_dialogue_steps`。`voice_provider = "kokoro"` 可切换至本机 Kokoro。本机 Ollama 模型需支持工具调用。可选 OpenAI Realtime 配置使用 `voice_realtime_model` 与 `voice_realtime_voice`。接口和状态见 [连续语音对话契约](dashboard-service-contract.md#连续语音对话)。

可选的 `voice_voicestudio_words_per_second` 按英语词数为 VoiceStudio 估算目标时长，限制在 1 至 8 秒。它用于本地动态回复和离线播报缓存。省略时由 VoiceStudio 决定时长。修改该值后用同一份服务配置重新运行 `sm voice build --provider voicestudio`。

### 主板语音效果

`voice_effect_preset` 默认为 `"off"`。启用后，语音在送给主板前于本机逐句处理，提示音和自检用语音保持原样。处理结果不写入固定播报缓存。

| 预设 | 升高半音 | 共振峰频率倍率 |
| --- | ---: | ---: |
| `light` | 2 | 1.04 |
| `medium` | 4 | 1.08 |
| `strong` | 6 | 1.12 |

启用预设后，`voice_effect_pitch_semitones` 和 `voice_effect_formant_ratio` 可覆盖表中数值。`voice_effect_speed` 默认 `1.0`，可设到 `1.15`。效果随 `voice` 依赖组安装。无可测基频的片段沿用原声。 [Praat 处理参数](https://praat.org/manual/Sound__Change_gender___.html)

## 英文语音意图模型

使用 all-MiniLM-L6-v2 的 384 维句向量在 CPU 上比较英文示例，模型约 23 MB，分词器约 0.47 MB。低置信度由 `voice_llm_url` 上的本机 Ollama 判定。示例与模板随 Python 包安装。可用以下命令安装 Apple Silicon 模型。Intel/AMD CPU 可将下载文件替换为 `model_quint8_avx2.onnx`。 [上游模型与 ONNX 版本](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/tree/main/onnx)

```sh
uv sync --locked --extra voice
mkdir -p data/local/voice/models/all-MiniLM-L6-v2
curl -fL https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/main/onnx/model_qint8_arm64.onnx \
  -o data/local/voice/models/all-MiniLM-L6-v2/model.onnx
curl -fL https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/main/tokenizer.json \
  -o data/local/voice/models/all-MiniLM-L6-v2/tokenizer.json
uv run --locked --extra voice python scripts/evaluate_voice_intents.py
```

英文评估集在 `tests/data/voice-intent-holdout.json`。评估输出区分直接分类和 Ollama 判定耗时，并分别报告指令准确率与闲聊误触发率。

## 安装 Kokoro-82M

`voice_provider = "kokoro"` 使用 Kokoro v1.0 的 `af_heart` 美式英语女声。该声线在上游英美语音列表中评为 A，适合英文短句与数字读报。`voice` 扩展提供 `sherpa-onnx` 和 eSpeak 音素转换。逐句生成的 PCM 在内存中转换成主板所需的 16 kHz 双声道格式。准备模型和固定播报可运行以下命令。 [上游声线表](https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md)

```sh
uv sync --locked --extra voice
mkdir -p data/local/voice/models
curl -fL https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/kokoro-multi-lang-v1_0.tar.bz2 \
  -o data/local/voice/models/kokoro-multi-lang-v1_0.tar.bz2
tar -xjf data/local/voice/models/kokoro-multi-lang-v1_0.tar.bz2 -C data/local/voice/models
uv run --locked --extra voice sm voice build --provider kokoro --service-config data/local/voice-service.toml
```

压缩包约 350 MB，解压后的 `model.onnx` 约 326 MB。运行时同时读取 `voices.bin`、`tokens.txt` 和 `lexicon-us-en.txt`。`voice_kokoro_model_dir` 默认是 `data/local/voice/models/kokoro-multi-lang-v1_0`，可配置为解压目录。解压后可清理压缩包。 [sherpa-onnx 模型说明](https://k2-fsa.github.io/sherpa/onnx/tts/pretrained_models/kokoro.html)

## 新环境的识别模型缓存

Parakeet 从标准 Hugging Face 缓存加载。可用 Hugging Face CLI 下载四个模型文件。

```sh
uvx --from huggingface-hub hf download csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8 \
  --include encoder.int8.onnx --include decoder.int8.onnx --include joiner.int8.onnx --include tokens.txt
```

Silero 默认阈值为 0.25，最短语音为 32 ms，最短静音为 480 ms。模型放在本机缓存目录，可用 `voice_vad_model` 覆盖。检测和状态字段见 [语音接口契约](dashboard-service-contract.md#语音播报与回应)。
