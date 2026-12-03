# 服务、模型和开发面板

## 启动服务和对话

```sh
uv sync
uv run sm serve
uv run sm chat
```

服务只监听 `127.0.0.1:8710`，使用本地 SQLite 和 WAL。通过 `--port` 或服务配置文件的 `port` 修改端口，`sm chat` 使用同一端口。默认是 `baseline`，记录影子决策。使用 `sm serve --mode live` 时，SSE 决策事件的 `emitted` 字段标记正式输出。单独运行的 `sm run` 仍按原来的方式使用数据库。运行服务时请通过 HTTP 管理该数据库。

文字对话和段后整理经独立的文字模型后端执行。`sm serve --fake` 可强制离线。在 `sm chat` 回复期间按 Ctrl+C 可取消本轮。

默认使用内置模拟个人状态和环境信号。要切换到外部输入，在独立的 `service.toml` 中设置以下配置，并用 `sm serve --service-config service.toml` 启动。已有的决策配置仍通过全局 `--config` 传入。

```toml
personal_source = "http"
environment_source = "http"
# 读取个人状态快照文件时，改用 personal_source = "file"
# perception_file = "data/local/perception.json"
```

`/health` 和 `/state` 提供各插槽的来源及数据来源标签。决策、会话和小结带有 `contains_simulated_data`。画像校验拒绝模拟依据。服务配置也支持 `model`（省略时采用对话后端默认值）、`reasoning_effort`（默认 `low`）、`model_timeout_seconds`（120）、`retained_turns`（12）、`max_tool_rounds`（6）、`consolidation_min_minutes`（5）和 `timezone`。启动会话省略目标时使用 `default_goal_minutes`（默认 45），会话记录标记 `goal_source: "default"`。

快循环使用 XGBoost MVP 模型，依赖或模型不可用时使用规则评分。健康检查的 `decision_backend`、`decision_model_version` 和 `decision_fallback_reason` 显示实际后端。决策记录保存规则命中、输入顺序和向量，模型调用时还保存五类概率和旧规则对照。历史接受率默认按是否达到目标（`history_context_fields = ["at_goal"]`）分组。 [XGBoost MVP 模型卡](../models/decision/xgboost-mvp-card.json)

```sh
uv run --locked --extra model sm model train
uv run --locked --extra model sm --db data/local/model-replay.sqlite3 replay data/local/demo.jsonl --decision-model
```

`sm model train` 的 `--version` 默认值为 `mvp`，决定输出模型与模型卡的文件名及卡片版本。可用 `--version mvp.2 --output data/local/decision` 单独保存实验模型。服务默认仍加载 `mvp`。

| 操作 | 本机接口 |
| --- | --- |
| 提交单条或批量事件 | `POST /events`、`POST /events/batch`（`{"events":[...]}`） |
| 管理会话 | `POST /sessions/start`（可带 `goal_minutes`、`note` 和 `data_origin`），以及同路径的 `pause`、`resume`、`break`、`stop` 操作 |
| 反馈和自评 | `POST /feedback`、`POST /probes/{id}/answer` |
| 查看运行状态 | `GET /state`、`GET /decisions`、`GET /health` |
| 订阅或续接事件 | `GET /events/stream`（支持 `Last-Event-ID` 或 `after`） |
| 对话 | `POST /chat`（`{"message":"…"}`），`GET /chat/history?after=0`，`POST /chat/turns/{id}/cancel` |
| 查看与维护画像 | `GET /profile`、`GET /profile/versions/{version}`、`POST /profile/proposals`、`PATCH /profile/{id}`（`{"text":"…"}`）、`DELETE /profile/{id}` |
| 查看或删除会话记录 | `GET /records?day=YYYY-MM-DD`、`GET /records/{id}`、`DELETE /sessions/{id}` |

开发面板可查询原始输入和环境历史、已保存的决策反馈、画像版本和探针文案。SSE 默认每空闲 15 秒发一条心跳，可通过 `stream_heartbeat_seconds` 调整。服务从 `GET /dashboard/config` 返回可选的 `video_preview_url`，并在 `web/dist` 存在时从根路径提供面板。 [开发面板接口与返回示例](dashboard-service-contract.md)

`SessionRecord` 是每次学习的标准记录格式，包含起止时间和时区、学习与休息的时间构成、稳定状态、环境读数、建议及回应、探针自评、画像提议结果、版本和数据质量。稳定状态占比使用有效学习时长 `time.state_denominator_ms`，来源在线比例使用整段会话时长 `quality.online_denominator_ms`。有效学习满 5 分钟的会话默认生成小结。日期查询按会话的开始日期和所记录的时区归档。 [模拟会话 JSON 样例](../examples/simulated-session-record.json)

```sh
uv run sm export --day YYYY-MM-DD -o records.json
uv run sm export --session-id SESSION_ID
uv run sm recompute SESSION_ID
uv run sm rebuild-profile
```

`sm recompute` 从保存的输入及决策等记录重算结构化数据，并复用已有小结。`sm rebuild-profile` 从剩余依据重建画像。

## 启动开发面板

开发面板是 `web/` 下的单页网页（React、TypeScript、Vite），用于查看服务的实时状态、决策流、会话记录和画像，也可以直接对话。需要 Node.js 20+，依赖只装在 `web/node_modules`。

日常运行使用 [快速开始](../README.md#快速开始) 中的构建和启动命令。服务启动时将 `web/dist` 挂载在根路径。

修改前端且需要热更新时，在运行服务的同时启动 Vite。它默认把 API 代理到服务的回环地址，可通过 `STUDYMATE_SERVICE` 覆盖。Vite 开发页面默认监听 5173。

```sh
npm --prefix web ci
STUDYMATE_SERVICE=http://127.0.0.1:8710 npm --prefix web run dev
npm --prefix web test
```

- 基线模式下建议只记为影子决策，「待回应的建议」为空。验证「现在可以」「再等等」时用 `uv run sm serve --fake --mode live` 启动，开始一段设了目标分钟数的会话，等稳定状态进入停顿。
- 视频预览默认关闭。在服务配置中设置 `video_preview_url = "http://127.0.0.1:端口/路径"`，面板会用 `img` 标签直接显示该 MJPEG 地址，`GET /dashboard/config` 返回这个配置。加载失败后每 5 秒自动重试。页面不保存、截图或上传画面。
- 页面首次连接事件流用 `after=latest`，打开前已有的决策、状态、对话、待答探针和待回应建议从各自的查询接口读取；断线后按收到的最后序号续接。曲线的历史读数来自 `GET /events/environment`。
- 打开对话后对话栏停靠在右侧，主内容区变窄；放不下三栏时「视频和感知」收成摘要。对话栏宽度可拖动，记在浏览器里。
- 全屏演示视图位于 `/#/record`。它显示与服务同步的学习、环境、提醒、对话和段后信息。
