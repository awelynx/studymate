# 开发面板服务契约

示例使用合成数据。部分响应省略不相关的字段，长 ID 已缩短。

## 状态和来源

`GET /state` 与 SSE 的 `state` 事件共用结构。会话开始时间在顶层 `started_ms`，空闲时为 `null`。最新个人信号是感知快照时，`state.perception` 保存其原字段，离线收尾快照也保留。个人信号来自 `PersonSignal` 或尚未收到信号时，`state.perception` 为 `null`。

```json
{
  "started_ms": 1796163706115,
  "state": {
    "perception": {
      "raw_activity": "pause",
      "activity": "pause",
      "target_status": "verified",
      "reason": "synthetic_fixture",
      "facial_expression": "neutral",
      "online": true,
      "timestamp": "2026-12-01T22:21:47.469064+00:00",
      "state_duration_seconds": 30
    }
  }
}
```

`GET /health` 的 `sources[来源名]` 提供 `slot`、`source_type` 和 `data_origin`。`slot` 为 `personal` 或 `environment`，`source_type` 为 `http`、`file` 或 `simulated`。无插槽的命令、未记录接入方式的旧数据及还没有可确认来源的数据，对应字段为 `null`。个人信号和环境读数的有效期在顶层，单位为秒，直接读取生效中的配置。顶层 `now_ms` 为服务当前 Unix 毫秒。`seq` 是服务 SSE 最后分配的序号，`latest_event_seq` 为同值的兼容字段。空日志的序号为 `0`，删除历史事件后仍保留游标。

`GET /health` 的 `config_profile` 为 `standard` 或 `demo`。面板在 `demo` 时显眼标记「演示参数」，使用 `config_differences` 展示数值。标准模式的 `config_differences` 是空数组。示例演示配置得到以下差异，`key` 使用配置文件的点分节名。

```json
{
  "config_profile": "demo",
  "config_differences": [
    {"key":"agent.policy.cooldown_seconds","standard":300,"demo":60},
    {"key":"agent.policy.max_suggestions","standard":3,"demo":6},
    {"key":"agent.policy.repeated_rejection_cooldown_seconds","standard":900,"demo":180},
    {"key":"agent.policy.spacing_seconds","standard":600,"demo":120},
    {"key":"agent.probes.count","standard":2,"demo":0},
    {"key":"agent.state.auto_away_rest_seconds","standard":120,"demo":30},
    {"key":"consolidation_min_minutes","standard":5,"demo":1}
  ]
}
```

`/decisions`、各决策的详情与 SSE 事件、会话列表、`/records` 的会话记录及小结也返回 `config_profile`。既有会话与决策记录默认 `standard`，旧 SSE 事件缺少该字段时按 `standard` 显示。决策记录使用作出决策时的配置，进行中的会话只要使用过演示配置就保留 `demo` 标记。画像提议引用演示会话、关联输入或对话时返回 `demo_evidence`。个人习惯时长、历史接受率及后续从会话抽取的训练依据均排除演示、模拟及回放会话。

`decision_backend` 是快循环后端，值为 `xgboost` 或 `rules`。`decision_model_version` 返回当前使用的底座 `"mvp"` 或个人版本（如 `"mvp+p4"`），规则后端为 `null`。`decision_fallback_reason` 在模型加载成功时为 `null`，回退规则时会返回原因，例如 `"model_missing"` 或 `"xgboost_unavailable"`。这些字段与对话的 `model_backend` 独立。

`base_retrain_suggested` 默认是 `false`。`base_retrain_reasons` 在连续五次有新增标注的回放里损失未改善时包含 `replay_loss_not_improved`，在连续五次更新后生效的适配参数达到约束上限时包含 `adapter_at_constraint`。两个条件独立，提示出现时由人决定是否重训底座。

`GET /health` 的 `voice` 始终是对象，包括语音关闭、依赖或模型缺失、正在加载的情形。面板可直接读取其内部状态字段。

```json
{
  "signal_seconds": 20,
  "valid_seconds": 120,
  "now_ms": 1796163708900,
  "epoch": "a6512ebd5a0c422f8ea5af54803de411",
  "seq": 1,
  "latest_event_seq": 1,
  "decision_backend": "xgboost",
  "decision_model_version": "mvp",
  "decision_fallback_reason": null,
  "sources": {
    "studymate_perception": {
      "last_received_ms": 1796163707507,
      "invalid_count": 0,
      "slot": "personal",
      "source_type": "http",
      "data_origin": "simulated"
    }
  }
}
```

## 原始输入和环境历史

`GET /events` 支持 `source`、`type`、`since`、`until`、`before`、`before_seq`、`order` 和 `limit`。每页默认 200 条，上限 1000，返回 `events`、`order`、`next_before`、`next_before_seq`。时间为 Unix 毫秒，`since` 和 `until` 都包含边界。已接收、待处理的行带 `applied_ms: null`。原始输入流与 SSE 日志各有独立的序号。

- 按序号翻页用 `order=seq`（默认）。续页把 `next_before_seq` 作为 `before_seq`，保持来源、类型和时间范围过滤。
- 按时间翻页用 `order=time`。未指定 `order` 而使用任一时间条件时，也按时间排序。续页同时传 `before=next_before` 和 `before_seq=next_before_seq`，同一毫秒中的多行不会跳过。单独传 `before` 时使用严格小于该时间。
- 双游标均为 `null` 代表已读到最后一页。建议及其反馈可从决策和 SSE 接口查看。

示例请求 `GET /events?source=fixture_air&type=EnvReading&order=time&limit=1` 返回下列节选。同一毫秒的第 3 条与第 2 条分别通过首屏和续页取得。

```json
{
  "events": [{
    "seq": 3,
    "event_id": "fixture-c",
    "source": "fixture_air",
    "type": "EnvReading",
    "ts_ms": 1796163706059,
    "received_ms": 1796163706068,
    "applied_ms": null,
    "data_origin": "simulated",
    "payload": {"co2_ppm": 800, "temperature_c": 22.5, "humidity_pct": 45, "status": "valid"}
  }],
  "order": "time",
  "next_before": 1796163706059,
  "next_before_seq": 3
}
```

`GET /events/environment?since=1796163706009&until=1796163706059&limit=2` 专查环境读数，按时间倒序，支持同样的时间、来源、翻页和条数限制。示例返回 `events[].seq = [3, 2]`、`order = "time"`、`next_before = 1796163706059` 和 `next_before_seq = 2`。曲线字段从每条记录的 `payload` 读取，横轴取 `ts_ms`。分页请求 `limit=1001` 返回 422。

## 交互模式

`POST /interaction-mode` 接收 `{"interaction_mode":"focus"|"buddy","source":"tap"|"voice"|"panel"}`。省略 `source` 时使用 `panel`。初始模式为 `focus`，保存在服务数据库中。响应包含设置后的 `interaction_mode`、本次请求的 `source`、布尔值 `changed`、当前 `epoch` 和整数 `seq`。相同 `epoch` 和 `seq` 下，切换回执与 `GET /health` 的模式一致。

模式改变时，`changed` 为 `true`，`seq` 为对应 `interaction_mode_changed` 的 SSE 序号。重复设置时，`changed` 为 `false`，`seq` 为处理请求时的全局事件游标，也就是该时刻的 `as_of_seq`。重复设置跳过设备反馈与事件发布。

`GET /health` 用 `interaction_mode` 返回当前交互模式，并用 `interaction_mode_last_change` 返回最近一次实际切换的 `{source, ts_ms, seq}`。两个数值与对应 SSE 信封一致。没有实际切换时该字段为 `null`。`mode` 仍表示 `baseline` 或 `live`。每次切换在全局事件流发布 `interaction_mode_changed`，事件信封的 `data` 为 `{"interaction_mode":"buddy","source":"tap"}`。客户端断线后可按 SSE 序号补读。

`focus` 的自动提醒只发送文字和表情。`buddy` 使用动作组内配置的输出通道，语音遵循服务的播报开关和缓存配置。决策规则、模型和提醒时机沿用现有行为。服务内部调用 `set_interaction_mode(mode, source=...)` 可设置来源，`actions.reminder_plans(group)` 为新提醒解析当前模式下的输出。

单击沿用 `POST /voice/conversation/start` 的可用性检查及 `/stop` 的结束行为。开始时沿用对话提示音，OLED 显示 `listening`，离开监听阶段时清除。不可用时 OLED 显示简短原因。双击切换模式，OLED 同帧显示模式文字和图标 2 秒并播放提示音。切到 `buddy` 时另播报一句缓存的英文模板，使用现有 `sm voice build` 命令更新固定语音缓存。

### 拍打结果 SSE

服务处理主板的去重拍打事件后，在全局 `/events/stream` 发布一次 `tap`。双击时先发布模式切换事件，再发布拍打结果。SSE 信封的 `kind` 固定为 `tap`，`data` 包含下列字段。

| 字段 | 含义 |
| --- | --- |
| `tap_id` | `<boot_id>:<板端序号>`，跨重试保持一致 |
| `kind` | `single` 或 `double` |
| `ts_ms` | 估算的发生时间，Unix 毫秒。取服务的轮询接收时间减去主板应答时的队列年龄，与外层 `ts_ms` 相同 |
| `device_ms` | 事件入队时距主板开机的毫秒数 |
| `effect` | `conversation_start`、`conversation_stop`、`mode_switch` 或 `ignored` |
| `conversation_id` | 单击成功启停对话时提供，与相应 `voice_conversation` 事件中的 ID 一致 |
| `target_mode` | 双击切换成功时提供，值为 `focus` 或 `buddy` |
| `reason` | 仅 `ignored` 时提供。可返回现有对话拒绝码，如 `voice_input_unavailable`、`voice_busy`，以及处理被取消时的 `interrupted` 或异常时的 `conversation_error` |

## 决策和反馈

`GET /decisions`、`GET /decisions/{decision_id}`、SSE `decision` 事件和会话详情使用同一版决策字段。每条记录带 `backend`、`model_version`、`probabilities` 和 `hard_rule`。`interaction_mode` 保存作出决策时的模式，旧记录返回 `null`。后端为 `rules` 时，`model_version` 和 `probabilities` 为 `null`。硬规则阻止推理时保留后端和模型版本，`probabilities` 为 `null`，例如 `hard_rule: "person_stale"`。每条记录的 `actions` 列出同一决策的动作及结果，空时返回数组 `[]`。普通提醒的任一板端动作成功时 `emitted` 为 `true`。收到回执时发布更新的同一决策。

决策记录的 `planned_outputs`、`delivered_outputs` 和 `suppressed_outputs` 汇总该决策关联的动作组。通道列表去重，省略项按 `{kind, reason}` 去重。同一通道可在一组下发、在另一组省略。`actions` 中的每条记录返回它所属组的三项字段。历史记录及未进入动作流程的决策返回空数组。

`base_probabilities` 和 `personalized_probabilities` 是同一输入的两个五动作概率对象。旧的 `probabilities` 字段与个人化后的概率一致。实际动作仍经过硬规则和运行状态限制。推理被硬规则跳过或使用规则后端时，两个概率对象均为 `null`。对未使用适配器的底座推理，两组概率相同。`personalization` 在适配器参与推理时提供 `kind`、活跃情境 `features` 和模型选中动作的 `margin_changes`。线性版本列出每个活跃分箱的分数修正，树版本用 `residual_tree` 给出总修正。

`contributions` 用五个模型动作作为键。每个动作的 `delta_pp` 为数值，等于个人化后概率减底座概率再乘 100，单位为百分点。`corrections` 列出该动作全部非零的 logit 修正，每项包含 `context`、`action` 和 `delta_logit`。线性适配器逐项使用生效分箱的系数，`bias` 代表动作偏置。残差树使用 TreeSHAP，分箱项反映该输入的分箱取值，`tree_bias` 代表树的期望残差。每个动作的这些修正之和等于该动作的个人化 logit 变化（浮点精度内）。示例为一个动作的节选。

```json
{
  "contributions": {
    "ventilate": {
      "delta_pp": -12.0,
      "corrections": [
        {"context": "co2_rising", "action": "ventilate", "delta_logit": -0.42}
      ]
    }
  }
}
```

底座推理的五个 `delta_pp` 均为 0，每个 `corrections` 均为空。未执行模型推理时 `contributions` 为 `null`。旧个人版本的决策详情可用原模型和特征补算，缺少补算条件的旧记录返回 `null`。

### 规则和概率

版本对照使用同一历史输入。推理前命中硬规则时，`left` 和 `right` 的 `base_probabilities`、`personalized_probabilities` 都为 `null`。推理后的运行限制可以改写最终动作、变体或 `rule`，此时模型已计算的两个概率对象仍保留。两侧的最终动作和规则可不同。

| `rule` 值 | 含义 |
|---|---|
| `person_stale` | 个人状态尚未收到或已过期，跳过推理。 |
| `not_in_pause` | 当前未处于停顿，跳过推理。 |
| `rejection_cooldown` | 上次暂缓后仍在冷却期。 |
| `repeated_rejection_cooldown` | 本段至少暂缓两次，仍在延长冷却期。 |
| `pause_too_short` | 目前停顿不足 10 秒，跳过推理。 |
| `suggestion_spacing` | 与上次建议的间隔不足。 |
| `session_limit` | 本段建议已达上限。 |
| `goal_engaged`、`goal_away`、`goal_unknown` | 已达目标，分别在投入、离座或状态未知时暂缓建议，等到停顿。 |
| `same_pause` | 这一停顿已有建议，当前候选被抑制。 |
| `selfcheck_limit` | 本段已经自查一次，当前自查候选被抑制。 |
| `environment_missing` | 设备环境读数缺失，抑制开窗建议。 |
| `conversation_active` | 语音对话进行中，暂缓建议。 |
| `state_engaged`、`state_away`、`state_unknown` | 规则基线或其对照记录在对应的非停顿状态保持静默。 |
| `no_goal` | 规则基线缺少学习时长，保持静默。 |
| `score_below_threshold` | 规则基线分数低于行动阈值。 |
| `null` | 最终决策没有命名规则。 |

### 个人决策模型版本

| 接口 | 响应 |
|---|---|
| `GET /decision-model/versions` | 返回 `current_version`、`current_ordinal`、按 `ordinal` 递增的 `versions` 和最近有新增标注的尝试 `last_update`。规则后端返回空版本列表，其余三项为 `null`。 |
| `POST /decision-model/rollback` | 请求体为 `{"version":"mvp+p2"}`，响应为 `{"current_version":"mvp+p2","ordinal":2}`。选择立即用于之后的决策，下一次有效会话整理照常比较候选。 |
| `GET /decisions/{decision_id}/compare?left=mvp&right=mvp%2Bp4` | 返回 `decision_id` 和两个并列对象 `left`、`right`。每侧包含 `version`、`action`、`variant`、`rule` 和上述两组概率。使用同一历史快照和当时的硬规则，不发出提醒。 |

版本卡片提供 `version`、`ordinal`、`parent_version`、`kind`（`base`、`linear` 或 `tree`）、`created_ms`、`new_labels`、`before`、`after` 和 `changes`。底座的 `ordinal` 为 0，新版本的整数序号单调递增，回滚后已有版本序号保持原值。每条变化含 `context`、`action`、`delta_pp`、`en`、`zh`，按同一情境下新旧动作概率加权均值的绝对差排序，最多三条。`context` 和 `action` 标识情境及动作，`delta_pp` 为百分点。附带的 `zh` 和 `en` 文案用 Unicode 减号 `−`，例如 `CO₂ rising: ventilate −12.0 percentage points.`。`channel_acceptance` 含各输出通道的 `accepted`、`answered` 和 `acceptance_rate`。

SSE `decision_model_changed` 事件的 `data` 为 `{"version":"mvp+p2","ordinal":2,"reason":"update"}`。新适配器通过闸门并启用时，`reason` 为 `update`。成功的面板/API 回滚为 `rollback`，CLI 回滚为 `cli`。CLI 使用相同的回滚端点并在请求体中传 `"source":"cli"`，普通回滚省略 `source` 或传 `"source":"panel"`。

回放数字包括加权 `log_loss`、整数 `false_interruptions`、`agreements`、`labels` 和 `silent_labels`。`last_update.candidates` 以 `linear`、`tree` 为键，每项给出 `metrics` 及未过闸原因 `reasons`。原因取值为 `loss_increased`、`false_interruptions_increased`、`fit_failed`。没有候选过闸时，`previous_version` 和 `current_version` 相同。

未知的决策或模型版本返回 HTTP 404，底座不可用或旧记录缺少重算所需条件时返回 HTTP 409。CLI 回滚使用 `sm model rollback mvp+p2 --port <服务端口>`，与面板调用同一个接口。

### 反馈状态

已回应时 `feedback_answered` 为 `true`，`feedback` 沿用已有的答案字符串，`feedback_ts_ms` 为回复时间。未回应时这三项分别为 `false`、`null`、`null`。提交 `accept` 后，`GET /decisions` 返回如下节选，SSE 以新序号发布同一 `decision_id` 的更新。

```json
{
  "backend": "xgboost",
  "model_version": "mvp",
  "probabilities": {
    "silent": 0.448945,
    "ventilate": 0.012598,
    "short_rest": 0.522323,
    "wrapup": 0.014685,
    "selfcheck": 0.001449
  },
  "hard_rule": null,
  "feedback_answered": true,
  "feedback": "accept",
  "feedback_ts_ms": 1796163708176
}
```

同一次稳定停顿逐秒评估。动作、变体、命中的硬规则或后端任一项变化时，才保存并推送新决策。概率随时间变化不会单独产生一行。一次停顿最多给出一条建议，新停顿会记录自己的首条评估。达到目标且尚未停顿时，每种稳定状态在本次等待停顿期间至多写一条 `deferred`。

## 会话小结与画像提议

`GET /records`、`GET /records/{session_id}` 和 `POST /records/{session_id}/recompute` 返回的 `SessionRecord.summary` 包含中文 `summary` 和 `summary_en`（字符串或 `null`）。SSE 的 `session_record` 事件在 `data.summary` 中返回相同字段。非空的 `summary_en` 为英文小结。旧记录及跳过整理的记录中，`summary_en` 为 `null`。已保存的旧小结保持原文，重算时复用。历史 SSE 事件可能缺少 `summary_en`，按 `null` 处理。

模型在同一次结构化调用中生成中英文小结和画像提议。两种语言均陈述同一段记录中的事实。中文模型小结最多 120 字，模型和模板生成的英文小结最多 30 个词。模型返回的英文超限时保留上限内开头的完整句子。如果首句已超限，沿用模型的中文小结与画像提议，英文小结使用模板。模型失败或小结校验失败时，使用从同一组统计数据生成的双语模板。

`SessionRecord.profile_proposals` 以及 `POST /profile/proposals`、`PATCH /profile/{entry_id}`、`DELETE /profile/{entry_id}` 的响应都使用 `ProposalResult`。`status` 仍为 `accepted` 或 `rejected`。接受的提议使用以下 `action` 值，面板直接使用该字段显示结果。

| `action` | 含义 |
| --- | --- |
| `created` | 创建一条画像。 |
| `updated` | 修改现有条目的正文、分类、依据、样本数、来源或状态。 |
| `unchanged` | 提议通过校验，条目的上述字段和更新时间均保持原值。 |
| `retired` | 将现有条目设为淘汰状态。 |

拒绝的提议保留 `reason`，`action` 为 `null`。旧提议的 `action` 同样为 `null`，面板可显示原有的 `status`。请求中的提议动作仍使用 `add`、`update`、`retire`。

## 画像版本

`GET /profile` 和 `GET /profile/versions/{version}` 返回的画像条目包含中文 `text` 和英文 `text_en`（字符串或 `null`）。英文面板优先显示非空的 `text_en`，否则使用 `text`。旧条目和冻结版本缺少英文时返回 `null`，存储内容保持原样。

`POST /profile/proposals` 的新增或修改提议可传入 `text_en`。模型生成的英文画像正文最多 90 个字符，含空格和标点。超限时从开头保留能放下的完整句子，首句超限时按未提供译文处理。修改时若省略 `text_en` 或传入 `null`，中文原文相同则沿用已有译文，中文原文变化则将 `text_en` 设为 `null`。`PATCH /profile/{entry_id}` 的中文编辑沿用这条规则。淘汰条目时保留原有中英文正文。

`GET /profile/versions` 返回当前版本在首位、其余冻结版本按时间倒序排列的数组。改动后，`GET /health` 的 `profile_version` 指向可通过 `GET /profile/versions/{version}` 读取的未冻结内容。进行中的会话继续用 `GET /state` 的 `profile_version` 和决策快照里的原冻结版本。冻结版的默认 `history_context_fields` 为 `["at_goal"]`。

```json
[
  {"version": "98d6a894…", "session_id": null, "cutoff_ms": 1796163708219, "frozen": false},
  {"version": "598c145f…", "session_id": "7901a764…", "cutoff_ms": 1796163706115, "frozen": true}
]
```

## 探针和心跳

`GET /probes/options` 保留面板的三个选项数组名，另提供 `questions` 和 `option_labels`。文案及选项来自 `probe_options.py`，原 `/openapi.json` 的 `ProbeInput` 枚举仍可读。

```json
{
  "activity": ["studying", "unrelated", "distracted", "resting", "uncertain"],
  "energy": ["good", "low"],
  "suitability": ["yes", "no", "unclear"],
  "questions": [
    {"key": "activity", "title": "刚才在做或想什么？"},
    {"key": "energy", "title": "精力怎么样？"},
    {"key": "suitability", "title": "刚才适合被提醒吗？"}
  ],
  "option_labels": {
    "studying": "在学习（含纸笔或思考）",
    "unrelated": "想无关的事",
    "distracted": "被外界分心",
    "resting": "在休息或离座",
    "uncertain": "不确定",
    "good": "足",
    "low": "低",
    "yes": "适合",
    "no": "不适合",
    "unclear": "说不清"
  }
}
```

`GET /events/stream` 和对话 SSE 默认在空闲 15 秒时发送注释帧，可用 `stream_heartbeat_seconds` 调整。心跳帧为 `: heartbeat\n\n`。

`/health`、设置变更回执（交互模式、声线、变声）和所有 SSE 数据帧都带 `epoch` 和 `seq`。服务每次启动或打开数据库时生成新的 `epoch`。同一世代内，事件按严格递增的 `seq` 发布，重放时沿用原序号。`/health.seq` 与 `latest_event_seq` 相同，`now_ms` 是服务时钟。响应头 `X-StudyMate-Epoch` 在流尚无数据帧时也提供当前世代。

`GET /events/stream?after=latest` 从请求时的最新序号之后推送。恢复连接时，可将快照的 `/health.seq` 和 `/health.epoch` 作为 `after` 和 `epoch`。携带 `Last-Event-ID` 时从该序号之后补发，数值 `after` 和该头同时存在时使用较大的序号。全局和指定聊天轮次的 SSE 均拒绝过期的 `epoch` 参数，返回 HTTP 409，`detail` 为 `{code:"epoch_mismatch", epoch, seq}`。

游标和快照属于各自的 `epoch`。快照中的 `epoch` 与 `seq` 可作为同一世代连接参数。数值 `after` 和 `Last-Event-ID` 也支持省略 `epoch` 的查询。

## 静态面板和视频配置

`GET /dashboard/config` 的 `video_preview_url` 在未配置时为 `null`。同一响应的 `manual_group` 列出默认手动整组的动作顺序，启用语音时在末尾增加 `{"target":"speaker","kind":"voice"}`。

```json
{
  "video_preview_url": "http://127.0.0.1:8765/preview.mjpg",
  "manual_group": [
    {"target": "oled", "kind": "display"},
    {"target": "servo", "kind": "gesture"},
    {"target": "speaker", "kind": "sound"}
  ]
}
```

根路径挂载 `web/dist`，API 路由优先。缺少该目录时 API 仍可用，`GET /` 返回 404。

开启感知预览时，同一端口的 `GET /preview/status` 返回 JSON，例如 `{"running":true,"last_frame_ms":1800000000000,"clients":0}`。帧时间为 Unix 毫秒，首帧之前为 `null`。`clients` 只统计连接到 MJPEG 流的客户端。感知每处理一帧就更新时间，无观看者时依然跳过绘制（无窗口模式）及 JPEG 编码。

感知的本机 HTTP 接口忽略查询串，例如 `GET /preview.mjpg?dashboard_retry=3` 仍连接 MJPEG 流。`GET /preview/status`、`GET /control/sources` 和控制 POST 同样只按路径匹配。回环 Host 及现有同源校验继续适用。

面板使用同源的 `GET /dashboard/preview-status`。Agent 根据 `video_preview_url` 查询同主机同端口的 `/preview/status`，只连接回环地址，`localhost` 使用 `127.0.0.1`。请求超时与结果缓存均为 1 秒，缓存期间仍按当前时间计算 `age_ms`。当帧龄严格超过 `video_preview_stall_seconds`（默认 `3`）时，`stalled` 为 `true`。首帧之前帧时间与帧龄均为 `null`，`stalled` 为 `false`。已配置但不可达、预览已停或响应无效时返回 200，`configured` 为 `true` 且 `reachable` 为 `false`。

未配置

```json
{"configured": false, "reachable": false, "last_frame_ms": null, "age_ms": null, "stalled": false}
```

可达且正常

```json
{"configured": true, "reachable": true, "last_frame_ms": 1800000000000, "age_ms": 500, "stalled": false}
```

可达但停住

```json
{"configured": true, "reachable": true, "last_frame_ms": 1800000000000, "age_ms": 4500, "stalled": true}
```

## 设备页三轴加速度

`GET /dashboard/accelerometer` 读取主板的 `/motion`。有效响应示例为 `{"status":"valid","axes_g":[-0.33,-0.43,-0.91],"device_ms":123000,"ts_ms":1800000000000,"data_origin":"real"}`。三个轴值按模块 X、Y、Z 排列，单位是 g，包含重力。

`device_ms` 是主板读取样本时自本次启动起经过的毫秒数。主板还在 `/motion` 返回 `age_ms`，表示样本在生成响应时已经过了多少毫秒。`ts_ms` 等于服务收到板端响应时的 Unix 毫秒减去 `age_ms`，包含一次从板端到服务的传输延时。该值仅用于显示采样时间，多设备精确对时超出其适用范围。`warming_up` 或 `unavailable` 时，`axes_g`、`device_ms` 和 `ts_ms` 均为 `null`。旧固件的有效轴值仍可使用，缺少的两个时间戳均为 `null`。真实设备的 `data_origin` 为 `real`。

前端在主板在线且加速度计区块位于视口内时约每秒轮询一次，并在浏览器计算合加速度。任一条件失效时停止轮询。实时读数不写入会话记录。

主板的 `GET /taps?after=0` 使用 `X-StudyMate-Token`，无效令牌返回 401。服务每 200 毫秒请求一次。`after` 为上次接收的序号，可附带已知的 `boot_id`。板端返回 `{"boot_id":"0123456789abcdef","board_ms":4300,"events":[{"seq":1,"board_ms":4200,"kind":"double"}]}`。两个 `board_ms` 都是开机后的毫秒数，分别对应应答和事件入队时刻。`kind` 为 `single` 或 `double`。每次开机序号从 1 起，板端保留最近 16 个事件。传入旧 `boot_id` 时返回本次开机的可用事件。读取队列可重复，服务按开机 ID 和序号去重。

## 设备页 XIAO 预览

摄像头板画面默认关闭。开启时页面带 `X-StudyMate-Preview: 1` 请求 `GET /dashboard/camera-preview`。成功接入转发器后收到 HTTP 200 和 `multipart/x-mixed-replace; boundary=frame`，每帧带 `Content-Length`。摄像头板未配置时返回 HTTP 503 和 `{"detail":"camera_unconfigured"}`。浏览器按收到的 JPEG 原始尺寸绘制。固件当前采集 `320 × 240`、最高 `10 FPS`，视频流无声。

面板和选择了摄像头板来源的托管感知共享服务到 XIAO `/stream` 的唯一连接。服务在内存中转发同一份 JPEG，慢客户端可跳过中间帧。最后一个下游离开满 10 秒后，服务断开上游。10 秒内有新下游加入时可沿用现有连接。帧不写入磁盘。

板端单次视频连接最长 300 秒。上游连接失败时，只要还有下游，服务就按 1、2、5、10 秒退避并持续重连，服务在再次收到完整帧后重置退避。固件报告 `cooling` 时按 `Retry-After` 重试，报告 `thermal_hold` 时每 10 秒探测一次，降到固件恢复温度后自动恢复。等待期间保留面板的下游响应，恢复后继续接收帧。

已经打开的上游 MJPEG 流若连续 8 秒未收到首个或下一个完整帧，服务结束该下游响应并报告 `camera_stalled`。面板在 3 秒无新帧时即可显示「无信号」，冷却和过热提示由状态接口提供。

面板通过同源 `GET /dashboard/camera-preview/status` 查询转发状态。查询返回 HTTP 200，带 `Cache-Control: no-store`，并且不会发起取流。

```json
{
  "status": "cooling",
  "remaining_seconds": 24,
  "retrying": true,
  "since_ms": 1800000000000,
  "next_retry_ms": 1800000024000,
  "server_now_ms": 1800000000000,
  "reason": null,
  "error": null
}
```

| `status` | 含义 |
| --- | --- |
| `idle` | 当前没有上游连接，等待下游发起预览。 |
| `connecting` | 正在连接或等待首帧。 |
| `streaming` | 已收到完整帧。 |
| `cooling` | 固件报告冷却中，`remaining_seconds` 为剩余秒数。 |
| `thermal_hold` | 固件报告过热保持。`remaining_seconds` 为固定冷却时间的剩余秒数，归零后仍需等待芯片降温。 |
| `camera_unavailable` | `retrying=true` 表示服务继续重连。只有 `retrying=false` 才视为终止。`reason` 给出原因，例如 `no_subscribers`、`camera_unauthorized`、`camera_unconfigured` 或 `camera_stalled`。兼容字段 `error` 与 `reason` 相同。 |

`reason=no_subscribers` 只表示当前没有下游在看。服务主动断开上游后也可以返回该原因，属于正常的订阅状态。

`since_ms` 是进入当前状态的时间，同一状态的多次重试不会重置它。`next_retry_ms` 是下次计划重连的时间，没有计划或正在发起重连时为 `null`。`server_now_ms` 是生成响应时的服务当前时间。三者均为服务时钟的 Unix 毫秒。`next_retry_ms - server_now_ms` 为生成响应时距下次重试的毫秒数。

`remaining_seconds` 在冷却和过热保持以外的状态为 `null`。流已返回 HTTP 200 时，随后发生的上游故障通过状态接口报告。

状态查询与 MJPEG 流独立，状态查询超时后仍可收到视频帧。

## 视频源切换

设置 Agent 的 `perception_control_port`，与感知的 `--preview-port` 或 `--control-port` 一致。Agent 只向 `127.0.0.1` 发请求。清单查询超时为 2 秒，切换同步等待结果，超时默认 5 秒，可用 `video_source_switch_timeout_seconds` 调整。清单由本机枚举的摄像头和显式配置或启动参数指定的来源组成。`kind` 为 `camera`、`file` 或 `http`（含 HTTPS）。`value` 分别是设备序号、文件路径或脱敏后的主机和路径，可包含端口。

**清单** · `GET /dashboard/video-sources`

```json
{
  "reachable": true,
  "current_id": "camera:0",
  "switching": true,
  "switching_to": "clip",
  "sources": [
    {"id": "camera:0", "kind": "camera", "value": 0, "label": "摄像头 0"},
    {"id": "clip", "kind": "file", "value": "/tmp/demo.avi", "label": "演示回放"},
    {"id": "stream", "kind": "http", "value": "stream.example/live", "label": "演示网络流"}
  ],
  "error": null
}
```

`GET /control/sources` 和 `GET /dashboard/video-sources` 均返回 `switching` 与 `switching_to`。从有效切换请求入队起，到帧线程完成或失败为止，`switching` 为 `true`。同时等待多个请求时，`switching_to` 指向正在执行或最先等待的目标。若排队中的请求超时并取消，会立即从清单状态移除。已经开始的切换在请求超时后仍可能继续，直到帧线程结束。无待处理的切换时，两字段分别为 `false` 和 `null`。

**切换成功** · `POST /dashboard/video-source`，请求体为 `{"id":"clip"}`

```json
{"reachable": true, "ok": true, "current_id": "clip", "error": null}
```

**切换失败** · 新来源打开失败，原来源已恢复

```json
{"reachable": true, "ok": false, "current_id": "clip", "error": "source_open_failed"}
```

**切换超时** · Agent 未等到感知回复

```json
{"reachable": false, "ok": false, "current_id": null, "error": "switch_timeout"}
```

`switch_timeout` 表示切换请求已超时。如果感知先回报超时，`reachable` 为 `true`，`current_id` 为感知当时报告的来源。切换可能在超时后完成，后续清单查询仍可确认结果。

**感知不可达** · 查询清单

```json
{"reachable": false, "current_id": null, "sources": [], "switching": false, "switching_to": null, "error": "perception_unavailable"}
```

未填控制端口时返回 `perception_unconfigured`。不可达时，切换响应也会给出相同的 `error` 和 `reachable: false`，并将 `ok` 置为 `false`。这些状态和已处理的切换错误均用 HTTP 200 返回，请检查 `reachable`、`ok` 和 `error`。无效请求体返回 HTTP 422。其他切换错误包括 `unknown_source`、`source_busy` 和 `source_restore_failed`（旧源也未能重新打开）。

`GET /state` 的 `state.perception` 原样返回 `source_id`、`source_kind`、`calibration_source_mismatch`，文件源另有 `replay: true`。没有来源信息的旧校准返回 `calibration_source_mismatch: null`。摄像头和 HTTP(S) 连续读帧失败满 1 秒时发布 `online: false, reason: "source_unavailable"`，并按 1、2、5 秒的间隔重开，5 秒封顶。这 1 秒内沿用上一份快照，恢复后继续正常发布。配置为片尾停止的回放发布 `online: false, reason: "source_eof"`。

决策及其 SSE 事件、会话记录与小结使用 `contains_replay_data` 标识回放数据，可与 `contains_simulated_data` 同时为真。画像提议引用回放事件、相关会话或相关对话时会被拒绝，返回 `replay_evidence`。

## 服务托管本机感知

服务配置用 `perception_managed = true` 启用。默认来源是 `perception_source = "camera:0"`，也支持现有的文件和 HTTP(S) 来源写法。选择 `device-camera` 或显式配置与 `camera_url` 对应的 `/stream` 地址时，子进程通过服务的回环地址和 `/internal/camera-preview.mjpg` 取流。默认 `perception_port = 8765`，处理后画面的预览和控制都只使用回环地址。托管模式自动设置 `personal_source = "file"`、`perception_file = "data/local/perception-managed.json"`、`video_preview_url` 与 `perception_control_port`。显式冲突的配置会报错。使用 `--no-perception` 时，托管和个人信号均关闭，环境来源继续按配置工作。

`GET /dashboard/perception-status` 返回以下结构。进程号仅用于内部管理。

```json
{
  "managed": true,
  "status": "needs_enrollment",
  "reason": "not_enrolled",
  "calibration": "ready",
  "source_id": "camera:0",
  "started_ms": 1796163707507,
  "server_now_ms": 1796163708900,
  "epoch": "a6512ebd5a0c422f8ea5af54803de411",
  "enrolled": false,
  "enrollment": null,
  "last_enrollment": null,
  "pending_enrollment": null,
  "restarts": 0,
  "last_exit_code": null,
  "hint": "请面对摄像头并在面板登记本人。"
}
```

状态包括 `disabled`、`starting`、`running`、`needs_enrollment`、`camera_denied`、`failed` 和 `stopped`。等待首份快照和快照过期分别用 `awaiting_snapshot` 与 `snapshot_stale`。重启前的快照不会重新成为决策输入。

`server_now_ms` 是生成 GET 响应时服务端的 Unix 毫秒时间。`epoch` 与 `/health` 和 SSE 数据帧的 `epoch` 相同，服务进程重启或重新打开数据库时会变更。

`enrolled` 是当前感知是否已加载本人登记的布尔值。它为 `false` 时，`enrollment` 为 `null`。成功加载或重新登记后，`enrollment` 返回 `{"enrolled_ms": 1796163707507, "sample_count": 1}`。`enrolled_ms` 是当前已加载登记的 Unix 毫秒时间戳，`sample_count` 是该登记的样本数，二者均为整数。

`pending_enrollment` 记录服务正在处理的登记，包含 `enrollment_id` 和 Unix 毫秒整数 `started_ms`。登记已持续 `server_now_ms - started_ms` 毫秒。没有进行中的登记时为 `null`。`last_enrollment` 记录本次服务运行期间最近一个已结束的面板登记请求，包含 `enrollment_id`、`outcome` 和 `at_ms`。

完整重启服务会将两个字段清空为 `null`，即使本机登记已成功加载。`epoch` 变化表示原世代的登记状态已失效。该请求没有终态 SSE。手动重启感知子进程时，服务仍保留最近结果。

`calibration` 为 `ready`、`missing`、`source_mismatch` 或 `fallback`。尚无当前进程的校准信息时为 `null`。预览、来源切换、登记和身份确认在缺校准时仍可用。未启用粗粒度识别或来源为视频文件时，缺校准会返回 `calibration: "missing"`。已登记且有新鲜快照时，状态为 `running`，`reason` 为 `needs_calibration`，快照活动为 `unknown` 且 `decision_ready: false`。`source_mismatch` 通过 `hint` 提示切换来源或重新校准。

实时来源缺校准且启用粗粒度识别时，返回 `calibration: "fallback"`。登记前为 `needs_enrollment`，登记后为 `running`，提示「未做个人校准，当前只按是否在座和键鼠活动判断，分不出看纸和暂停」。服务配置 `perception_uncalibrated_fallback` 默认 `true`，`perception_uncalibrated_idle_seconds` 默认 20 秒。确认本人且键鼠空闲短于阈值时为 `screen_study`，达到阈值时为 `pause`。确认过本人后，画面无人脸和人体、电脑检测为无近期输入的连续 5 秒可判为 `away`。识别结果的快照 `reason` 为 `uncalibrated_fallback`，不确定时仍为 `unknown`，并用 `target_not_verified`、`camera_quality_insufficient` 或 `computer_signal_invalid` 指明原因。

粗粒度识别沿用既有平滑和状态映射。稳定的 `screen_study`、`pause`、`away` 分别映射为 `engaged`、`pause`、`away`。决策 `snapshot.calibration` 保留用于判断的感知快照校准状态。

`/health` 顶层提供 `perception_status` 和 `perception_reason`。状态变化通过 `GET /events/stream` 的 `perception_status` 事件推送，状态字段放在 `data` 中，`epoch` 与 `seq` 在事件顶层。`server_now_ms` 由状态 GET 响应提供。

`POST /dashboard/perception/restart` 清零自动重启计数并重新启动，返回状态结构。子进程意外退出和端口占用均按 1、2、5、5 秒重试。端口占用等待重试时返回 `starting / port_in_use`。60 秒内连续失败 5 次后返回 `failed`，原因为 `restart_limit` 或 `port_in_use`。服务退出会等待感知子进程退出。macOS 摄像头授权处理后可手动重启。

`needs_enrollment` 时预览仍可用。服务托管的感知启动时从 `data/local/perception-enrollment.json` 读取本人登记。文件权限为 `0600`，只含 SFace 特征向量、登记时间 `enrolled_ms`、`sample_count`、`model_name` 和 `model_version`。模型名或版本不匹配时状态为 `needs_enrollment / enrollment_model_mismatch`。文件读取或校验失败时为 `needs_enrollment / enrollment_load_failed`。

面板调用服务的 `POST /dashboard/perception/enroll` 登记或重新登记。感知子进程的 `/control/enroll` 是服务经回环地址访问的内部接口。面板对登记、查询状态和清除操作均使用服务接口。

```json
{"reachable":true,"ok":true,"error":null,"enrollment_id":"fdadeca462884e5387edce07bba91218"}
```

`ok: true` 表示已受理，同一时间只受理一个登记请求。`ok: false` 的 `error` 可以是 `perception_unavailable`、`perception_unconfigured`、`enroll_timeout` 或 `source_busy`。`source_busy` 响应的 `enrollment_id` 指向正在进行的登记。其他响应返回本次请求自己的唯一 `enrollment_id`。

已受理的请求结束时，通过 `GET /events/stream` 发送一次 `enrollment_result`。事件的 `data` 包含 `enrollment_id`、`outcome` 和表示结束时间的 Unix 毫秒整数 `at_ms`。`ok: false` 的请求本身没有终态 SSE，面板可以用 `source_busy` 返回的 ID 关联已在运行的登记。

感知子进程采样上限是 10 秒。服务从受理起等待结果约 12 秒，计入最后一次查询和取消的 I/O 超时，从受理到终态最慢约 14 秒。`GET /dashboard/perception-status` 可按 `last_enrollment.enrollment_id` 确认对应请求的最近结果。接口仅提供最近结果和当前进行中的登记。

| `outcome` | 含义 |
| --- | --- |
| `saved` | 采集到合格样本并写入成功。新登记原子覆盖旧文件，事件额外包含 `enrolled_ms` 和 `sample_count`。 |
| `no_qualified_frames` | 10 秒总采样窗口结束时仍未取得足够的合格样本。已有登记继续有效，部分样本不入档。 |
| `save_failed` | 采样完成后写入失败。首次登记时状态为 `needs_enrollment / enrollment_save_failed`，`enrolled` 为 `false`，`enrollment` 为 `null`。已有旧登记时状态为 `running / enrollment_save_failed`，`enrolled` 为 `true`，并保留旧登记的 `enrollment` 元数据。 |
| `cancelled` | 采样期间清除登记、感知重启或控制连接中断，导致本次请求结束。 |

`DELETE /dashboard/perception/enroll` 和 `sm perception clear` 清除文件及当前进程内的登记，重复调用成功。响应包含 `reachable`、`ok` 和 `error`，`ok: true` 表示已清除。在采样中清除会结束当前请求并产生 `cancelled`。感知快照刷新后状态更新为 `needs_enrollment / not_enrolled`。失败时 `ok: false`，`error` 可以是 `perception_unavailable`、`perception_unconfigured`、`clear_timeout` 或 `enrollment_clear_failed`。

子进程的标准输出和错误写到忽略入库的 `data/local/perception.log`，每个文件最多 1 MiB，含当前文件保留三个。预览图像只在内存中处理。

## 设备和信号

主板 `main` 是 Adafruit Feather ESP32 V2，角色为 `environment`。摄像头板 `camera` 是 Seeed XIAO ESP32-S3 Sense，角色为 `video`。Agent 在 `environment_source = "device"` 时轮询两块板。单独显式设置 `camera_url` 时也可只轮询摄像头板。优先级是服务配置的 URL、USB 查询写入的 `data/local/devices.toml`（设备模式）、默认 `.local` 地址。

主板的 `/reading` 每 5 秒查询，两板的 `/status` 每 10 秒查询，请求上限 2 秒。主板的 `boot_id + seq` 组成唯一读数 ID，采样时间是收到响应时减去 `age_ms`。只有 `valid` 读数进入环境决策。预热、CRC 错误和传感器缺失仍记录原状态。配置了设备的插槽离线时按环境缺失运算。

板端 `/reading` 和 `/status` 可以增加字段，Agent 只解析已知字段。文件回放快照的 `computer_signal_valid` 为 `false`，`recent_input` 和 `idle_seconds` 为 `null`。确认过本人后，连续 5 秒未检测到人脸或人体即可获得回放离座判定。

### GET /dashboard/devices

返回 `{as_of_seq, devices, signals}`。设备 ID 固定为主板 `main`、摄像头板 `camera`、本机 `local`，设备类别分别为 `board`、`board`、`host`。本机的 `model` 为 `"Mac（本机）"`。下面是主板及 CO₂ 行的响应节选。

```json
{
  "as_of_seq": 38,
  "devices": [{
    "device_id": "main",
    "name": "主板",
    "model": "Adafruit Feather ESP32 V2",
    "kind": "board",
    "status": "online",
    "host": "studymate-feather.local",
    "port": 80,
    "last_seen_ms": 1796163707507,
    "offline_since_ms": null,
    "consecutive_failures": 0,
    "attempts": 9,
    "last_error": null,
    "last_error_ms": null,
    "hint": null,
    "firmware_version": "1.0.0",
    "uptime_s": 85,
    "rssi_dbm": -47,
    "free_heap_bytes": 126672,
    "wifi_reconnects": 0,
    "offline_intervals": [{"from_ms": 1796163607507, "to_ms": 1796163619507}]
  }],
  "signals": [{
    "signal_id": "co2_ppm",
    "device_id": "main",
    "name": "CO₂",
    "unit": "ppm",
    "value": 635,
    "summary": null,
    "ts_ms": 1796163704507,
    "status": "valid",
    "data_origin": "real",
    "stale_after_s": 120,
    "placeholder": false,
    "last_value": 635,
    "last_ts_ms": 1796163704507,
    "source": "main"
  }]
}
```

地址分成 `host` 和数值 `port`，路径、用户名、密码及查询串不会出现在设备行。不适用的字段为 `null`。设备的 `status` 取值如下。

- `unconfigured` 表示未启用，配置提示在 `hint`。
- `never_seen` 表示已配置且尚未成功响应。无论失败多少次都保持此状态。`attempts`、`consecutive_failures`、`last_error` 和 `last_error_ms` 继续更新，`offline_since_ms` 为 `null`，也不会产生离线区间。
- `online` 表示已成功连通。主动轮询板的成功请求会清零 `consecutive_failures`，`offline_since_ms` 为 `null`。
- `offline` 表示曾成功响应的板子连续 3 次请求失败，或本机已收到的感知信号中断且无本机模拟输入可用。主板的 `/status` 与 `/reading` 计入同一失败计数。`offline_since_ms` 为转入离线的 Unix 毫秒。

`last_error` 和 `last_error_ms` 保留最近错误及观察时间。常见错误是 `dns_resolution_failed`、`connection_failed`、`request_timeout`、`http_error`、`invalid_response` 或板端错误码。地址不可用时提示用 `sm devices find` 刷新。板端 `boot_id` 和 Agent 观察到的重启时间仍在服务侧用于去重和记录。帧尺寸和帧率通过信号摘要提供。

`offline_intervals` 始终为数组，由持久化状态变化产生。返回与最近 24 小时相交的最近 50 条区间，最新在先，保留原始起止时间。仍在离线的条目是 `{"from_ms":...,"to_ms":null}`，服务重启后仍能查询，重新在线时填上结束时间。

| 信号 ID | 设备 | 单位或摘要 | 过期阈值 |
| --- | --- | --- | --- |
| `co2_ppm`、`temperature_c`、`humidity_pct` | `main` | `ppm`、`°C`、`%RH` | 服务环境有效期 |
| `camera_frame` | `camera` | `{"width":160,"height":120,"fps":3.76}` | 25 秒 |
| `perception_snapshot` | `local` | `{"activity":"pause","state_duration_seconds":12.5}` | 服务个人信号有效期 |
| `oled`、`servo`、`speaker` | `main` | `{"last_kind":"display","last_result":"ok","last_ts_ms":1796163719507}` | `null` |
| `button` | `main` | 占位行 | `null` |

`value` 是数值或 `null`。`summary` 按上表提供视频帧、感知或执行器摘要。未知的尺寸、帧率或活动持续时长为 `null`。采样时间 `ts_ms` 是 Unix 毫秒。设备不在线时，当前观测值和时间为 `null`，上次有效观测位于 `last_value`、`last_ts_ms`。观测类信号状态包括 `valid`、`idle`、`warming_up`、`crc_error`、`sensor_missing`、`stale`、`offline`、`never_seen` 和 `unconfigured`。按键使用 `placeholder: true` 与 `status: "not_connected"`。

OLED、舵机和扬声器的 `placeholder` 为 `false`，`value` 和 `stale_after_s` 为 `null`。主板在线时状态为 `ready`、`busy`、`error` 或 `not_initialized`。主板不在线时状态为 `unavailable`，保留上次动作摘要。

摄像头板的 `/status` 返回 `has_viewer`。有观看者时，或相邻两次轮询间 `frames_sent` 增加时，`camera_frame` 为 `valid`，`ts_ms` 为最近帧的时间，帧龄超过 25 秒变为 `stale`。无人观看时为 `idle`，`ts_ms` 取最近一次成功读到 `camera_ok: true` 的时间。摄像头板开机后由首个观看者触发采集，首次确认前 `camera_ok` 和空闲信号的 `ts_ms` 为 `null`。如果 `camera_ok` 为 `false`，则为 `sensor_missing`。空闲时 `last_ts_ms` 仍保留实际最近一帧的时间。

Arduino 固件的设备行在 `camera` 对象中返回板上 `/status` 的麦克风及保护数据。字段为 `mic_ok`、`mic_has_listener`、`mic_sample_rate`、`audio_bytes_sent`、`audio_port`、`chip_temp_c`、`stream_seconds`、`last_stream_end` 和 `reset_reason`。其他设备以及未报告音频端口的旧版摄像头固件的 `camera` 为 `null`。 [Arduino 固件接口](../firmware/camera/README.md)

已接入信号的 `data_origin` 为 `real`、`simulated` 或 `replay`。`source` 仅在有对应的 `/health.sources` 项时返回该名称。模拟个人状态复用 `local/perception_snapshot`，文件回放感知标为 `replay`。模拟环境的三个读数沿用同名信号 ID，附在 `local`，从而保留 `main` 的真实连接状态。面板用 `device_id + signal_id` 唯一标识信号行。

### SSE 与历史

设备状态变化，或其任一信号收到新读数时，推送 `device_status`。同一设备的常规更新在 5 秒内最多推送一条，节流期间合并更新。主板动作成功、失败或超时时，会立即刷新三个执行器并推送完整主板状态。离线区间按实际状态变化时间记录。事件外层 `seq` 与其他服务事件共用，SSE 的 `id` 等于该序号。`data` 结构如下，其中 `device` 和 `signals` 的行形状和 GET 相同，`signals` 总是带该设备的完整信号列表。

```text
event: device_status
id: 39
data: {"seq":39,"ts_ms":1796163719507,"kind":"device_status","turn_id":null,"data":{"device":{…},"signals":[…]}}
```

`/health.devices` 返回设备 ID 到状态的映射。面板按设备维护序号。事件的 `seq` 大于设备当前序号才应用。GET 的 `as_of_seq` 不小于该设备当前序号才覆盖。旧版 `device_state` 行没有信号快照，升级后会从 SSE 跳过，历史离线区间和已分配的序号仍保留。

`GET /events/environment` 的主板历史不返回落在离线区间内的点。离线区间在历史响应中留空。原始事件仍可从 `GET /events?type=EnvReading` 审计。

`GET /dashboard/video-sources` 在配置了摄像头板时增加 `device-camera`（`kind: "http"`），地址指向服务的回环转发接口。托管感知也会装入该来源，默认源仍是本机摄像头。关闭感知时仍能查看板端状态。

## 动作与回执

`GET /dashboard/actions` 返回 `{as_of_seq, actions, next_cursor}`，按单通道的请求时间或组级记录的发布时间倒序。同一毫秒内组级记录排在单通道记录之前，各自按记录序号倒序。可传 `decision_id` 筛选，并带 `limit` 和前一页的 `next_cursor` 作为 `cursor` 翻页。客户端应原样回传游标，`null` 表示无下一页。

```json
{
  "action_id": "01b7",
  "ts_ms": 1796163719507,
  "target": "oled",
  "kind": "display",
  "trigger": "decision",
  "decision_id": "8f60",
  "group_id": "99ad",
  "request_id": null,
  "result": "ok",
  "error": null,
  "duration_ms": 162,
  "detail": "Short break?\n2-5 min",
  "timeout_ms": 20000,
  "planned_outputs": ["display", "gesture", "sound", "voice"],
  "delivered_outputs": ["display"],
  "suppressed_outputs": [
    {"kind": "gesture", "reason": "interaction_mode_focus"},
    {"kind": "sound", "reason": "interaction_mode_focus"},
    {"kind": "voice", "reason": "interaction_mode_focus"}
  ]
}
```

`target` 对应设备页的 `oled`、`servo`、`speaker`，`kind` 为 `display`、`gesture`、`sound` 或 `voice`。`detail` 是文本，屏幕的两行由换行符分隔。手动触发时 `trigger` 为 `manual`，`decision_id` 为 `null`。`duration_ms` 是从记录请求到记录回执的毫秒数。进行中 `result`、`error` 和 `duration_ms` 均为 `null`。结束时结果为 `ok`、`failed`、`timeout` 或 `skipped`。板端 `busy` 和 `expired` 归入 `failed`。未初始化的输出记为 `skipped / not_initialized`。一项动作失败、超时或跳过后，后续已初始化的输出继续按顺序执行。

`planned_outputs` 记录应用模式和语音开关前配置的通道，取值为 `display`、`gesture`、`sound`、`voice`。文字及表情共用 `display`。`delivered_outputs` 记录服务已发起板端 HTTP POST 的通道，执行结果仍由 `result` 和 `error` 表达。`suppressed_outputs` 记录下发前省略的 `{kind, reason}`，原因包括 `interaction_mode_focus`、`voice_disabled`、`voice_cache_missing`、`not_initialized`、`board_unconfigured`、`board_offline`、下发前的 `timeout` 和 `interrupted`。正在等待下发的通道暂时只出现在计划列表。

每个 `action_id` 有两条 `action_result` SSE。第一条记录请求，`result` 为 `null`。第二条带最终结果。`data` 均为上述动作对象，外层 `seq` 与设备及决策事件共用。面板按 `action_id` 比较序号。仅应用更大的 SSE 序号，GET 的 `as_of_seq` 大于等于已有单条动作序号时才覆盖。

SSE 中的三个输出字段是发布该事件时的动作组快照。动作列表和测试响应读取当前已保存的动作组状态。后续通道可能在较新的动作事件中才出现，面板可用 `group_id` 关联整组进度。升级前的历史记录返回空数组。

整组结束后，如果所有通道均被省略，服务另存一条组级记录并发布 `action_group` SSE，事件 `data` 与动作列表的组级条目一致。该条目包含 `status: "suppressed"`、`group_id`、`published_ms`、`reason`、`decision_id`、`request_id` 和上述三项通道字段。`published_ms` 是记录发布时的 Unix 毫秒，与该事件的 `ts_ms` 相同。`reason` 按计划顺序合并不同的省略原因，用逗号和空格分隔。空配置的动作组记录 `no_planned_outputs`。曾发起板端请求的动作组由已有单通道记录表示。存在单通道回执时，组级条目与这些回执共同保留。面板可按 `status` 和 `group_id` 识别整组。预检拒绝的手动调用沿用原有 HTTP 错误。

`POST /dashboard/actions/test` 接受 `{"target":"oled"}`、`{"target":"servo"}`、`{"target":"speaker"}` 或 `{"target":"all"}`。默认使用短休息提示的内容。传 `{"action":"ventilate"}` 或同时给出 `"target":"all"` 可选择映射表的动作组。受理后返回 HTTP 200 和 `{group_id, actions, min_interval_ms, replayed}`。每条动作保留自己的 `result` 和 `error`，例如显示成功、舵机 `failed / busy`、提示音成功。

单项手动动作可同时传入对应参数。`oled` 接受 `display`（`lines` 最多两行，每行最多 16 个可打印 ASCII 字符，`hold_s` 为 1–60 秒）；`servo` 接受 `gesture`（`name` 为 `raise_hand`，`hold_s` 为 0–10 秒）；`speaker` 接受 `sound`（`name` 为 `chime`，`volume` 为 0–1）。参数与目标不匹配或数值越界时返回 422。`GET /dashboard/config` 的 `manual_actions_configured` 仅表示服务是否持有动作口令。设备在线、输出就绪和板端回执分别由设备状态和动作记录展示。

屏幕表情用 `{"target":"oled","expression":"blink"}`，也支持 `happy`、`tired`、`listening`、`focus` 和 `buddy`。在手动测试接口中，表情与 `display` 文字参数互斥，时长固定为 3 秒。动作记录的 `kind` 为 `display`，`detail` 格式为 `expression:<值>`。服务发送到主板的 `display` 动作可以同时携带 `lines` 与 `expression`。

手动测试可附上 `request_id`，例如 `{"target":"all","request_id":"panel-test_1"}`。它必须是 1–64 个 ASCII 字母、数字、下划线或连字符组成的字符串。服务将原值保存到这组产生的每条动作记录，并通过测试成功响应的 `actions`、`GET /dashboard/actions` 和请求及回执两条 `action_result` 返回。未传时、决策触发时及没有该字段的历史记录返回 `null`。

`request_id` 是手动动作的幂等键。首次通过请求体校验、设备预检和限流时登记，并返回 `replayed: false`。已完成结果的缓存只在本进程内有效，以首次受理起计 60 秒。命中幂等键时返回 `replayed: true`，`group_id`、`actions` 和 `min_interval_ms` 沿用首次结果。同一组仍在执行时，重复请求等待该组完成。重复请求不下发动作、不产生新记录或 SSE，也不受 3 秒限流。首组完成且 60 秒窗口结束后，同一个键可受理为新动作。HTTP 422、409 和 429 拒绝的请求不会登记键或创建动作记录。服务重启后不保证去重。未带 `request_id` 的请求每次独立处理，并返回 `replayed: false`。

整组的设备预检仅在主板未配置、离线或三个输出都未初始化时拒绝，返回 HTTP 409 及 `{"detail":{"code":"board_unconfigured"}}`、`board_offline` 或 `not_initialized` 对应的错误码。单独测试某个输出时，未初始化或忙碌的预检也可返回 409。手动触发最小间隔为 3000 毫秒，触发过密时在下发前返回 HTTP 429 与 `{"detail":{"code":"rate_limited","retry_after_ms":3000}}`，等待时长以实际响应为准。

自动动作只在 live 模式触发。发送顺序为显示、手势、提示音，以及可选的语音。板端相对有效期为 30 秒。`timeout_ms` 是服务从记录请求到必须给出最终结果的最长时间，显示、手势及提示音为 20 秒，语音为 30 秒。单次 HTTP 3 秒无响应也会记为超时。`accepted` 后每 250 ms 查询最终回执。失败的动作不会重发。手动测试可以在 baseline 模式调用。

## 语音播报与回应

语音启用时，动作组的最后一项读取预合成的 16 kHz、16 bit、双声道 PCM。通过声线接口选了本机声线且缓存缺失时，即时合成当前播报。未通过声线接口选择，且预合成缓存缺失时，动作返回 `result: "skipped", error: "voice_cache_missing"`。提示音和播报分别使用 `chime_volume`、`voice_volume`。

### 声线和试听

`GET /voice/voices` 返回 `{"voices":[…]}`。每项有 `provider`、`voice`、`label`、`language`、`available`、`unavailable_reason`。VoiceStudio 读取本机语音库。名称无法唯一寻址时，`voice` 使用 profile 标识。Kokoro 从安装的模型读取美式和英式英语声线。当前配置或本次服务已发现的本机声线即使不可用也会显示。可用项的 `unavailable_reason` 为 `null`。

| `unavailable_reason` | 含义 |
| --- | --- |
| `model_missing` | 本机模型或依赖未安装 |
| `engine_unreachable` | 无法启动或读取本机语音后端 |
| `voice_deleted` | 语音后端在线，当前或曾列出的声线已找不到 |
| `synthesis_failed` | 上次尝试合成失败，可以重新选择或试听 |
| `cloud_engine_disabled` | 连续对话使用本机引擎，或服务缺少 `OPENAI_API_KEY` |

`POST /voice/voice` 接受列表项的 `{provider,voice}`，例如 `{"provider":"voicestudio","voice":"<本机声线标识>"}`。响应包含所选列表项、`epoch` 和 `seq`。变更写入数据库，重启后继续使用。`GET /health` 的 `voice.selection` 返回当前的 `provider` 和 `voice`。实际变更发送 `voice_changed`，SSE 外层的 `epoch` 和 `seq` 与回执一致，`data` 是所选列表项。重复选择返回当前游标。

未安装或无法读取供应方返回 HTTP 409，`detail.code` 为 `voice_provider_unavailable`；声线不存在时为 `unknown_voice`；本机合成失败时为 `voice_unavailable`；云端声线不可选时为 `cloud_engine_disabled`。本机切换应用到后续合成。固定播报缓存按引擎与声线区分，缺失片段会在后台生成，当前提示仍可即时合成。

列表始终显示可选的 OpenAI Realtime 预设，`provider` 为 `openai`。只有 `voice_conversation_engine = "openai_realtime"` 且配置了密钥时才可选。云端选择会保留最近一次本机声线，供本地模板和播报使用。云端切换从下一个 Realtime 会话生效，进行中的会话保持最初绑定的声线。选回本机声线后，新的 Realtime 会话使用配置中的 `voice_realtime_voice`，切换声线不会切换引擎。配置改为本机引擎或移除密钥时，`voice.selection` 仍显示已保存的云端选择，列表会标为不可用，面板可以选择任意可用的本机声线。按住说话的云端声线继续读它自己的配置。

`POST /voice/preview` 接受相同的 `{provider,voice}`。主板以当前 `voice_volume` 播固定短句 “Ready when you are.”；成功响应为 `{provider,voice,action_id,result:"ok"}`，对应的播报也可在动作历史查询。试听独立于选择，适用于关闭自动播报的服务。主板不可用返回 HTTP 409（例如 `board_offline`、`board_unconfigured` 或 `not_initialized`）。如语音链路正在被使用，返回 `voice_busy` 或 `conversation_active`。可选实时配置的试听也可能返回 `cloud_cap_reached`。

### 语音变声

`GET /voice/effect` 返回 `{preset,epoch,seq}`。`POST /voice/effect` 接受 `{"preset":"off"|"light"|"medium"|"strong"}`，返回同形快照。初始使用配置值，之后使用数据库中的选择。实际变更发送 `voice_effect_changed`，`data` 为 `{preset}`。其 SSE 外层的 `epoch` 和 `seq` 与回执一致，重复设置沿用当前游标。缺少启用效果所需的依赖时返回 HTTP 409 和 `voice_effect_unavailable`。

逐句合成在启动该句时固定预设，已经合成或在播放的句子继续使用原预设。Realtime 直接生成的整段音频在发起该次响应时固定预设。提示音与自检参考音频保持原样。

`GET /health` 增加 `voice` 对象。例如：

```json
{
  "playback_enabled": true,
  "cache_ready": true,
  "clips_ready": 8,
  "clips_required": 8,
  "input": "mac",
  "recognition_model_ready": true,
  "microphone_permission": "authorized",
  "input_reason": null
}
```

`input` 是配置的来源（`none`、`mac` 或 `board`）。板载输入由摄像头板 `/status.audio_port` 同主机的 `/audio` 提供，经动作令牌认证，格式为 16 kHz、16 bit、单声道、小端 PCM。`board_mic_connected` 在板载适配器就绪后表示物理连接是否打开，其他来源为 `null`。正式模式下麦克风保持连接。开窗前的 PCM 只保留最近约 600 ms，存放在内存的环形缓冲区。固件的音频连接没有视频连播时长限制。

`microphone_permission` 可以是 `authorized`、`not_determined`、`denied`、`restricted` 或 `unavailable`。板载输入不使用 macOS 权限，返回 `unavailable`。`input_reason` 可以是 `null`、`disabled`、`baseline`、`loading`、`unsupported_platform`、`missing_voice_dependencies`、`silero_model_missing`、`silero_load_failed`、`parakeet_cache_missing`、`parakeet_load_failed`、`microphone_permission_denied`、`microphone_capture_failed`、`recognition_failed`、`board_mic_busy`、`board_mic_offline` 或 `board_mic_unauthorized`。板载输入错误结束当前收音，代码通过 `voice_turn.reason`、`voice_window.error` 或自检结果报告。没有自动切换到 Mac 输入。模型缺失时需准备本机 Silero 模型及 Parakeet 缓存。

正式模式下自动提醒的动作组至少有一项成功时，组结束 300 ms 后打开收音窗口，OLED 第二行显示 `Listening...`。窗口最长 6 秒，检测到说话后按 Silero 的最短静音配置切段并结束。面板先提交该提醒的反馈时立即关闭窗口。面板手动动作测试和基线模式的提醒不打开窗口。识别出接受或暂缓时，使用现有反馈入口更新决策。未匹配时保留待回应状态。没有说话时直接结束。决策列表、详情和 `decision` 事件的 `feedback_source` 取 `null`（未回答）、`panel` 或 `voice`，旧的已回答记录默认 `panel`。

开窗前 300 毫秒内若检测到至少 250 毫秒连续语音，且语音在开窗后继续进行，服务暂按环境声处理。环境声持续到窗口结束且未出现至少 300 毫秒的停顿时，窗口结果为 `ambient`。停顿达到 300 毫秒后，随后的语音进入正常回答流程。环境声不送识别，也不写反馈或播报未听清。其余窗口只接受不超过 8 词、有效说话累计不超过 4 秒的回答。去掉标点后，`yes`、`yeah`、`yep`、`ok`、`okay`、`no` 仅在整句不超过 4 词时匹配为单独关键词。`not now`、`sounds good` 等其他匹配仍受全局词数和时长限制。识别未得到任何词时以 `silence` 结束，`word_count` 为 0，也不播报未听清。识别到词但超限、匹配不到或意图冲突时为 `unknown`。

| 服务配置 | 默认值 | 用途 |
| --- | ---: | --- |
| `voice_ambient_ms` | 300 | 开窗前用于环境判断的回看时长，0 关闭 |
| `voice_ambient_speech_ms` | 250 | 开窗前抵达窗口边界的连续语音时长下限 |
| `voice_vad_model` | `data/local/voice/models/silero_vad.onnx` | 本地 Silero ONNX 文件 |
| `voice_vad_threshold` | 0.25 | Silero 语音概率阈值 |
| `voice_vad_min_speech_ms` | 32 | Silero 最短语音时长 |
| `voice_vad_min_silence_ms` | 480 | Silero 最短静音时长 |
| `voice_board_agc` | `true` | 板载麦克风去直流，按最近约 1 秒的 RMS 将候选语音调至 −20 dBFS，增益上限 30 dB。仅在前级 WebRTC 增益门控标记或能量比噪声底高至少 6 dB 时应用增益。|
| `voice_max_words` | 8 | 回复词数上限 |
| `voice_max_speech_ms` | 4000 | VAD 标记为说话的帧累计时长上限 |
| `voice_single_word_max_words` | 4 | 以上六个单词按独立关键词匹配时的整句词数上限 |

语音反馈保存 `word_count` 和 `speech_ms`。决策列表、详情和 `decision` 事件中对应 `feedback_word_count`、`feedback_speech_ms`。面板反馈及没有这两项数据的旧记录均为 `null`。

`voice_window` SSE 事件使用全局 `seq`，通过 `window_id` 将同一个窗口的事件关联起来。三种阶段的 `data` 示例：

```json
{"phase":"started","window_id":"w-1","decision_id":"…","started_ms":1800000001000}
{"phase":"ended","window_id":"w-1","decision_id":"…","started_ms":1800000001000,"ended_ms":1800000002300,"speech_detected":true,"reason":"answered","word_count":2,"speech_ms":450}
{"phase":"result","window_id":"w-1","decision_id":"…","started_ms":1800000001000,"ended_ms":1800000002300,"speech_detected":true,"intent":"accept","keywords":["okay","sure"],"recognition_ms":52,"word_count":2,"speech_ms":450,"transcript":"Okay, sure."}
```

`ended` 事件的 `reason` 为 `answered`（识别为接受或暂缓）、`unknown`（检测到说话但未匹配到唯一意图）、`silence`（未检测到说话或转写没有词）、`ambient`（环境阶段累计说话达阈值）、`panel`（面板抢先回应）或 `error`（采集或识别失败，或收音流程中断）。`reason` 为 `error` 时还带 `error` 文字，例如 `"Microphone capture failed."`。`ended_ms` 记录实际收音结束时间。需要识别时，识别完成后发送 `ended`，然后发送 `result`。未送识别的窗口 `word_count` 为 `null`。正常关服先结算窗口、发送 `ended`，再关闭订阅。如果进程异常退出，重启时为未结束的窗口补一条 `ended`，原因是 `error`，时长为 `null`。订阅用最后收到的事件序号续接，可重放持久化的结束事件。较早的历史事件可能缺少新增的字段。

`intent` 为 `accept`、`wait` 或 `unknown`。静音、环境已有说话声、面板先反馈或出错时只有开始和结束事件。完整转写只附在给当前在线订阅者的结果事件中，续接补发的事件只有元数据。录音不落盘、不上传，转写不入库。

### 手动语音自检

`sm voice selftest` 向本地 Agent 发送 `POST /voice/selftest`，请求体为 `{"volume":0.15}`。服务须没有进行中的会话或动作、已准备配置的收音来源和识别器并连接已初始化的主板喇叭。先运行 `sm voice build --provider voicestudio` 缓存两条自检测试音。每句先开独立收音窗口完成环境判断，再由主板实际播放测试音。自检不绑定提醒、不写反馈，也不产生 `voice_window` SSE。未满足前置条件时返回 HTTP 409。

响应包含 `passed` 和 `clips`，每条报告 `expected`、`intent`、`passed`、`reason`、`word_count`、`speech_ms`、`after_playback_ms`、`peak_pcm16`、`rms_dbfs`、`snr_db` 和 `error`。耗时从主板播放完成回执算到得出结果。信噪比用环境检查阶段估计底噪，无法估计时为 `null`。响应和终端输出均不包含转写，自检录音仅在内存处理。

### 自由语音对话

`POST /voice/turn/start` 开始按住说话并返回 `{"voice_turn_id":"…"}`，再次调用会打断当前对话。待正在播放的主板片段收到完成回执后才打开麦克风。松开时向 `POST /voice/turn/stop` 发送相同的 `voice_turn_id`，也可省略请求体以停止当前按住说话。按住说话最多 20 秒。回复完成后可自动接话，每个窗口最长 6 秒，沿用环境判断和 700 毫秒静音检测。首轮和接话合计最多四轮。本机模式转写为空时结束当前轮。

`/health.voice.dialogue` 返回 `backend`、`model`、`available`、`reason`、`provider`、`cloud_audio`、`cloud_today_estimated_usd` 和 `cloud_daily_usd_cap`。`backend` 可为 `none`（默认）、`ollama` 或 `openai_realtime`。`provider` 由回答的生成方决定，本机为 `local`，可选的 OpenAI 实时配置为 `openai`。后两个字段在本机模式返回 `null`。

| `provider` | `cloud_audio` | 数据传输 |
| --- | --- | --- |
| `openai` | `true`（`voice_realtime_input = "audio"`，默认） | 可选 OpenAI 配置发送问句音频 |
| `openai` | `false`（`voice_realtime_input = "text"`） | 可选 OpenAI 配置发送本机转写 |
| `local` | `false` | 本机处理 |

开始或停止语音失败时返回 HTTP 409，错误体为 `{"detail":{"code":"no_active_turn"}}`，其中 `code` 取值如下。

| 接口 | `code` | 条件 |
| --- | --- | --- |
| `POST /voice/turn/start` | `voice_dialogue_disabled` | `voice_llm = "none"`，语音对话关闭 |
| `POST /voice/turn/start` | `voice_input_unavailable` | 收音或识别尚未就绪或不可用 |
| `POST /voice/turn/start` | `voicestudio_unavailable` | 合成服务尚未就绪或不可用 |
| `POST /voice/turn/start` | `microphone_permission_denied` | 麦克风权限被拒绝或受限 |
| `POST /voice/turn/start` | `selftest_active` | 语音自检正在运行 |
| `POST /voice/turn/start` | `chat_busy` | 文字对话正在进行 |
| `POST /voice/turn/start` | `openai_key_missing` | 服务进程未收到 `OPENAI_API_KEY` |
| `POST /voice/turn/start` | `openai_model_price_unknown` | 当前模型无法用于语音提交 |
| `POST /voice/turn/start` | `cloud_cap_reached` | 当日云端额度已达上限 |
| `POST /voice/turn/stop` | `no_active_turn` | 没有等待松开的按住说话轮次，或本次指定的编号已失效 |

语音对话在收音、生成、播放及自动接话期间占用对话入口，此时 `POST /chat` 返回 HTTP 409 和 `{"detail":{"code":"voice_busy"}}`。文字对话仍可通过 `POST /chat/turns/{turn_id}/cancel` 取消，语音对话仍可通过新的按住说话请求打断。

`GET /voice/turn` 和 `/health.voice.dialogue.active` 均返回当前轮次的相同快照。空闲时返回 JSON `null`。面板打开或 SSE 重连时可用 `GET /voice/turn` 恢复界面。

```json
{
  "voice_turn_id": "54a7",
  "chain_id": "043f",
  "round": 2,
  "trigger": "followup",
  "phase": "listening",
  "phase_ts_ms": 1796163719507,
  "followup_deadline_ms": 1796163725507
}
```

`phase` 和 `phase_ts_ms` 取当前 `voice_turn_id` 最近一条 `voice_turn` 事件的 `data.phase` 和外层 `ts_ms`。自动接话处于 `listening` 时，`followup_deadline_ms` 为窗口最晚关闭的 Unix 毫秒时间，其余阶段为 `null`。打断时，上一轮的结束事件仍可到达，面板按轮次编号匹配。

`voice_turn` SSE 的 `data` 包括 `voice_turn_id`、`chain_id`、`round`、`trigger`（手动收音为 `ptt`，自动接话为 `followup`）和 `chat_turn_id`。阶段 `phase` 依次使用 `started`、`listening`、`captured`、`transcribed`，生成时还会发送 `filler_started`、`first_sentence`、每句 `synthesized`、`playback_started`。超长句另发 `truncated`。每轮最多合成两句。单句超过 20 词时，先在 20 词内最后一个可用的逗号或从句边界截短。没有可用边界，或合成音频超过 9 秒时，丢弃该句及其后续内容，保留已经合格的句子。首句就无法播放时，沿用缓存的失败提示。动态合成的 `voice_dialogue_steps` 默认为 8，预合成的 `voice_steps` 默认为 16。末尾为 `ended`、`cancelled` 或 `error`，带 `reason` 和 `timings`。各阶段可能随空输入、固定指令或失败而省略，垫话和生成的事件可以交错。

`timings` 随每条 `voice_turn` 事件给出截至该阶段已知的时间。公共字段 `started_ms` 为本轮开始的 Unix 毫秒时间，按住说话取服务收到按下请求的时刻，自动接话取收音窗口打开的时刻。后续字段包括 `capture_ended_ms`、`recognition_elapsed_ms`、`filler_started_ms`、`first_sentence_ms`、`synthesized_ms`（每句时间数组）、`playback_started_ms` 和 `finished_ms`。除识别耗时为持续时间外，本组时间为 Unix 毫秒。主板播放开始按发送音频请求计，播放完成按主板回执计。语音转写和已播放的回复进入 `/chat/history`，消息 `source` 为 `voice`，录音只保留在处理内存中。

`transcribed` 的 `data.text` 是当轮输入的完整转写。每段答案都发一次 `playback_started`，`data.text` 是当段新增的回复文字。本机模式每段对应一句。可选 OpenAI 模式用回复转写增量到达时已收到的音频时长估算段落边界，缺少中间对齐点时按时长比例取最近的词边界。最后一段带剩余全部文字，无增量时为 `""`。该模式的片段 `text` 保留拼接所需的边界空白。`timings.playback_started_ms` 是首段开始时间。垫话沿用 `filler_started`。

`GET /chat/history` 中新版 `source: "voice"` 的结束事件（`chat_end`、`chat_cancel`、`chat_error`）的 `data` 带有 `voice_turn_id`、`trigger`、`timings`（含 `started_ms`）、`reason` 和 `estimated_usd`（本机为 `null`）。无转写的轮次不创建对话消息。升级之前的历史可能缺少这些字段。

`audio` 模式收到回复而云转写为空时，服务可用本机 Parakeet 对同一段收音补转写。成功时发送 `transcribed`，其中 `transcript_source` 为 `local_fallback`，并将转写及回复存入对话历史。补转写与播放并行。

可选 OpenAI 模式预连实时会话。松开按键或接话结束才提交，接话静音或判为环境声时不上传。默认 `audio` 模式提交 PCM 并启用云转写。选择 `text` 时，本机 VAD 和 Parakeet 得到文字，以 `input_text` 提交，空文字不提交。两种输入均由该可选实时接口生成语音回复。提交时若尚未连上，先发 `connecting`，至多等 5 秒，超时以 `openai_connect_timeout` 结束并尝试播缓存的失败提示。同一链最多四轮共享云会话。链结束或被打断时关闭旧会话并预连下一条，新会话只带最多六条、合计不超过 800 字符的近期文字和语音消息作背景。画像和学习记录由模型按需调用本机函数获取，提醒回应的转写始终在本机。 [OpenAI Realtime 文字事件](https://developers.openai.com/api/docs/guides/realtime-conversations)

可选 OpenAI 模式发布 `submitted`、`first_audio`、`response_audio_done`、`tool_called`（带工具名 `tool`）。`timings` 对应的 Unix 毫秒字段为 `connecting_ms`、`submitted_ms`、`first_audio_ms`、`response_audio_done_ms` 和 `transcribed_ms`。`transcribed` 可能在首包之后到达。提交后 1.2 秒仍无回复音频才播缓存的垫话。回复以不超过 9 秒的音频片段依次发送，超过 18 秒时发 `truncated` 并取消云端生成。云端终止事件附带 `usage`（包含 `responses` 列表及 `transcription` 对象或 `null`）和 `estimated_usd`。 [OpenAI Realtime 事件](https://developers.openai.com/api/reference/resources/realtime/server-events)

可选 OpenAI 模式的 `start_study` 工具接受 `goal_minutes` 和布尔值 `confirmed`。5 到 180 分钟（含）直接开始。超出范围时先返回 `{"needs_confirmation":true,"goal_minutes":2}`（以听到 2 分钟为例），本次不创建会话。模型复述听到的时长并请用户确认或纠正，用户明确确认后才能带 `confirmed:true` 再调用。省略时长或传 `null` 时沿用服务默认值。

`get_state` 同时提供会话已过时间和连续学习时间的分钟数及文本。模型回答时长时使用带单位的文本，例如 `0 min 12 sec`。

## 连续语音对话

`POST /voice/conversation/start` 和 `POST /voice/conversation/stop` 无需请求体。开始和结束各播放一次提示音。接受开始请求后返回与 `/health.voice.conversation` 同形的对象，其中 `active` 为 `true`，`state` 为 `started`。空闲时 `active` 为 `false`，`conversation_id`、`state` 和 `started_ms` 均为 `null`。停止成功返回已结束的对话记录。

两个引擎都要求 `voice_input` 为 `board` 或 `mac`，并使用相同的开关、事件和历史结构。失败返回 HTTP 409，响应为 `{"detail":{"code":"…"}}`。

| 条件 | `code` |
| --- | --- |
| 已有连续对话，或对话期间请求按住说话开关或唤醒词开关 | `conversation_active` |
| 无对话可停止 | `no_active_conversation` |
| 麦克风不可用或本地识别未就绪 | `voice_input_unavailable` |
| 系统禁止麦克风访问 | `microphone_permission_denied` |
| 按住说话或唤醒轮次占用语音链路 | `voice_busy` |
| 自检或提醒正在使用语音链路 | `selftest_active` 或 `voice_window_active` |
| 本地 Ollama 或所选合成后端不可用 | `ollama_unavailable`、`voicestudio_unavailable` 或 `kokoro_unavailable` |
| 配置的 Ollama 模型未声明工具能力，或由远程 Ollama 提供 | `ollama_tools_unsupported` 或 `ollama_local_model_required` |
| 可选 OpenAI 引擎缺少 `OPENAI_API_KEY` | `openai_key_missing` |
| 可选实时引擎拒绝当次请求 | `openai_model_price_unknown` 或 `cloud_cap_reached` |

默认 `voice_conversation_engine = "local"`，由 Silero 分段、Parakeet 识别、本机 Ollama 生成，并用 VoiceStudio 逐句合成与播放。`voice_conversation_history_max_chars` 默认 `8000`，按用户和助手正文总字符数保留从最近轮次开始的连续完整轮次。可选的 `openai_realtime` 引擎在同一个会话中发送音频，将 `voice_vad_threshold` 和 `voice_vad_min_silence_ms` 映射至服务端 VAD，前置缓冲由服务端提供。两种引擎复用现有五个工具和学习时长确认规则。板载麦克风沿用 `voice_board_agc` 音频处理。

连续对话和按住说话共用意图与槽位识别。高置信意图由本地句向量分类，低置信时由本机 Ollama 作 JSON 判定。执行结果和实时数据填入本地模板。学习指令支持主题、时长、暂停和继续，查询支持今天的有效分钟数、会话数、最长连续时长与昨天的会话摘要。5 至 180 分钟之外的目标需要下一轮确认。`mode_focus` 与 `mode_buddy` 走同一模式切换方法，使用 `source: "voice"`，实际变更发送 `interaction_mode_changed` 并使用与拍打切换相同的屏幕和提示音。语音请求的回复使用语音模板，Buddy 模式的拍打确认词不重复播放。连续对话模型的自由聊天工具读取记录，学习状态操作由服务执行。可通过 `voice_provider = "kokoro"` 使用本机 `af_heart` 声线，或使用 `voice_conversation_voicestudio_steps` 和 `voice_conversation_first_sentence_words` 调整本机生成和合成。

本地连续对话使用 `voice_conversation_preroll_ms`（600）、`voice_conversation_vad_silence_ms`（700）和 `voice_conversation_tail_ms`（200）。识别器接收触发前的音频以及端点后的尾音。时长以毫秒计，收音按帧到达，最后一帧按设定尾音长度裁齐。`first_audio_ms` 从 VAD 端点回推用户说完的时刻，计入判定静音和等待尾音的时间。按住说话、提醒收音和云端 VAD 继续使用各自的现有配置。

`GET /health` 的 `voice.conversation` 与开始响应包含 `engine`、`idle_s` 和 `max_s`，分别表示引擎和实际的秒数上限。活动时显示该次对话开始时绑定的值，空闲时显示配置值。停止响应保留已结束对话的这三个值。

每轮按顺序收音、处理和播放，播放结束后再等待 `voice_conversation_echo_guard_ms`（默认 `400`）。扬声器播放及保护期间丢弃麦克风帧。连续 `voice_conversation_idle_s`（默认 `60`）无语音、达到 `voice_conversation_max_s`（默认 `600`）、引擎或设备出错时自动退出。结束原因包含 `idle`、`max_duration`、`error` 和可选实时引擎的 `cost_cap`。手动停止使用 `user_stop`。对话期间不会打开提醒回应窗口。实时决策中原本要发出的建议记录为 `deferred`，`reason` 为 `conversation_active`。结束后后续决策按当前状态重新评估。录音仅在内存中处理。

### 历史

`GET /voice/conversations?limit=200` 返回 `{as_of_seq, conversations}`，按开始时间倒序。`limit` 沿用事件分页范围。每条记录包含 `conversation_id`、`engine`、`idle_s`、`max_s`、`started_ms`、`ended_ms`、`end_reason`、`turn_count` 和 `cost_usd_estimate`。在开始时固定引擎和时限。`engine` 为 `local` 或 `openai_realtime`，旧记录可从云端用量推断，无用量凭据时记为 `local`。旧记录中未知的时限为 `null`。活动记录的 `ended_ms` 和 `end_reason` 为 `null`。

`GET /voice/conversations/{conversation_id}` 返回同样的记录字段，另含 `as_of_seq` 和按顺序排列的 `turns`。每轮有 `turn_id`（聊天记录 ID）、`turn`（从 `1` 开始的对话内序号）、`user_message`、`reply`、`started_ms`、`ended_ms`、`status` 和 `timings`。未知 ID 返回 404。轮次状态为 `running`、`completed`、`cancelled` 或 `error`。对话终止时，保留有识别文字的未完成轮次。因 `error` 终止时标为 `error`，其他原因标为 `cancelled`。聊天记录使用 `source = "voice"`，按现有规则关联学习会话。

进行中记录的 `reply` 随扬声器确认更新，刷新后可读取已经播完的句子。云端直接生成音频的回复以完整音频回执为准。本地或云端播放前发出的字幕增量与该字段各自更新。

### 实时事件

连续语音事件沿用 `/events/stream` 的 `epoch`、`seq`、`ts_ms` 和重连机制。读取当前状态时，用 `/health.epoch` 和 `/health.seq` 与事件流衔接。同一世代内，合并历史快照时仅应用 `seq` 大于快照 `as_of_seq` 的后续事件。

| 事件 | `data` |
| --- | --- |
| `voice_conversation` | `conversation_id`、`started_ms` 和 `phase`。阶段为 `started`、`listening`、`user_speaking`、`thinking`、`speaking`、`ended`。`started` 另带 `engine`、`idle_s`、`max_s` 和 `trigger`（`tap`、`panel` 或 `voice`）。历史事件中缺失的字段为 `null`。`ended` 另带 `ended_ms` 和 `end_reason`。 |
| `voice_transcript` | `conversation_id`、`turn`、`role`、`phase`、`text`。`role` 为 `user` 或 `assistant`。`user.partial` 和两种 `final` 的 `text` 是当轮累计文本，`assistant.delta` 的 `text` 直接追加。 |
| `voice_turn` | 每轮结束时发送。`trigger` 为 `conversation`，`chain_id` 和 `conversation_id` 均为对话 ID，`round` 为对话内序号。其余字段为 `voice_turn_id`、`chat_turn_id`、`phase`（`ended`、`cancelled`、`error`）、`reason` 和 `timings`。 |
| `chat_start`、`chat_end` | 连续语音轮次的 `data` 带 `conversation_id` 和对话内序号 `turn`，事件外层 `turn_id` 为聊天轮次 ID。 |

每个对话的 `voice_transcript` 每秒最多 10 条。云端短时增量可合并。本地引擎只发送 `user.final`，并逐句推送 `assistant.delta`。云端转写异步到达，用户和助手事件可以交错，按同一 `turn` 与 `role` 更新。轮次完成、开始下一轮或对话结束之前，已排队的字幕会先发出。

`voice_turn.data.timings` 和轮次历史中的 `timings` 相同。`first_audio_ms` 是估计的用户语音结束到首段扬声器请求发出的耗时，包含 VAD 判定静音。`recognition_elapsed_ms`、`first_sentence_elapsed_ms`、`first_synthesis_elapsed_ms` 分别记录识别、生成首句和合成首句的耗时。云端识别耗时从 VAD 确认端点到转写完成计算，云端合成首句耗时为 `null`。`started_ms`、`captured_ms`、`playback_started_ms` 与 `finished_ms` 为 Unix 毫秒时间。未测得的耗时为 `null`。主板确认音频播放完成后才开始计算回声保护时间。

### 提醒与空气恢复

开窗提醒使用决策时的 CO2 读数，播报和 OLED 显示四舍五入到 10 ppm。短休使用普通提示，暂缓后播报确认。屏幕最多两行，每行最多 16 个可打印 ASCII 字符。

接受开窗提醒后，在随后的 15 分钟内，新读数低于 800 ppm 或较原决策下降至少 300 ppm 时，发出一次“空气恢复”动作。OLED 显示 `CO2 <值> ppm` 和 `Fresh air`。语音开启时播报 “Air's fresh again. Ready to get back to it?”。`action_result.data.decision_id` 与 `/dashboard/actions?decision_id=…` 使用原开窗决策 ID。空气恢复不新开回应窗口，对话期间暂缓发出。
