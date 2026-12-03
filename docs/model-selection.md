# 实时决策模型

实时决策在本机执行。服务先应用硬规则，再使用 XGBoost 计算保持安静、通风、短休、收尾和自查五类动作的概率。模型结合学习状态、空气读数及趋势、目标时长和历史反馈。派生特征包含已学时长与目标时长的比值、与惯常时长的比值，以及是否达到目标。

使用者的反馈进入会话统计和个人适配器。段后整理用独立的文字模型后端生成小结与画像提议。 [决策和个人模型接口](dashboard-service-contract.md#决策和反馈)

## 合成情景评估

底座在 vignettes-v2 合成情景卡上训练。固定划分包括 4,800 张训练卡、1,200 张验证卡、各 2,000 张同分布、边界和分布偏移测试卡，以及 600 张少见动作测试卡。标注由情景规则生成。下表为相同数据划分和派生特征上的结果，误打扰率取自同分布测试集。 [数据与实验设计](../data/vignettes-v2/EXPERIMENT.md)

| 模型 | 同分布测试 | 边界测试 | 分布偏移测试 | 少见动作：自查召回 | 误打扰 |
|---|---|---|---|---|---|
| XGBoost | 99.70% | 96.35% | 99.45% | 284/300 | 0.44% |
| 随机森林 | 99.10% | 96.45% | 98.15% | 285/300 | 0.88% |
| 单棵决策树 | 99.15% | 95.80% | 98.85% | 282/300 | 0.51% |
| 直方图梯度提升 | 99.60% | 97.85% | 99.40% | 251/300 | 0.29% |
| 小型多层感知机 | 95.55% | 88.75% | 93.05% | 219/300 | 3.08% |
| 逻辑回归加分箱 | 94.40% | 86.80% | 92.10% | 242/300 | 3.45% |
| 逻辑回归 | 89.20% | 79.30% | 84.60% | 183/300 | 6.38% |

![vignettes-v2 合成情景上各模型的准确率](figures/fig1_accuracy_by_testset.png)

![vignettes-v2 合成情景上两组特征的配对评估](figures/fig2_ratio_features.png)

![vignettes-v2 合成情景上的验证集学习曲线](figures/fig3_learning_curve.png)

![vignettes-v2 同分布合成测试集上的误打扰率和漏建议率](figures/fig4_error_rates.png)

![vignettes-v2 同分布和边界合成测试集上的 XGBoost 混淆矩阵](figures/fig5_confusion_xgboost.png)

## 复现

从仓库根目录运行 `uv run --project experiments/route-compare-v2 --locked --extra plots python experiments/route-compare-v2/plots.py`，从已有实验数据重建图表。 [训练命令](development.md#启动服务和对话) · [个人适配器评估](../data/personas-v1/RESULTS.md)
