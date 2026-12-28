# Editor

Writing 在整稿任务中把一个确定版本的 TeX 副本交给 Editor。主笔保留原稿，决定是否采用候选，再负责构建、科学审读与交付。Editor 不写项目、不运行命令、不编译，也不能派出子任务。

Editor 使用平台的普通 agent loop。它有自己的运行目录、消息历史与轮次预算，默认最多 24 轮，每轮输出上限为 16384 tokens，上下文窗口跟随模型。可在本节点 `harness.yaml` 中独立设置 `model`、`model_base_url` 和 `model_api_key_env`。未指定时沿用平台的默认模型。模型相同也不共享主笔的对话。

## 委托与编辑

只有 Writing 的只读运行阶段能启动 Editor。直接调用节点或在输入中自报委托方无效。Writing 传入用户目标 `task` 和包含模式、版本、入口、源码及获准材料的 `editing`。文件名只能查找副本中的键。

| `writing_work.editing_mode` | 范围 |
| --- | --- |
| `copyedit` | 修正表达和衔接，保留原有结构及信息量 |
| `substantive` | 调整段落关系，合并重复论证，理清指代与比较 |
| `developmental` | 围绕科学问题重组全文，协调题目、摘要、图注和结尾 |
| `off` | Writing 跳过本轮委托 |

首轮先读正文，按入口和引用重建文章顺序。长文用 `editor_read(offset=next_offset)` 续读同一选择，偏移按字符计算。读完后用 `editor_plan(diagnosis, plan)` 记录初读发现与修改计划，再看证据和作者样稿。材料预览中的 `excerpt_only` 表示本次只收到了原件的节选。样稿只供了解作者文风。

`editor_edit(path, before, after)` 在当前候选中匹配唯一片段。删除时传空字符串作为 `after`。也可用 `editor_edit(path, text=...)` 替换某个文件的全文。同一轮可依次修改多个文件。用 `editor_read(source="candidate", path=...)` 检视修改，原稿仍可通过 `source="manuscript"` 复查。

`editor_submit(edits, questions)` 记录改动位置与理由、待主笔核实的科学疑问。保留原文时可交空改动清单。若保护内容发生冲突，工具返回 `blocked`，可在原候选上修复后再交。字面检查无法判定数值对应的组别、比较方向或推断强度是否正确。

## 出版前的学术编辑

Writing 可在 `editing.publication` 中提供与原稿同版的图表信息、PDF 版面、视觉观察和来源清单。独立初读后，`editor_plan` 返回 `publication_review_required` 和材料预览。按 `editor_read(source="publication", offset=next_offset)` 继续，或以 `path` 指定 `available` 中的节名，从该节起点读。每节的 `text` 为 JSON 文本，偏移按同一选择内的字符数计算。

先判断文章的核心比较能否支撑结论，再决定如何安排正文、图表与图注。比如，图中一组的误差范围跨过零，正文却把趋势写成普遍效应。此时应查明误差定义、对照组和统计单位。材料缺失时保留不确定性，注明缺口如何影响原句。来源清单只能定位证据。没有相应的视觉观察，不能断言版面清晰或图像被裁切。

对带有 `publication` 的委托，即使决定沿用原文，也要在读到材料后随 `editor_submit` 提交 `publication_review`。旧委托不用补填。

| 字段 | 针对本稿需要说明的内容 |
| --- | --- |
| `contribution` | 研究问题、贡献和证据允许的最强结论 |
| `argument` | 关键比较、反例、推断边界和编排取舍 |
| `displays` | 图表取舍、图注、具体页码和可读性，区分已观察与未核实的细节 |
| `evidence` | 关键论断的依据、方法和复现缺口及其影响 |
| `actions` | 仍需处理的事项，无则交 `[]` |

正文和图注能直接修正的地方，在授权深度内直接改。待办的每项用 `location` 定位，用 `problem` 说明实际影响，用 `request` 指明操作及核对方法。`owner` 只能是 `writing`、`analysis` 或 `postprocess`，分别建议主笔处理编排与材料、核对分析或调整图面。建议不触发派单或增图，Editor 不改图像、表中数据和数值。

## 回执与验证

成功后，子运行的 `editor_candidate.json` 保存 `revision`、全套 `files`、`diagnosis`、`plan`、`edits` 和 `questions`。有出版材料时，`publication_review` 一并保存并计入摘要。运行摘要的 `final_text_preview` 带有完整候选的 SHA-256，供主笔复核。口头声称已改稿不能产生候选。

在项目根目录运行 `.venv/bin/python -m pytest -q nodes/editor/tests`。测试采用脚本化模型，验证实际委托与工具链、独立初读、改稿、错误反馈和运行目录隔离。编辑质量仍需用真实任务和模型评估。
