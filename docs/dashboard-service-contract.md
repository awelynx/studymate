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

`GET /health` 的 `sources[来源名]` 新增 `slot`、`source_type` 和 `data_origin`。`slot` 为 `personal` 或 `environment`，`source_type` 为 `http`、`file` 或 `simulated`。无插槽的命令、未记录接入方式的旧数据及还没有可确认来源的数据，对应字段为 `null`。个人信号和环境读数的有效期在顶层，单位为秒，直接读取生效中的配置。顶层 `latest_event_seq` 是服务 SSE 最后分配的序号，空日志为 `0`，删除历史事件后也保持递增。

`decision_backend` 是快循环后端，值为 `xgboost` 或 `rules`。`decision_model_version` 在模型运行时为 `"mvp"`，规则后端为 `null`。`decision_fallback_reason` 在模型加载成功时为 `null`，回退规则时会返回原因，例如 `"model_missing"` 或 `"xgboost_unavailable"`。这些字段与对话的 `model_backend` 独立。

```json
{
  "signal_seconds": 20,
  "valid_seconds": 120,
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

实际请求 `GET /events?source=fixture_air&type=EnvReading&order=time&limit=1` 返回下列节选。同一毫秒的第 3 条与第 2 条分别通过首屏和续页取得。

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

`GET /events/environment?since=1796163706009&until=1796163706059&limit=2` 专查环境读数，按时间倒序，支持同样的时间、来源、翻页和条数限制。实际返回 `events[].seq = [3, 2]`、`order = "time"`、`next_before = 1796163706059` 和 `next_before_seq = 2`。曲线字段从每条记录的 `payload` 读取，横轴取 `ts_ms`。分页请求 `limit=1001` 返回 422。

## 决策和反馈

`GET /decisions`、`GET /decisions/{decision_id}`、SSE `decision` 事件和会话详情使用同一版决策字段。每条记录带 `backend`、`model_version`、`probabilities` 和 `hard_rule`。后端为 `rules` 时，`model_version` 和 `probabilities` 为 `null`。硬规则阻止推理时保留后端和模型版本，`probabilities` 为 `null`，例如 `hard_rule: "person_stale"`。每条记录的 `actions` 列出同一决策的动作及结果，空时返回数组 `[]`。任一动作成功时 `emitted` 为 `true`。收到回执时发布更新的同一决策。

已回应时 `feedback_answered` 为 `true`，`feedback` 沿用已有的答案字符串，`feedback_ts_ms` 为回复时间。未回应时这三项分别为 `false`、`null`、`null`。实际提交一次 `accept` 后，`GET /decisions` 返回如下节选，SSE 以新序号发布同一 `decision_id` 的更新。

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

## 画像版本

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

`GET /events/stream` 和对话 SSE 默认在空闲 15 秒时发送注释帧，可用 `stream_heartbeat_seconds` 调整。实际 `curl --no-buffer` 收到 `: heartbeat\n\n`，现有解析器已会忽略这类帧。

`GET /events/stream?after=latest` 在收到请求时取得最新序号，从其后开始推送。已有游标时可继续传数值 `after`。使用 `after=latest` 的连接携带 `Last-Event-ID` 重连时，从这个 ID 之后补发，避免漏掉断线期间的事件。需要让先前请求的数据和流按同一游标衔接时，可读取 `/health.latest_event_seq` 并作为数值 `after` 传入。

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

收到 `switch_timeout` 时，面板显示「可能仍在切换，请刷新清单确认」，并重新请求 `GET /dashboard/video-sources`。如果感知先回报超时，`reachable` 为 `true`，`current_id` 为感知当时报告的来源。切换可能在超时后完成，后续清单查询仍可确认结果。

**感知不可达** · 查询清单

```json
{"reachable": false, "current_id": null, "sources": [], "switching": false, "switching_to": null, "error": "perception_unavailable"}
```

未填控制端口时返回 `perception_unconfigured`。不可达时，切换响应也会给出相同的 `error` 和 `reachable: false`，并将 `ok` 置为 `false`。这些状态和已处理的切换错误均用 HTTP 200 返回，请检查 `reachable`、`ok` 和 `error`。无效请求体返回 HTTP 422。其他切换错误包括 `unknown_source`、`source_busy` 和 `source_restore_failed`（旧源也未能重新打开）。

`GET /state` 的 `state.perception` 原样返回 `source_id`、`source_kind`、`calibration_source_mismatch`，文件源另有 `replay: true`。没有来源信息的旧校准返回 `calibration_source_mismatch: null`。摄像头和 HTTP(S) 连续读帧失败满 1 秒时发布 `online: false, reason: "source_unavailable"`，并按 1、2、5 秒的间隔重开，5 秒封顶。这 1 秒内沿用上一份快照，恢复后继续正常发布。配置为片尾停止的回放发布 `online: false, reason: "source_eof"`。

决策及其 SSE 事件、会话记录与小结使用 `contains_replay_data` 标识回放数据，可与 `contains_simulated_data` 同时为真。画像提议引用回放事件、相关会话或相关对话时会被拒绝，返回 `replay_evidence`。

## 服务托管本机感知

服务配置用 `perception_managed = true` 启用。默认来源是 `perception_source = "camera:0"`，也支持现有的文件和 HTTP(S) 来源写法。默认 `perception_port = 8765`，预览和控制都只使用回环地址。托管模式自动设置 `personal_source = "file"`、`perception_file = "data/local/perception-managed.json"`、`video_preview_url` 与 `perception_control_port`。显式冲突的配置会报错。使用 `--no-perception` 时，托管和个人信号均关闭，环境来源继续按配置工作。

`GET /dashboard/perception-status` 返回以下结构。进程号仅用于内部管理。

```json
{
  "managed": true,
  "status": "needs_enrollment",
  "reason": "not_enrolled",
  "calibration": "ready",
  "source_id": "camera:0",
  "started_ms": 1796163707507,
  "restarts": 0,
  "last_exit_code": null,
  "hint": "请面对摄像头并运行 curl -X POST http://127.0.0.1:8765/control/enroll"
}
```

状态包括 `disabled`、`starting`、`running`、`needs_enrollment`、`camera_denied`、`failed` 和 `stopped`。等待首份快照和快照过期分别用 `awaiting_snapshot` 与 `snapshot_stale`。重启前的快照不会重新成为决策输入。

`calibration` 为 `ready`、`missing`、`source_mismatch` 或 `fallback`。尚无当前进程的校准信息时为 `null`。预览、来源切换、登记和身份确认在缺校准时仍可用。未启用粗粒度识别或来源为视频文件时，缺校准会返回 `calibration: "missing"`。有新鲜快照时，状态为 `running`，`reason` 为 `needs_calibration`，快照活动为 `unknown` 且 `decision_ready: false`。`source_mismatch` 通过 `hint` 提示切换来源或重新校准。

实时来源缺校准且启用粗粒度识别时，返回 `calibration: "fallback"`。登记前为 `needs_enrollment`，登记后为 `running`，提示「未做个人校准，当前只按是否在座和键鼠活动判断，分不出看纸和暂停」。服务配置 `perception_uncalibrated_fallback` 默认 `true`，`perception_uncalibrated_idle_seconds` 默认 20 秒。确认本人且键鼠空闲短于阈值时为 `screen_study`，达到阈值时为 `pause`。确认过本人后，画面无人脸和人体、电脑检测为无近期输入的连续 5 秒可判为 `away`。识别结果的快照 `reason` 为 `uncalibrated_fallback`，不确定时仍为 `unknown`，并用 `target_not_verified`、`camera_quality_insufficient` 或 `computer_signal_invalid` 指明原因。

粗粒度识别沿用既有平滑和状态映射。稳定的 `screen_study`、`pause`、`away` 分别映射为 `engaged`、`pause`、`away`。决策 `snapshot.calibration` 保留用于判断的感知快照校准状态。

`/health` 顶层提供 `perception_status` 和 `perception_reason`。状态变化通过 `GET /events/stream` 的 `perception_status` 事件推送，其 `data` 与状态接口同形。SSE 序号与其他服务事件共用。

`POST /dashboard/perception/restart` 清零自动重启计数并重新启动，返回状态结构。子进程意外退出和端口占用均按 1、2、5、5 秒重试。端口占用等待重试时返回 `starting / port_in_use`。60 秒内连续失败 5 次后返回 `failed`，原因为 `restart_limit` 或 `port_in_use`。服务退出会等待感知子进程退出。macOS 摄像头授权处理后可手动重启。

初次启动或子进程重启后，预览可在 `needs_enrollment` 时使用。登记仅存在于当前感知进程内。用户对准摄像头后，可运行提示内的 curl 命令，或手动调用 `POST /dashboard/perception/enroll`。该接口使用已有的切换超时设置，经回环地址转发到感知的 `/control/enroll`。

```json
{"reachable":true,"ok":true,"error":null}
```

`ok: true` 表示登记动作已排队。已有校准的感知登记成功后进入 `running`。缺校准时可通过快照的 `enrolled` 确认登记结果。失败时返回 `ok: false`，`error` 可以是 `perception_unavailable`、`perception_unconfigured`、`enroll_timeout` 或 `source_busy`。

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

`GET /events/environment` 的主板历史不返回落在离线区间内的点。服务不插值，也不在离线区间补最后一值，面板应在这些间隔中断开曲线。原始事件仍可从 `GET /events?type=EnvReading` 审计。

`GET /dashboard/video-sources` 在配置了摄像头板时增加 `device-camera`（`kind: "http"`），地址来自板上 `/stream`。托管感知也会装入该来源，默认源仍是本机摄像头。关闭感知时仍能查看板端状态。

## 动作与回执

`GET /dashboard/actions` 按请求时间倒序返回 `{as_of_seq, actions, next_cursor}`。相同请求时间按记录序号倒序。可传 `decision_id` 筛选，并带 `limit` 和前一页的 `next_cursor` 作为 `cursor` 翻页。游标为 `null` 表示无下一页。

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
  "timeout_ms": 20000
}
```

`target` 对应设备页的 `oled`、`servo`、`speaker`，`kind` 为 `display`、`gesture`、`sound` 或 `voice`。`detail` 是文本，屏幕的两行由换行符分隔。手动触发时 `trigger` 为 `manual`，`decision_id` 为 `null`。`duration_ms` 是从记录请求到记录回执的毫秒数。进行中 `result`、`error` 和 `duration_ms` 均为 `null`。结束时结果为 `ok`、`failed`、`timeout` 或 `skipped`。板端 `busy` 和 `expired` 归入 `failed`。未初始化的输出记为 `skipped / not_initialized`。一项动作失败、超时或跳过后，后续已初始化的输出继续按顺序执行。

每个 `action_id` 有两条 `action_result` SSE。第一条记录请求，`result` 为 `null`。第二条带最终结果。`data` 均为上述动作对象，外层 `seq` 与设备及决策事件共用。面板按 `action_id` 比较序号。仅应用更大的 SSE 序号，GET 的 `as_of_seq` 大于等于已有单条动作序号时才覆盖。

`POST /dashboard/actions/test` 接受 `{"target":"oled"}`、`{"target":"servo"}`、`{"target":"speaker"}` 或 `{"target":"all"}`。默认使用短休息提示的内容。传 `{"action":"ventilate"}` 或同时给出 `"target":"all"` 可选择映射表的动作组。受理后返回 HTTP 200 和 `{group_id, actions, min_interval_ms}`。每条动作保留自己的 `result` 和 `error`，例如显示成功、舵机 `failed / busy`、提示音成功。

手动测试可附上 `request_id`，例如 `{"target":"all","request_id":"panel-test_1"}`。它必须是 1–64 个 ASCII 字母、数字、下划线或连字符组成的字符串。服务将原值保存到这组产生的每条动作记录，并通过测试成功响应的 `actions`、`GET /dashboard/actions` 和请求及回执两条 `action_result` 返回。未传时、决策触发时及没有该字段的历史记录返回 `null`。请求被拒绝时不会创建动作记录或事件。该值用于关联请求和动作，不提供去重保证。

整组的设备预检仅在主板未配置、离线或三个输出都未初始化时拒绝，返回 HTTP 409 及 `{"detail":{"code":"board_unconfigured"}}`、`board_offline` 或 `not_initialized` 对应的错误码。单独测试某个输出时，未初始化或忙碌的预检也可返回 409。手动触发最小间隔为 3000 毫秒，触发过密时在下发前返回 HTTP 429 与 `{"detail":{"code":"rate_limited","retry_after_ms":3000}}`，等待时长以实际响应为准。

自动动作只在 live 模式触发。发送顺序为显示、手势、提示音，以及可选的语音。板端相对有效期为 30 秒。`timeout_ms` 是服务从记录请求到必须给出最终结果的最长时间，显示、手势及提示音为 20 秒，语音为 30 秒。单次 HTTP 3 秒无响应也会记为超时。`accepted` 后每 250 ms 查询最终回执。失败的动作不会重发。手动测试可以在 baseline 模式调用。

## 语音播报与回应

语音启用时，动作组的最后一项读取预合成的 16 kHz、16 bit、双声道 PCM。缓存缺失时该动作返回 `result: "skipped", error: "voice_cache_missing"`。提示音和播报分别使用 `chime_volume`、`voice_volume`。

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

`sm voice selftest` 向本地 Agent 发送 `POST /voice/selftest`，请求体为 `{"volume":0.15}`。服务须没有进行中的会话或动作、已准备配置的收音来源和识别器并连接已初始化的主板喇叭。先运行 `sm voice build --provider voicestudio` 缓存 Demo Voice 的两条测试音。每句先开独立收音窗口完成环境判断，再由主板实际播放测试音。自检不绑定提醒、不写反馈，也不产生 `voice_window` SSE。未满足前置条件时返回 HTTP 409。

响应包含 `passed` 和 `clips`，每条报告 `expected`、`intent`、`passed`、`reason`、`word_count`、`speech_ms`、`after_playback_ms`、`peak_pcm16`、`rms_dbfs`、`snr_db` 和 `error`。耗时从主板播放完成回执算到得出结果。信噪比用环境检查阶段估计底噪，无法估计时为 `null`。响应和终端输出均不包含转写，自检录音仅在内存处理。

### 自由语音对话

`POST /voice/turn/start` 开始按住说话并返回 `{"voice_turn_id":"…"}`，再次调用会打断当前对话。待正在播放的主板片段收到完成回执后才打开麦克风。松开时向 `POST /voice/turn/stop` 发送相同的 `voice_turn_id`，也可省略请求体以停止当前按住说话。按住说话最多 20 秒。回复完成后可自动接话，每个窗口最长 6 秒，沿用环境判断和 700 毫秒静音检测。首轮和接话合计最多四轮。本机模式转写为空时结束当前轮。

`/health.voice.dialogue` 返回 `backend`、`model`、`available`、`reason`、`provider`、`cloud_audio`、`cloud_today_estimated_usd` 和 `cloud_daily_usd_cap`。`backend` 可为 `none`（默认）、`ollama` 或 `openai_realtime`。`provider` 由回答的生成方决定，本机为 `local`，OpenAI 实时接口为 `openai`。后两个字段为云端额度相关字段，本机模式返回 `null`。

| `provider` | `cloud_audio` | 面板提示 |
| --- | --- | --- |
| `openai` | `true`（`voice_realtime_input = "audio"`，默认） | 按住说话时，你的声音会发送到 OpenAI |
| `openai` | `false`（`voice_realtime_input = "text"`） | 你说的话会转成文字发送到 OpenAI |
| `local` | `false` | 不显示 |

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

`transcribed` 的 `data.text` 是当轮输入的完整转写。每段答案都发一次 `playback_started`，`data.text` 是当段新增的回复文字。本机模式每段对应一句。OpenAI 模式用回复转写增量到达时已收到的音频时长估算段落边界，缺少中间对齐点时按时长比例取最近的词边界。最后一段带剩余全部文字，无增量时为 `""`。OpenAI 片段的 `text` 保留边界空白，面板按顺序直接拼接即可。`timings.playback_started_ms` 是首段开始时间。垫话沿用 `filler_started`。

`GET /chat/history` 中新版 `source: "voice"` 的结束事件（`chat_end`、`chat_cancel`、`chat_error`）的 `data` 带有 `voice_turn_id`、`trigger`、`timings`（含 `started_ms`）、`reason` 和 `estimated_usd`（本机为 `null`）。无转写的轮次不创建对话消息。升级之前的历史可能缺少这些字段。

`audio` 模式收到回复而云转写为空时，服务可用本机 Parakeet 对同一段收音补转写。成功时发送 `transcribed`，其中 `transcript_source` 为 `local_fallback`，并将转写及回复存入对话历史。补转写与播放并行。

OpenAI 模式预连实时会话。松开按键或接话结束才提交，接话静音或判为环境声时不上传。默认 `audio` 模式提交 PCM 并启用云转写。选择 `text` 时，本机 VAD 和 Parakeet 得到文字，以 `input_text` 提交，空文字不提交。两种模式的回复均由同一个 OpenAI 实时接口生成语音。提交时若尚未连上，先发 `connecting`，至多等 5 秒，超时以 `openai_connect_timeout` 结束并尝试播缓存的失败提示。同一链最多四轮共享云会话。链结束或被打断时关闭旧会话并预连下一条，新会话只带最多六条、合计不超过 800 字符的近期文字和语音消息作背景。画像和学习记录由模型按需调用本机函数获取，提醒回应的转写始终在本机。 [OpenAI Realtime 文字事件](https://developers.openai.com/api/docs/guides/realtime-conversations)

OpenAI 模式新增 `submitted`、`first_audio`、`response_audio_done`、`tool_called`（带工具名 `tool`）。`timings` 对应新增 Unix 毫秒时间 `connecting_ms`、`submitted_ms`、`first_audio_ms`、`response_audio_done_ms` 和 `transcribed_ms`。`transcribed` 可能在首包之后到达。提交后 1.2 秒仍无回复音频才播缓存的垫话。回复以不超过 9 秒的音频片段依次发送，超过 18 秒时发 `truncated` 并取消云端生成。云端终止事件附带 `usage`（包含 `responses` 列表及 `transcription` 对象或 `null`）和 `estimated_usd`。达到云端额度上限后停止提交新轮次。 [OpenAI Realtime 事件](https://developers.openai.com/api/reference/resources/realtime/server-events)

OpenAI 的 `start_study` 工具接受 `goal_minutes` 和布尔值 `confirmed`。5 到 180 分钟（含）直接开始。超出范围时先返回 `{"needs_confirmation":true,"goal_minutes":2}`（以听到 2 分钟为例），本次不创建会话。模型复述听到的时长并请用户确认或纠正，用户明确确认后才能带 `confirmed:true` 再调用。省略时长或传 `null` 时沿用服务默认值。

`get_state` 同时提供会话已过时间和连续学习时间的分钟数及文本。模型回答时长时使用带单位的文本，例如 `0 min 12 sec`。

## 面板数据来源

- `Perception`、后端标签和模型概率继续读取已有的 `state.perception`、`backend`、`probabilities`。可在决策详情同时展示 `model_version` 和 `hard_rule`。
- 原始输入由 `GET /events` 查询。传感器首次加载及时间范围查询使用 `GET /events/environment`，实时变化继续用 SSE。窗口起点直接读 `started_ms`。
- `sourceRows` 直接读每个来源的 `slot`、`source_type`、`data_origin`，用 `signal_seconds` 和 `valid_seconds` 计算过期阈值。
- 建议回复状态读服务的 `feedback_answered`、`feedback`、`feedback_ts_ms`。SSE 决策按 `decision_id` 插入或替换，保留同一决策的最新状态。
- 画像下拉框用 `GET /profile/versions` 填充，编辑成功后重取列表和当前版本。探针文案和标签改用 `GET /probes/options`。视频配置和 SSE 心跳可沿用已有读取。
- 首次连实时流可使用 `after=latest` 跳过积压日志，断线重连继续使用已收到的序号。
- 视频区域轮询 `GET /dashboard/preview-status`，用 `reachable` 判断预览是否可用，用 `stalled` 显示停滞。MJPEG 连接保持打开时也能看到状态变化。
- 视频源选择器从 `GET /dashboard/video-sources` 渲染选项，向 `POST /dashboard/video-source` 只发送选中的 ID。用 `current_id` 更新选择，用 `switching` 和 `switching_to` 显示切换进度，并从 `state.perception.replay` 和 `calibration_source_mismatch` 读取回放及校准状态。

## 测试

接口、设备和真机验证见 [测试与验证](testing.md)。
