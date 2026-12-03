# 测试

## 自动测试

从仓库根目录执行。

```sh
uv run --locked pytest -q
uv run --locked --extra model --extra perception --extra voice pytest -q
npm --prefix web ci
npm --prefix web run typecheck
npm --prefix web test
npm --prefix web run build
```

| 范围 | 覆盖内容 |
| --- | --- |
| 事件和会话 | 接入校验、去重、时间推进、影子与正式决策、探针、会话记录与重算 |
| 决策与记忆 | 特征、规则、个人适配器、回放检查、版本切换、画像依据 |
| 感知与设备 | 感知托管、登记持久化、视频源和共享转发、三轴加速度、拍打、动作回执 |
| 语音与对话 | 采集、语音活动检测、提醒回应、按住说话、连续对话、意图、声线和变声 |
| 开发面板 | 状态、实时事件续接、手动控制、会话与画像、录屏视图 |

## 设备检查

按硬件与语音文档连接两块板并启动服务。开发面板的设备页提供传感读数、三轴加速度、收音及动作状态。可分别触发 OLED、舵机和提示音并检查回执。语音自检使用两条固定测试语音核对主板播放、麦克风收音和本机识别。 [硬件](hardware.md) · [语音自检](voice.md#固定播报与收音)

## 离线评估

- [决策模型](model-selection.md)记录固定划分、准确率、逐类召回和延迟，数据来自 vignettes-v2 合成情景。
- [个人适配器](../data/personas-v1/RESULTS.md)记录在线学习曲线及分段评估，数据来自合成用户模拟。
