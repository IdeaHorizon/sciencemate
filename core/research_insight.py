"""Offer one perspective on an observed change, never a workflow or a verdict."""

from __future__ import annotations

from dataclasses import dataclass

from core.research_learning import digest


@dataclass(frozen=True)
class Lead:
    key: str
    question: str


def question_lead(rows, previous, *, required=()):
    """Repeated words, plan revisions and renaming a source don't create prompts."""
    changed = []
    for key, row in rows.items():
        old = previous.get(key, {})
        if signal(row) != signal(old):
            changed.append(key)
    if not changed:
        return

    # Prefer a live scientific disagreement over a routine new measurement.
    def contrary(key):
        row = rows[key]
        return row["status"] == "refuted" or any(
            x.get("relation") == "challenges" for x in row.get("observations", ())
        )

    key = min(changed, key=lambda k: (k not in required, not contrary(k)))
    row = rows[key]
    signature = digest([key, signal(row)])
    if contrary(key):
        angle = (
            "哪条预测落空最令人意外？把它当作现象来解释，什么条件下它会消失？"
            "排除测量假象后，有没有能改变结果的干预？怎样用对照区分它和最简单的解释？"
        )
    elif row["status"] == "supported":
        angle = (
            "假如最简单的已有解释也能得到这个结果，真正多知道了什么？"
            "也许有值得保留的边界、跨领域联系，或一条更大胆且能被推翻的预测。"
        )
    elif row["status"] == "inconclusive":
        angle = (
            "两种截然不同的解释是否都容得下目前的结果？"
            "可以寻找一个让它们分道扬镳的观测，也可以放下这个问法。"
        )
    elif previous.get(key):
        angle = "这次修正揭示了哪个隐含前提？旧思路中还有什么值得保留？"
    else:
        return
    return Lead(signature, f"围绕 {key[:80]}，{angle}")


def signal(row):
    """A cue uses the evidence identity and judgment, not a measure of quality."""
    return [
        row.get("protocol_version"),
        row.get("status"),
        sorted(set(row.get("evidence_pins", {}).values())),
        sorted({o.get("relation") for o in row.get("observations", ()) if o.get("relation")}),
    ]


def choose(view, seen):
    """Deliver at most one new perspective for a batch, with no review queue."""
    leads = []
    for key, pin in view.get("challenges", {}).items():
        leads.append(
            Lead(
                digest(["challenge", key, pin]),
                f"对 {key[:80]} 的反证可能动摇哪些更早的判断？也可以先尝试推翻这条反证。",
            )
        )
    leads.extend(view[k] for k in ("change", "lead", "line") if view.get(k))
    if paper := view.get("paper"):
        leads.append(
            Lead(
                digest(paper),
                "保留这一版成果。如果从今天的认识重新开题，最想弄明白什么？"
                "原始记录里也许有被论文叙事遮住的意外。无需为延长项目而重写同一稿。",
            )
        )
    selected = next((lead for lead in leads if lead.key not in seen), None)
    return selected, [selected.key] if selected else []


def event_key(view):
    """A changed evidence set can make an earlier, unoffered lead worth surfacing."""
    return digest({k: v.key if isinstance(v, Lead) else v for k, v in view.items()})
