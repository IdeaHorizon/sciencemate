"""SKILL.md folder 加载器。

Folder 形态：
  <skill_dir>/
    SKILL.md            必须，frontmatter + body
    examples/           可选，asset
    references/         可选，asset
    validation/         可选，asset
    README.md           可选（给人看的入门，loader 不读）

SKILL.md 形态：
  ---
  name: <skill_name>
  description: <一行>
  applies_when: [<list>]
  tools_used: [<list>]
  expected_outcome: <一行>
  relevant_concepts: [<concept_id>...]
  status: validated | proposed | deprecated   # 默认 validated
  always_load: true | false                   # 默认 false；true = 正文常驻不走两级加载
  ---

  ## 工作流
  ... markdown body ...

加载入口（bootstrap 调）：
  - load_all_skills(framework_root): 自动扫 shared/skills + nodes/*/skills + org/skills
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
from pathlib import Path
from typing import Any

import yaml

from core.skill_registry import Skill, register_skill

log = logging.getLogger("skill_loader")

_FRONTMATTER_RE = re.compile(
    r"^---\s*\n(?P<fm>.*?)\n---\s*\n(?P<body>.*)$",
    re.DOTALL,
)

_ASSET_SUBDIRS = ("examples", "references", "validation")


def _as_list(v: Any) -> list:
    """frontmatter 的列表字段允许写成单个字符串。

    `list("every writing run")` 会把字符串拆成单字符列表 —— applies_when 于是在
    prompt 里渲染成一个字符一行。这条 bug 一直在放大 prompt，两级加载把它显形了。
    标量一律包成单元素列表。
    """
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return list(v)
    return [v]


def parse_skill_md(text: str) -> tuple[dict, str]:
    """解析 SKILL.md → (frontmatter_dict, body_str)。

    缺 frontmatter（极少）→ 返回 ({}, text)。
    """
    m = _FRONTMATTER_RE.match(text)
    if m is None:
        return {}, text
    fm_text = m.group("fm")
    body = m.group("body")
    try:
        fm = yaml.safe_load(fm_text) or {}
        if not isinstance(fm, dict):
            log.warning("SKILL.md frontmatter 不是 dict，忽略：%r", fm)
            fm = {}
    except yaml.YAMLError as e:
        log.warning("SKILL.md frontmatter YAML 解析失败：%s", e)
        fm = {}
    return fm, body


def load_skill_from_folder(skill_dir: Path, *, origin: str = "framework") -> Skill | None:
    """从一个 skill folder 读 SKILL.md，构造 Skill 对象。

    显式节点范围只能缩小 origin 的可见范围。
    找不到 SKILL.md 或 frontmatter 缺 name → 返回 None + log warning。
    """
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.exists():
        log.warning("跳过 %s：缺 SKILL.md", skill_dir)
        return None
    try:
        text = skill_md.read_text(encoding="utf-8-sig")
    except Exception as e:
        log.warning("读 %s 失败：%s", skill_md, e)
        return None

    # The old accept path discarded node constraints and silently promoted
    # project candidates to the whole organization. Keep the files for review
    # but do not grant access from a historical "validated" label.
    if origin == "imported" and re.search(r"<!--\s*accepted from proposal\s+", text):
        log.warning("Legacy project skill requires owner review at %s", skill_dir)
        return None
    return skill_from_text(text, skill_dir, origin=origin)


def skill_from_text(text: str, skill_dir: Path, *, origin: str,
                    verified_files: dict[str, bytes] | None = None,
                    revision: str | None = None) -> Skill | None:
    """A verified bundle must be parsed from checked bytes, not re-opened by path."""
    fm, body = parse_skill_md(text)
    node_list = _as_list(fm.get("applies_to_nodes"))
    if not all(isinstance(node, str) and node.strip() for node in node_list):
        log.warning("Invalid skill node filter at %s", skill_dir)
        return None
    name = fm.get("name") or skill_dir.name   # fallback：用文件夹名
    if not name:
        log.warning("跳过 %s：frontmatter 缺 name 且文件夹名空", skill_dir)
        return None

    description = (fm.get("description") or "").strip()
    if not description:
        log.warning("Skill %r 缺 description（推荐补一行）", name)

    if verified_files is None:
        assets, content_hash = [], hashlib.sha256(text.encode())
        for sub in _ASSET_SUBDIRS:
            for asset in sorted((skill_dir / sub).rglob("*")):
                if not asset.is_file() or asset.name.startswith("."):
                    continue
                if not asset.resolve().is_relative_to(skill_dir.resolve()):
                    log.warning("Skill asset outside bundle at %s", skill_dir)
                    return None
                rel = asset.relative_to(skill_dir).as_posix()
                assets.append(rel)
                content_hash.update(rel.encode() + b"\0" + hashlib.sha256(asset.read_bytes()).digest())
        revision = content_hash.hexdigest()
    else:
        assets = sorted(set(verified_files) - {"SKILL.md"})
    return Skill(
        verified_assets=verified_files,
        revision=revision or "",
        applies_to_nodes=node_list,
        name=str(name),
        description=description,
        body_markdown=body.strip(),
        applies_when=_as_list(fm.get("applies_when")),
        tools_used=_as_list(fm.get("tools_used")),
        expected_outcome=str(fm.get("expected_outcome") or "").strip(),
        relevant_concepts=_as_list(fm.get("relevant_concepts")),
        status=("proposed" if origin == "library" and fm.get("status") != "deprecated"
                else str(fm.get("status") or "validated")),
        always_load=bool(fm.get("always_load")) and (origin == "framework" or origin.startswith("node:")),
        origin=origin,
        source_dir=str(skill_dir),
        assets=assets,
    )


def discover_skill_folders(parent_dir: Path) -> list[Path]:
    """parent_dir 下所有含 SKILL.md 的直接子目录（不递归二层）。

    跳过 . / __pycache__ / 等。
    """
    if not parent_dir.is_dir():
        return []
    out: list[Path] = []
    for child in sorted(parent_dir.iterdir()):
        if not child.is_dir():
            continue
        if child.name.startswith(".") or child.name.startswith("__"):
            continue
        if (child / "SKILL.md").exists():
            out.append(child)
    return out


def load_skills_in_dir(parent_dir: Path, *, origin: str) -> int:
    """加载 parent_dir 下所有 skill folder。返回加载数。"""
    count = 0
    for folder in discover_skill_folders(parent_dir):
        skill = load_skill_from_folder(folder, origin=origin)
        if skill is not None:
            register_skill(skill)
            count += 1
    return count


# ── Bootstrap 入口 ──────────────────────────────────────────────────────────

def load_all_skills(framework_root: Path | None = None) -> dict[str, int]:
    """扫所有 skill 来源并加载进 registry。

    不同来源的同名技能独立注册，按限定 ID 读取。
      1. shared/skills/*/SKILL.md          → origin=framework
      2. nodes/*/skills/*/SKILL.md         → origin=node:<name>
      3. $HARNESS_FRAMEWORK_ORG_HOME 或 $HARNESS_FRAMEWORK_HOME/org/skills/*/SKILL.md
                                            → origin=imported

    返回 {source: count} 统计。
    """
    if framework_root is None:
        framework_root = Path(__file__).resolve().parent.parent
    counts: dict[str, int] = {}

    # 1. shared/skills/
    shared_skills = framework_root / "shared" / "skills"
    counts["framework"] = load_skills_in_dir(shared_skills, origin="framework")

    # 2. nodes/*/skills/
    nodes_dir = framework_root / "nodes"
    nodes_total = 0
    if nodes_dir.is_dir():
        for node_dir in sorted(nodes_dir.iterdir()):
            if not node_dir.is_dir():
                continue
            ndir = node_dir / "skills"
            n = load_skills_in_dir(ndir, origin=f"node:{node_dir.name}")
            nodes_total += n
    counts["node_local"] = nodes_total

    # 3. org/skills/
    from core.paths import home as _root  # 「根在哪」一处回答（含 Windows 分支）

    home = _root()
    org_home = Path(os.getenv(
        "HARNESS_FRAMEWORK_ORG_HOME",
        str(home / "org"),
    ))
    org_skills = org_home / "skills"
    counts["imported"] = load_skills_in_dir(org_skills, origin="imported")

    log.info("Skills loaded: %s", counts)
    return counts
