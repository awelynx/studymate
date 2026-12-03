# 基线数据采集与回放

## 开始采集

为每位参与者单独保存一个 SQLite 文件。在仓库根目录用 Python 3.12 的 uv 环境执行，在两个终端设置相同的 `STUDYMATE_DB`。下文用 `participant-01` 作为参与者编号。

```sh
uv sync --locked
export STUDYMATE_DB="$PWD/data/local/participant-01.sqlite3"
mkdir -p data/local
uv run sm session start --goal 45 --note '复习习题第三问'
uv run sm run --mode baseline --perception-file data/local/perception.json --input data/local/environment.jsonl
```

`--note` 可省略。小目标只写入本地 SQLite。把 `--perception-file` 指向 感知进程每次覆写的当前快照 JSON，把 `--input` 指向 环境采集器追加事件的 JSONL。默认每秒读取和评估，可用 `--poll-seconds` 调整。快照按 `source` 和 `timestamp` 去重，读取到半截或无效文件时这一轮会跳过。按 Ctrl+C 结束 `run` 时会打印无效读取次数和本次新增快照中的未映射标签。

此处的 `sm run` 在基线影子模式评分，结果存入 `decisions`。到达目标时仍在投入、离座或状态未知会记一条 `deferred`。实际通过打分和限流的影子建议单独累加到 `sessions.shadow_suggestions`。

## 提示前自评

每段安排两次随机探针，时点落在目标时长的 20%–80%，两次至少间隔八分钟。目标窗口容纳不了两次时，只安排能满足间隔的探针。提前结束或采集程序离线时，错过的探针会在库中标记。

1. 「刚才在做或想什么？」依次选择在学习（含纸笔或思考）、想无关的事、被外界分心、在休息或离座、不确定。
2. 「精力怎么样？」依次选择足、低。
3. 「刚才适合被提醒吗？」依次选择适合、不适合、说不清。

按顺序输入三个选项编号，例如 `1 skip 3` 表示「在学习」、跳过精力、「说不清」。每题可输入 `skip`，也可只输入一个 `skip` 跳过整次自评。自评保存到 `probes`，供跨会话评估与个人适配。

## 控制会话和补录反馈

在第二个终端执行会话命令。暂停会冻结学习计时，继续后接着计时。`break` 可开始或结束休息。稳定离座满两分钟也会自动按离座开始时间记为休息。结束休息后连续学习计时从零开始。`stop` 结束本段会话，采集程序保留运行，可继续接下一段。最后一段结束后，确认 `sessions` 已记录结束时间，再在采集终端按 Ctrl+C。

```sh
export STUDYMATE_DB="$PWD/data/local/participant-01.sqlite3"
uv run sm session pause
uv run sm session resume
uv run sm session break
uv run sm session resume
uv run sm session stop
```

可从第二个终端回答终端仍在等待的自评，省略某项即跳过该题。也可单独提交状态纠错。

```sh
uv run sm feedback probe PROBE_ID --activity studying --suitable unclear
uv run sm feedback probe PROBE_ID --skip
uv run sm feedback state engaged
```

## 信号接口与采集核对

- 感知快照需要带时区的 ISO 8601 `timestamp`，原始字段完整保存在 `events.payload` 的 `snapshot` 对象里。输入本身也可按行追加至 `--input` JSONL，按 `source=studymate_perception` 和 `activity` 字段识别。`PersonSignal` 也支持 JSONL 输入。 [感知快照](../examples/camera-board-perception-snapshot.json) · [PersonSignal 示例](../examples/camera-board-person-signal.json)
- 环境采集器将读数追加到 `environment.jsonl`。有效读数应提供 CO₂、摄氏温度、相对湿度。预热或不可用时可把读数设为 `null`。示例中的 ID 和时间可使用占位值。 [EnvReading 示例](../examples/environment-board-env-reading.json)
- 每个事件写成一行 UTF-8 JSON，以换行结尾。每次采样使用唯一的 `event_id` 和实际采样的 Unix 毫秒时间戳。真实信号设为 `data_origin=real`，模拟信号设为 `data_origin=simulated`。保留事件文件以便核查断线或进程重启。Python 采集器也可调用 `from studymate.agent import ingest` 后执行 `ingest(event)`，返回值表示记录是否首次写入。
- 快照在线、决策就绪且状态切换完成时，默认直接采用上游稳定状态及其时长。离线或未就绪时状态记为未知。旧 `PersonSignal` 的投入和停顿切换仍需要两条一致的新鲜信号。个人信号 20 秒后过期。环境传感器预热或不可用时，系统沿用 120 秒内最近的有效读数。
- 事件的原采样时间为 `ts_ms`，SQLite 中的 `received_ms` 记录首次接收时间。较晚送达的事件从下一可处理时刻纳入实时评估，已有决策保留当时的条件。离线回放使用原事件时间和虚拟接收时间。
- 建议、探针与会话记录保存在本地。会话命令立即写入 `events`，`run` 在下一轮更新 `sessions` 等表。可用下列命令核对，基线的 `outputs` 应为空。

```sh
sqlite3 "$STUDYMATE_DB" 'SELECT phase, data_origin, started_ms, ended_ms, shadow_suggestions FROM sessions;'
sqlite3 "$STUDYMATE_DB" 'SELECT type, data_origin, COUNT(*) FROM events GROUP BY 1, 2;'
sqlite3 "$STUDYMATE_DB" 'SELECT status, activity, energy, suitability FROM probes ORDER BY scheduled_ms;'
sqlite3 "$STUDYMATE_DB" 'SELECT action, variant, score, reason FROM decisions ORDER BY ts_ms;'
sqlite3 "$STUDYMATE_DB" 'SELECT COUNT(*) FROM outputs;'
```

## 感知标签映射

`uv run sm labels` 用当前配置查看仍未映射的 `activity` 及去重后的计数。默认感知表将 `screen_study` 和 `paper_study` 映射为 `engaged`，并识别 `pause`、`away`、`unknown`。其他活动记为未知并计入未映射统计。感知表与旧 `PersonSignal` 的 `[labels]` 各自配置，均可通过全局 `--config` 或 `STUDYMATE_CONFIG` 覆盖。 [默认配置](../src/studymate/agent/default.toml)

```toml
[perception_sources.studymate_perception]
bypass_stabilization = true

[perception_sources.studymate_perception.labels]
screen_study = "engaged"
paper_study = "engaged"
pause = "pause"
away = "away"
unknown = "unknown"
```

标签映射可选 `engaged`、`pause`、`away`、`unknown`。配置中的感知标签表会替换默认表。关闭 `bypass_stabilization` 可让该来源按本地稳定规则处理。

## 模拟与回放

模拟文件中的时间戳固定，用于离线回放。用独立数据库检查停顿、离座、断流和 CO₂ 上升场景。

```sh
mkdir -p data/local
uv run sm simulate -o data/local/demo.jsonl
uv run sm --db data/local/demo.sqlite3 replay data/local/demo.jsonl
sqlite3 data/local/demo.sqlite3 'SELECT action, variant, score, reason FROM decisions ORDER BY ts_ms;'
```

## 设计和离线数据

- [个人 Agent MVP 设计](agent-mvp-design.md)说明输入、决策和评估方法。
- [vignettes-v1 模型评估](../experiments/route-compare/REPORT.md)、[vignettes-v2 模型评估](../experiments/route-compare-v2/REPORT.md)和[模型选型](model-selection.md)记录离线比较。
- [第一版情景卡](../data/vignettes-v1/README.md)和[第二版固定划分](../data/vignettes-v2/README.md)是决策模型评估使用的合成数据。真实采集保存在本机私有数据目录。
