"""Skill 注册表 v2 —— folder/SKILL.md 模型。

设计原则：
  1. **Skill 是独立系统，不是 KB entity**。markdown 文件是真相源。
  2. 每个 skill = 一个 folder，必含 SKILL.md（frontmatter + body）。
  3. **两级加载（v3.9 起的默认）**：system_prompt 里只注入 L1 索引
     （name + description + applies_when），正文由模型按需 `load_skill` 取；
     `always_load: true` 的流程主干 skill 例外，仍全文常驻。
     `HARNESS_SKILLS_RENDER=full` 一键退回全文常驻旧行为（见 render_mode）。
  4. status=deprecated 自动跳过渲染。
  5. assets（examples/ references/ validation/）路径列在 prompt 里，LLM 按需
     走 `load_skill(name, asset=...)` 取 —— skill 目录在项目读边界外，
     read_file 够不到。
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
from typing import Any


def _flatten_applies_when(items: Any) -> list[str]:
    """`applies_when` 在真实 SKILL.md 里既有纯字符串也有 dict（如
    `{when: ..., then: ...}`）。索引条目要的是一行人话，所以统一压平成字符串，
    dict 取其 values 拼接 —— 解析不了也不能把这条路由信号整个丢掉。
    """
    out: list[str] = []
    for it in items or []:
        if isinstance(it, str):
            s = it.strip()
        elif isinstance(it, dict):
            s = " → ".join(str(v).strip() for v in it.values() if v)
        else:
            s = str(it).strip()
        if s:
            out.append(s)
    return out


@dataclass
class Skill:
    """单个 skill 的运行时表示。

    canonical 字段来自 SKILL.md frontmatter；body 是 frontmatter 后的 markdown。
    runtime 字段（origin / source_dir / assets）由 loader 填。

    **内置与手工安装技能的可见性由 `origin` 决定**：
      - origin="framework"   → shared/skills/，所有节点可见
      - origin="imported"    → org/skills/，所有节点可见
      - origin="node:<X>"    → nodes/X/skills/，只有节点 X 可见
      - origin="runtime"     → 还没落 SKILL.md（在 proposals 里），不渲染
      - origin="library"     → 界面导入；由项目与节点分配筛选，不进入全局注册表

    想"升级"一个 node-local skill 让所有节点共享 —— **直接 mv 文件夹**到
    shared/skills/ 或 org/skills/。这是有意的 friction：移动是有意识的动作，
    标记了"我承认这是通用 skill"。
    """
    name: str
    description: str
    body_markdown: str                                # frontmatter 后的全部内容
    applies_when: list[str] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)
    expected_outcome: str = ""
    relevant_concepts: list[str] = field(default_factory=list)
    status: str = "validated"                          # proposed | validated | deprecated
    always_load: bool = False                          # True = 正文常驻（流程主干 skill）
    # runtime 字段（不在 frontmatter 也不写回文件）
    origin: str = "framework"                          # framework | imported | node:<name> | runtime | library
    source_dir: str | None = None                      # 文件夹绝对路径（None = runtime proposal）
    assets: list[str] = field(default_factory=list)    # examples/* + references/* + validation/* 相对路径
    revision: str = ""
    applies_to_nodes: list[str] = field(default_factory=list)
    family_id: str = ""
    # Only filled for authenticated immutable bundles, never copied into State.
    verified_assets: dict[str, bytes] | None = field(default=None, repr=False)

    @property
    def skill_id(self) -> str:
        return self.family_id or f"{self.origin}::{self.name}"

    def skill_md_path(self) -> str | None:
        """SKILL.md 的绝对路径（诊断 / 落盘用）。

        ⚠️ **不要把它当成给模型的取正文指令**。skill 装在框架安装目录里，而
        绑了 Project 的 run 只能读 run root / project root 之内的路径
        （core/project_workspace.resolve_tool_path）—— 这个路径对平台上的每一个
        run 都在边界外。取正文走 `load_skill` 工具（正文本来就在注册表内存里）。
        """
        if not self.source_dir:
            return None
        return str(Path(self.source_dir) / "SKILL.md")

    def render_index(self, *, load_name: str | None = None) -> str:
        """L1 索引条目：只有路由信号 + 取正文的方式。

        **描述是路由信号，不是说明文字** —— 模型靠 description/applies_when 判断
        "这一轮要不要读它"，判断错了整个 skill 就等于不存在。所以这两项必须留，
        正文（可能几十 KB）不留。

        取正文用 `load_skill(name)`，**不是** read_file 绝对路径：后者在平台上
        100% 被项目读边界拒（2026-08-17 实测），而 CLI/fixture run 不绑 project、
        读侧不设边界，所以测试全绿、只有真跑才暴露。
        """
        lines: list[str] = [f"### {self.name}"]
        if self.description:
            lines.append(f"_{self.description}_")
        applies = _flatten_applies_when(self.applies_when)
        if applies:
            lines.append(f"**适用：** {'；'.join(applies)}")
        lines.append(f"**正文：** `load_skill('{load_name or self.name}')`")
        return "\n".join(lines)

    def render_prompt(self) -> str:
        """渲染进 system_prompt 的内容。

        策略：直接用 body_markdown（人写的 prose 就是给 LLM 看的），加一个轻量
        metadata header。Assets 路径列出来让 LLM 知道按需 read_file。
        """
        lines: list[str] = []
        lines.append(f"### Skill: {self.name}")
        if self.description:
            lines.append(f"_{self.description}_")
        if self.applies_when:
            lines.append("")
            lines.append("**适用场景：**")
            for c in self.applies_when:
                lines.append(f"- {c}")
        if self.tools_used:
            lines.append("")
            lines.append(f"**涉及工具：** {', '.join(self.tools_used)}")
        if self.expected_outcome:
            lines.append("")
            lines.append(f"**预期结果：** {self.expected_outcome}")
        lines.append("")
        lines.append(self.body_markdown.strip())
        if self.assets:
            lines.append("")
            # 同样不能给 read_file 路径：assets 和 SKILL.md 住在一起，一样在
            # 项目读边界之外。走 load_skill 的 asset 参数。
            lines.append(
                f"**Skill assets**（需要时用 "
                f"`load_skill(name='{self.name}', asset='<下面的相对路径>')` 取）："
            )
            for a in self.assets:
                lines.append(f"- {a}")
        return "\n".join(lines)


# ── 注册表（in-memory） ─────────────────────────────────────────────────────

_SKILLS: dict[str, Skill] = {}


def register_skill(skill: Skill) -> None:
    """Refresh only the same source. Cross-source names never shadow each other."""
    if not skill.revision:
        skill.revision = hashlib.sha256(skill.render_prompt().encode()).hexdigest()
    _SKILLS[skill.skill_id] = skill


def matching(skills: list[Skill], name: str) -> list[Skill]:
    return [s for s in skills if s.skill_id == name or s.name == name]


def get_skill(name: str) -> Skill | None:
    choices = matching(all_skills(), name)
    return choices[0] if len(choices) == 1 else None


def all_skill_names() -> list[str]:
    return sorted({s.name for s in all_skills()})


def all_skills() -> list[Skill]:
    return [_SKILLS[n] for n in sorted(_SKILLS.keys())]


def clear_registry() -> None:
    """清空注册表（测试用）。"""
    _SKILLS.clear()


def _is_visible_to(skill: Skill, node_type: str | None) -> bool:
    """Node-local ownership and the declared node allowlist intersect."""
    from core.naming import same_node

    if skill.origin == "runtime":
        return False
    if node_type is None:
        return True
    if skill.applies_to_nodes and not any(same_node(node_type, n) for n in skill.applies_to_nodes):
        return False
    return not skill.origin.startswith("node:") or same_node(skill.origin.split(":", 1)[1], node_type)


def record_delivery(state: Any, skill: Skill, stage: str) -> None:
    """Observed deliveries are distinct from self-reports and verified outcomes."""
    if state is None or not hasattr(state, "append_transcript"):
        return
    if stage == "loaded" and skill.revision and getattr(state, "hook_state", None) is not None:
        state.hook_state.setdefault("_loaded_method_revisions", {})[skill.skill_id] = skill.revision
    state.append_transcript(
        f"skill_{stage}", name=skill.name, family_id=skill.skill_id, revision=skill.revision,
        origin=skill.origin, node_type=state.node_type,
    )


def render_mode() -> str:
    """`index`（默认，两级加载）| `full`（全文常驻，旧行为）。

    kill switch：`HARNESS_SKILLS_RENDER=full` 一键退回旧行为。改动波及每个节点的
    每一轮请求，必须留一条不改代码就能撤退的路。
    """
    import os

    mode = (os.environ.get("HARNESS_SKILLS_RENDER") or "index").strip().lower()
    return mode if mode in ("index", "full") else "index"


def render_skills(names: list[str], *,
                   node_type: str | None = None,
                   include_deprecated: bool = False,
                   mode: str | None = None,
                   state: Any = None) -> str:
    """把指定的若干 skill 渲染为单段 markdown，用于 system_prompt。

    两级加载（v3.9）：默认只渲染 L1 索引（名字 + description + applies_when +
    正文路径），正文由模型按需 `read_file` 取。`always_load: true` 的 skill 仍
    渲染全文 —— 流程主干型 skill 一旦漏读就整条链走歪，不值得省那点 token。

    改造前：23 个 skill 每轮常驻 99.7 KB（writing 单节点 33.6 KB），
    与"这一轮在做什么"完全无关。

    过滤规则不变：
      - status=deprecated 默认跳过
      - origin='node:Y' 且当前 node_type ≠ Y 跳过（防节点间 skill 干扰）
      - 缺失的 skill 名静默跳过（warn 在 loader 那一层）
    """
    effective = mode or render_mode()
    available = visible_skills_for(node_type, include_deprecated=include_deprecated, state=state)
    names = list(dict.fromkeys([*names, *(s.name for s in available if s.origin == "library")]))
    blocks: list[str] = []
    for name in names:
        choices = matching(available, name)
        if len(choices) > 1:
            ids = ", ".join(sorted(s.skill_id for s in choices))
            blocks.append(f"### {name}\n同名技能，请用明确的 ID 调用 load_skill：{ids}")
            continue
        if not choices:
            continue
        s = choices[0]
        if effective == "full" or s.always_load and (
            s.origin == "framework" or s.origin.startswith("node:")
        ):
            blocks.append(s.render_prompt())
        else:
            blocks.append(s.render_index(load_name=name))
        record_delivery(state, s, "exposed")
    if state is not None:
        _recommend_methods(state, available, blocks)
    return "\n\n".join(blocks)


def _recommend_methods(state: Any, available: list[Skill], blocks: list[str]) -> None:
    """Spend only the automatic recommendation budget, not the explicit bindings."""
    methods = [s for s in available if s.origin == "method"]
    if not methods:
        return
    from core.knowledge_retrieval import tokens
    from core.summarizer import estimate_text_tokens
    inputs = state.hook_state.get("node_inputs") or {}
    query = inputs.get("task") or inputs.get("experiment_spec") or ""
    wanted = set(tokens(query))
    remaining, count = 300, 3
    ranked = []
    for s in methods:
        matched = wanted & set(tokens(" ".join([s.name, s.description, *_flatten_applies_when(s.applies_when)])))
        if (not matched and not s.skill_id.startswith("checked::")) or len(matching(available, s.name)) != 1:
            continue
        ranked.append((-len(matched), s.skill_id, s))
    for _, _, s in sorted(ranked):
        index = s.render_index()
        needed = estimate_text_tokens(index + "\n\n")
        if not count or needed > remaining:
            continue
        blocks.append(index)
        count -= 1
        remaining -= needed
        record_delivery(state, s, "exposed")


def visible_skills_for(node_type: str | None, *,
                        include_deprecated: bool = False,
                        state: Any = None) -> list[Skill]:
    """给某个 node_type 列出它**能看到**的 skill。用于 list_skills 工具。"""
    out = []
    for s in all_skills():
        if s.status == "deprecated" and not include_deprecated:
            continue
        if not _is_visible_to(s, node_type):
            continue
        if (state is not None and s.origin == "imported"
                and not getattr(state, "node_type", "").startswith("_")
                and not _is_visible_to(s, state.node_type)):
            continue
        out.append(s)
    if state is not None:
        from .skill_library import snapshot_skills
        from .skill_governance import available_methods

        from .autonomous_learning import methods
        out.extend(available_methods(state, node_type or state.node_type))
        out.extend(methods(state, node_type or state.node_type))
        out.extend(s for s in snapshot_skills(state, node_type or state.node_type)
                   if (include_deprecated or s.status != "deprecated") and _is_visible_to(s, node_type))
    return out
