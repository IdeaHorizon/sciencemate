# 跨项目科研复验

四类实验复用平台的项目隔离、科研记账和授权逻辑。所有参与者使用临时数据根目录。每次模型运行都可能产生费用，离线分析不调用模型。实验不会读写个人历史库。

| 入口 | 测什么 | 哪些内容由宿主预先确定 |
| --- | --- | --- |
| `trial procedure` | 8 个日变化计算问题。完整组、仅记录组、冷启动组各自独立运行 | 按日期取样、分组和先后顺序，候选参数、3 次上限，在第 4 题注入固定的错误草稿，第 6 题改估计目标 |
| `trial prediction` | 10 个三日预测问题。单次选择后与基准比较 | 在所有候选都有输入的相同起报日上计分，每个问题只冻结一次选择 |
| `trial panel` | 新时间窗，按海冰和水温分组，记录其他全部候选 | 每个选择冻结后，宿主以独立实现计算同一批起报日上所有方法的损失。只跨项目共享以前的比较汇总 |
| `handoff` | 海冰跨项目引用、挑战、失效和复测 | 对照年份、地区、授权边界、断开与恢复来源的事件顺序 |
| `memory_trial` | 6 个合成项目的项目设置、变更和 JSON 数值交付 | 题面、允许的工具、调用上限和独立评分规则 |

## 数据与指标

`series.py` 定义原始文件的 SHA-256、日值清洗及逐日复核。输入目录包含 `papa-hourly.nc`、`keo-hourly.nc`（NOAA PMEL）、`observations.csv`（纽约 1973 年 airquality）、`hour.csv`（UCI Bike Sharing，Hadi Fanaee-T，DOI 10.24432/C5W894，CC BY 4.0），以及 NSIDC Sea Ice Index 第四版的 `N_seaice_extent_daily_v4.0.csv` 和 `S_seaice_extent_daily_v4.0.csv`。单车数据使用每天 24 个小时都在的日期。海冰剔除缺失面积大于零和负数的记录。海温采用 UTC 日均，每天至少 18 个 QC=1 的有效小时。海冰南北极按同一来源计算。ocean 和 airquality 的早期实验已有相同数据来源，不能声称所有来源都是首次使用。

计算题对照完整方法身份、有效区间数、月份数和数值。`first` 为模型第一次自行选择，预置错误草稿不算一次模型犯错。`reported` 核对必需的数值字段，不评价解释的质量。预测题的候选是末次值、最近三日均值和目标星期的前一周值。以每题 MAE 除以该题末次值 MAE，再按任务等权平均。低于 1 表示误差更小，按来源宏平均另列。实验不以跨单位的绝对误差求均值。

## 实际运行

在框架根目录使用已装依赖的 Python。先由宿主提供 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL=deepseek` 与 `LLM_CONTEXT_WINDOW`，不要将密钥写入追踪文件。`INPUTS` 指向上述文件。`OUTPUT` 是新的观察目录。`ENV_FILE` 是本地凭据文件路径，供独立交接与记忆实验读取。各批次应有独立输出目录。

```sh
python -m benchmarks.daily_research.trial procedure "$INPUTS" "$OUTPUT/procedures"
python -m benchmarks.daily_research.trial prediction "$INPUTS" "$OUTPUT/predictions"
python -m benchmarks.daily_research.trial panel "$INPUTS" "$OUTPUT/panels"
python -m benchmarks.daily_research.handoff "$INPUTS" "$OUTPUT/kb/live" --envfile "$ENV_FILE"
python -m benchmarks.daily_research.memory_trial --credentials "$ENV_FILE" --out "$OUTPUT/memory/live"
```

离线复算先按原项目顺序建立空工作区，再逐次重放已记录的动作。对硬检查要求重建的结构化整理结论与真实 Curator 收据摘要吻合。该复算不会再请模型选一次，也不对开放式提案的语义质量打分。

```sh
python -m benchmarks.daily_research.analyze "$OUTPUT" --inputs "$INPUTS"
```

`scores.json` 只统计程序、预测及存在时的追加对照。海冰和记忆实验保留各自独立的事件记录。项目识别和测量均在工具调用层验证，无法据此推断 Agent 能独立发起开放课题、制定项目访问策略或完成论文同行评审。
