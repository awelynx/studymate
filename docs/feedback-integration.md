# 环境与学习节奏反馈联调

本分支补充第二部分的固件、接入工具与验证。六种独立 OLED 图案来自 Muyun 的 `dev/perception` 提交 `44ede153a37af1b906a7b25183bba3a6b2439189`，合并时保留提醒抢占和旧驱动兼容。摄像头识别继续由该分支负责。

## 固件与显示优先级

优先级为 **提醒／监听 > AI 表情 > 环境页**。桥接请求带 `source: "perception"`，每次新的有效请求续租 15 秒。动画结束保留表情；高优先级显示结束后恢复最新有效表情；租约过期恢复环境页。高优先级显示期间 AI 请求返回 `busy / display_priority`，缓存和租约仍更新；重复动作 ID 不续租。

新增 `supportive`、`surprised`、`thinking`、`relaxed`、`reminder`、`standby`，保留原六种表情。`reminder`、`standby` 使用普通显示通道，不建立 AI 租约。`GET /status` 的 `display_owner` 表示当前显示方，`perception_display_active` 表示租约是否有效。

`main.py` 使用 `display_owned()` 避免环境页覆盖表情；环境采样和 HTTP 继续运行。支持原板两参数 ADXL345 构造接口和旧 SCD40 驱动；与新版 SCD40 驱动一起使用时，停测后的 500 ms 等待按时间戳调度，期间主循环继续处理网络和拍打。

本玩偶保留大幅度抬手参数：回位 1500 μs、抬手 2200 μs。正式动作仍是一次举手，时长由 `hold_s` 决定；调试时做过的多次往返没有改成自动提醒的重复次数。

USB 备份与更新工具需 pyserial，从仓库根目录运行。只更新所选文件，保留板端旧副本；暂存文件在板上编译、校验后替换，监控其它驱动及配置的哈希：

```sh
uv run --with pyserial python tools/feather_display_files.py backup --port YOUR_PORT --files actuators.py oled_eyes.py
uv run --with pyserial python tools/feather_display_files.py deploy --port YOUR_PORT --files actuators.py oled_eyes.py
```

若更新 `main.py`，在备份和部署时都显式选中它。备份、部署清单和设备口令放在 Git 忽略的 `data/local/`。硬件接线见 [接线表](hardware.md)，默认端口参数是开发机示例，其他电脑需改成自己的端口。

## 两台电脑接入

运行提醒服务的电脑先创建私密配对文件并启动接收端，地址替换为自己的局域网地址：

```sh
uv run python tools/perception_relay.py init --url http://YOUR_MAC_IP:8712/perception
uv run python tools/perception_relay.py receive
```

将转发脚本和生成的 `data/local/perception-relay-client.json` 私下交给感知负责人。该脚本只用 Python 标准库，在她的感知仓库根目录另开终端运行，原摄像头程序保持运行：

```sh
python perception_relay.py send --state-path perception/state.json --config perception-relay-client.json
```

接收端只接收认证的状态 JSON，不开放主板动作接口，不传输原始画面。保留原时间戳、模拟及回放标记；拒绝过期与乱序状态。超过 20 秒无新状态，提醒服务回到未知。电脑时钟需同步。

本机用真实 Feather 环境数据和接收到的状态文件启动第二部分面板：

```sh
uv run --extra model python tools/live_feedback.py
```

该面板绑定本机 8710，使用 `demo` 配置，语音关闭，聊天／记忆为测试后端；不用于验证个人适应和语音效果。Mac 加载 XGBoost 需已有 `libomp`。提示音为 2%，举手保持 1 秒；单次网络动作等待设为 8 秒以容忍校园网波动。

## 独立模拟与采集

- `tools/reminder_rehearsal.py serve`：8711 独立联调页。先停用其它动作测试，再用 `run --mode focus --environment simulated` 或 `--mode buddy` 测通风情境，所有模拟输入显式标记；省略模拟选项则用真实 CO₂，不替换为假值。
- `tools/check_oled_priority.py`：对真实板执行短时 OLED 租约、抢占和恢复检查，不控制舵机或声音。
- `tools/record_co2_response.py record`：只读采集 CSV，`mark breath`、`mark recovery`、`mark done` 标记操作阶段。当前输出在仓库同级 `experiments/`，活动目录指针在 `data/local/`。
- `tools/plot_co2_response.py`：需 `plots` 额外依赖，生成 PNG、SVG 和结果说明。原始阶段标签保留，参考窗口与操作时间的不确定性在图中说明。

呼气提高局部 CO₂、再移开探头的素材标为“模拟通风场景，CO₂ 为实测”，不用于证明真实房间换气效果或气体精度校准。真实环境变化不保证触发提醒，仍取决于学习状态、模型与冷却规则。

## 验证范围

相关测试覆盖图案可区分性、显示边界、动画节奏、租约与抢占、驱动兼容、状态接收鉴权／过期，以及既有动作接口。实板已检查六种新表情的执行回执、AI 表情恢复和环境采样；视觉效果、真实状态跨电脑连通性及完整语音反馈仍需整机验收。校园网曾出现超时，不能据此宣称实时延迟或稳定性达标。
