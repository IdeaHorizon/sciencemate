# 双层海温 Skill 的本地审核与转移试点

`python -m benchmarks.research_transfer.skill_admin` 只为本机所有者开放一个方法
`paired-temperature-profile`。它使用 1 米与指定深度的同时观测，按 UTC 0、6、12、18 点取样，
两层温度都有限且质量码均为 1 才配对。达到每日最低对数后按日等权估计两层温差。
无符合条件的日期时返回资料不足。

## 使用范围

- 在框架仓库根目录运行，使用已安装框架和可选依赖 `numpy`、`pandas`、`netCDF4` 的 Python 3.11 以上环境。
- 限同一个人安装目录下，两个现有、不同的个人 CLI 项目主工作区。命令不会创建项目。
  受管平台、指定共享项目根、会话分支、缺少有效 Git 主目录和重定向的工作区均不适用。
  保留现有部署限制，在独立个人 CLI 环境运行。
- 校验器固定，不能传入程序、测试答案或验证结论。完整规范化模板必须相符，包含名称、
  描述、节点、输入输出契约和全部正文。即使最后一行策略相同，额外文字也不能取得此验证。
- 下列示例用 `ocean-a`、`ocean-b` 表示项目 ID。运行前核对源、目标与输入目录。
  要避免改动已有项目，可先按下一节创建隔离环境。

## 可选的隔离演示环境

在个人 CLI 的新终端中执行。以下操作只在新建的临时目录创建项目和运行数据。
请保留输出路径，以便日后核验记录。

```bash
export HARNESS_FRAMEWORK_HOME="$(mktemp -d)"
export HARNESS_FRAMEWORK_ORG_HOME="$HARNESS_FRAMEWORK_HOME/org"
printf '%s\n' "$HARNESS_FRAMEWORK_HOME"
python -c 'from core.project_bootstrap import ensure_project_worktree as create; create("ocean-a"); create("ocean-b")'
```

## 源项目

输入目录应同时含有以下两个文件。校验时复制到临时目录，先逐个验证 SHA-256，再用副本计算。
试点不下载文件，不改变原件。请预留约 200 MB 临时磁盘空间。

| 文件 | SHA-256 |
| --- | --- |
| keo-hourly.nc | `70ef4583f6808f4ba984d7982f8bc9ff9a51b2ec58d6c98213c7046ad560ac80` |
| papa-hourly.nc | `000e94c10a2a8daf09b29d93ab53888b3a46094ac348f666ef789bcc81f0acc4` |

```bash
DATA="/path/to/ocean-memory"
pilot() { python -m benchmarks.research_transfer.skill_admin "$@"; }
pilot ocean-a draft
pilot ocean-a show
```

先检查 `show` 返回的 `template` 全文、目标节点、`role=source` 与 `status=pending`。
记录完整的 `revision` 与拟转移正文的 `export_digest`。二者的摘要对象不同。
人工确认无误后再运行以下命令。

```bash
REV="填入所核对的 revision"
DIGEST="填入所核对的 export_digest"
pilot ocean-a accept "$REV" --reason "已核对同步取样、双层质控和拒答条件"
pilot ocean-a verify "$REV" --inputs "$DATA"
pilot ocean-a show
```

`accept` 只保存草稿。核对 `verify` 返回的 5 项 `cases`、校验器 `pmel-pairs-v1/source`
及 `passed=true`，再显式启用。任何命令失败都应先检查错误，不继续运行后续写入。
命令将 JSON 回执写到标准输出，诊断写到标准错误。

```bash
pilot ocean-a activate "$REV"
pilot ocean-a show
```

确认状态为 `active`。之后同一工作区的全新 Experiment 运行可用
`load_skill(name="paired-temperature-profile")` 取得正文。旧运行保留首次解析时的版本。

## 转移与接收项目复验

确认目标项目和待转移的原文后，由所有者发起一次明确转移。只会提交公开固定模板。
若目标已有冲突、已有试点或摘要不符，命令失败，不替换其现有版本。

```bash
pilot ocean-a transfer "$REV" --target ocean-b --digest "$DIGEST"
pilot ocean-b show
```

目标必须为 `role=recipient`、`status=pending`。再次核对目标的全文和修订号。
目标项目不继承授权或测试成绩。

```bash
pilot ocean-b accept "$REV" --reason "已复核接收项目的输入域和适用节点"
pilot ocean-b verify "$REV" --inputs "$DATA"
pilot ocean-b show
```

确认校验器为 `pmel-pairs-v1/recipient`、5 项均通过且 `suite_digest` 与源项目不同，再启用。

```bash
pilot ocean-b activate "$REV"
pilot ocean-b show
```

校验窗口在 [skill_study.py](skill_study.py) 的 `SUITES` 中固定。源项目使用 PAPA 2023
和 KEO 2022 年 4 月 1 至 20 日。目标使用 PAPA 2024 上半年和 KEO 2022 年 4 月 21 日
至 5 月 20 日。两组分别覆盖正例、反例、边界和两个站点的转移窗口。校验器以声明式
策略计算，与独立标量程序逐项比对。两个项目均不读取研究试验的留出季度结果。

## 撤回和限制

```bash
pilot ocean-b withdraw "$REV" --reason "结束接收项目试点"
pilot ocean-a withdraw "$REV" --reason "结束源项目试点"
```

撤回永久限制该项目此修订之后的加载。各项目独立，须分别操作。旧回执和已交付内容仍会保留。
每个项目只能创建一次该试点，可用 `show` 查看现有状态。试点不会替换同家族旧版本、提供
通用验证器、自动脱敏或启动模型。通过校验说明固定方法在规定数据上符合基准，不能据此
推断模型在新问题上的研究能力。

## 回归

```bash
PMEL_SKILL_INPUTS="$DATA" python -m pytest -q tests/test_pmel_skill_admin.py
```

普通测试没有安装科学依赖时会跳过本模块用例。未提供数据目录时只跳过真实双项目用例。
