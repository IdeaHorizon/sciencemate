# _curator 节点 ★ Framework 基础设施

**Owner**: wangd

KB 整合 + memory 代谢的心脏。**同事不该改这个节点**；要改 propose 给 wangd review。

## 性质

下划线 `_` 前缀 = framework 基础设施。跟 `_orchestrator` 一样不开放给同事 owner。

## 研究进行时的后台整合

“设置 → 研究配置 → 知识库”里的“后台整理项目知识库”默认关闭。切换后自动保存，下次发送消息时生效。本机与各台远程服务器分别保存设置，同一用户在同一服务器上的项目共用此开关。仅当调度器认为已有成果值得后续复用，才会选择具体的已登记记录。派发研究任务时，Curator 复用调度器在 `material_paths` 或 `forward_artifact_ids` 中明确选中的已登记证据。普通文件和自动补入的上下文不会入库。可用 `curate_artifact_ids` 限定范围，传空列表跳过，也可单独派 `_curator` 并指定 `background=true`、`node_inputs.artifact_ids`。两种入口都沿用当前委托的权限和只读约束。

后台整合使用项目内的证据索引和分歧扫描。它在本机独立执行，不占用生成模型并发位，不加入会话收尾等待。排队回执只代表接受请求。最终结果记录在该次 Curator 运行的 `summary.json` 和事件记录里。发布前发现来源已变化就跳过。若工作进程被强制终止，后续可以重新提交同一来源。

原始证据可以检索，分歧只作为核查线索。判断主张、修改记忆、跨项目推广等仍由明确委托的完整维护任务负责。

## 三种工作模式

1. **Mode 1 (Integration)**：被 orchestrator 调起，整合上游节点 artifact 进 KB
2. **Mode 2 (Dreaming)**：周期性扫 KB 找 research direction / 跨项目模式 / 复审 stale claim
3. **Mode 3 (Per-write)**：每条 KB 写入跑 8 项判断

详见 `harness.yaml` system_prompt 长描述。

## 不开放给同事的原因

- KB 写入是全 framework 数据真值；让 owner 随意改容易破坏 schema 保证
- Curator 的 dreaming / 跨项目 pattern detection 是 framework 一等差异化能力
- 调整 curator 必须连带改 KB schema / propose gate / quality_check —— 牵一发动全身

## 同事如何"曲线影响" curator 行为

- 同事节点写 KB 时 created_by_user_id 自动 stamp → curator dreaming 可识别"哪个 owner 哪种风格"
- 同事可以加节点专属 quality_check → curator 整合时看得到
- propose gate：同事可写 `propose(proposal_type='kb_action', ...)` 让 curator/wangd 在 inbox 审

## 给 wangd（自己）的备忘

curator 维护点：
- skills/ 下 3 个 dreaming skill（kb_integrity_audit / research_direction_exploration / cross_project_pattern_detection）
- harness.yaml 工具白名单含 v3 KB 工具 + `curator_scan`（4 种 scan_type 合一，
  取代了原来的 find_* 切片器）+ `draft_knowledge_card` / `propose`（org 晋升通道）
- fixture：见 fixtures/minimal.yaml（Mode 1 integration 场景）
