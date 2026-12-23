# literature 节点

**Owner**: TBD

研究 pipeline 的入口节点。给定 `research_question`，跑文献调研，产出 `survey_report`。

## I/O 契约

| 方向 | artifact_type | 备注 |
|---|---|---|
| Input | （无 required） | 入口节点，从 `node_inputs.research_question` 起步 |
| Output | `survey_report` | 后续 hypothesis 节点的 ground 信息源 |

## 关键工具

- 用 `search_papers` 按专题检索。同一问题换词补查时沿用 `topic`，方便核对各专题的覆盖范围。
- 用 `archive_papers` 归档重点论文，再用 `read_literature_page` 核对原文页码、表格范围和重复单位。
- 用 `save_literature_reading` 保存阅读索引、综述和逐篇取舍。用原检索的 `search_id` 和从 0 起的 `candidate_index` 定位论文。分组备注可以帮助后续筛选，每篇仍需结合自己的题名或摘要给出理由。另存的草稿保留在版本历史中。
- 用 `read_literature_candidates(search_id="next", index_id=阅读索引标识)` 续筛已返回的候选。每批记录取舍后再取下一批。不传 `index_id` 时只返回未展示的候选。筛完本次候选后仍需查看未完成的检索源。
- 用 `finalize_evidence_package` 的 `reading_index_id` 关联当前索引，交付核对结果和待查问题。
- 不直写 KB（curator 后续整合）

## 怎么判断筛选是否完成

1. 先确认用户要求。同一专题限制检索次数时，首次检索传 `topic_search_limit`。多专题综述用 `screening_scope="auto"`，单专题要求逐篇筛选用 `all`。定向核对一条引文或用户指定抽样用 `selected`。综述写多长、精读几篇全文和初筛多少篇分别决定。
2. 只做初筛时可用 `archive_papers` 传 `papers_json="[]"` 和名称建空索引，再向 `save_literature_reading` 传这个索引的 `index_id`、原名称和 `checks=[]`。模型按专题分批阅读题名和来源提供的整段摘要，每批最多 24 篇，摘要较长时自动减少篇数。单篇超出模型容量时保留待筛状态。对可能直接相关的论文，再核对研究对象、方法、目标和方向。初筛消耗模型额度，涉及实验与结论的判断仍需查原文。
3. 查看返回的 `screening_progress`。分批初筛按论文去重，至少一次附有摘要的计入 `batch_with_abstract`，仅有题名的计入 `batch_title_only`。来源本身可能只提供部分摘要。时间和预算允许时，按 `next_call` 继续。同一专题复用已核对的记录，原摘要更新或后来取得更长版本时重新初筛该篇。缺少模型配置或请求失败时，可通过原索引手动续读。
4. `unscreened=0` 说明已处理本次返回的候选。另看 `source_incomplete` 和各专题的来源记录，确认哪些库未能完成检索。按需核对检索前后数量以及 `read_literature_screening` 中的相邻工作。

## 常见自定方向

- 改 `system_prompt` 让 LLM 按特定领域知识聚焦
- 加节点专属工具调本地论文库 / 私有 PDF
- 加 `loop_hooks: [reflection]` 让每 N 轮自检"有没漏重要工作"
- 加 quality_check：survey 必含 ≥ N 篇 paper + 必有 open_question 段

## 跑通示范

```bash
python run_node.py --harness literature --sandbox \
  --fixture nodes/literature/fixtures/minimal.yaml
```

## 不该做

- 写 KB（curator 的活）
- 跑实验（experiment 的活）

## 如何为论文保留参考文献

做综述或为论文调研时，先筛本专题已返回的候选。如果引言缺少理论来源、方法缺少验证依据，或讨论缺少可比较的研究，可在用户允许的范围和预算内沿用原专题换词补查。例如调研毛细管液面过冲，理论部分可单独查毛细上升，方法部分可查润湿过程的数值验证。定向查证保持原范围。

批量初筛在逐篇判断相关性后，可额外给出一个 `writing_role`，标记为核心研究、背景与理论、研究方法或相关研究。每类都可以为空。初筛保留的间接相关文献可帮助解释方法或提供对照，不能证明本次研究的结论。

综述末尾的写作参考列出各类代表文献。完整列表保存在阅读索引的 `writing_guide` 中。按 `screening_index` 回查 `screening` 中的理由及原始出处。若能按 DOI 唯一对应归档论文，还可按 `paper_index` 回查 `papers` 中的原文核对记录。两个索引都从 0 开始。引用前应核对所述结论、原文和适用条件。
