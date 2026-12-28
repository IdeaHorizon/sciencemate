"""收尾时，交付物清单由**框架**递到调度器手上。

## 缺口（wangd 2026-08-23）

「你哪怕出了一篇论文、搞定了之后，调度器到最后是不是得给用户一个明确的答复
啊？说你的要求已经做完了、做了什么、怎么做的、输出有哪些，然后把这个 PDF、
这个图片摆出来。现在是没有这一套。」

查下来确实没有。机械的只有**否定门**（`core/closure.py`：没闭环不许说"完成"，
并把 run 降级 incomplete，issue #221）。做完之后要不要汇报、汇报什么、把产物
摆不摆出来 —— 全在 prompt 的自觉里，没有义务项也没有校验。

实测三种失败各不相同：v27 自己写了一份不错的（但产物是纯文本路径，点不开）、
v28 报了 completed 却根本没冻结（"做完"≠"交付了"）、v29 卡死一个字都没有。

## 分工

**机械可判的归框架**：这个项目有哪些冻结交付物、它们在盘上哪个路径、收尾正文
里有没有把它们摆成用户点得开的形状 —— 这三件事框架全都数得出来，不该让模型
去回忆或猜（[[框架在制造症状]]）。

**语义判断归模型**：汇报怎么写、哪些值得强调、结论如何措辞 —— 框架不碰。

所以本模块只做一件事：把清单**递到手上**，和 PR#634「审查意见机械送达决策方」
同一条路子 —— 送达不设门，决定权仍在模型。

## 为什么路径必须是工作区相对的

对话里的 `![](路径)` / `[](路径)` 只对**工作区相对路径**放行
（`platform/frontend/.../workspace-target.ts`）：绝对路径、外部 URL、协议相对
URL 一律退回成纯文本。那不是格式讲究，是零点击外泄的防线。

而真产物里恰恰有绝对路径 —— 真样本：frozen manuscript 的
`metadata.pdf_path` 是
`/Users/…/project_worktrees/<pid>/<sid>/writing/latex_build/…/main.pdf`。
直接抄进正文，渲染层会拒，用户看到的还是一串点不开的字符。所以这里**一律
相对化**，落在工作区外的直接丢弃。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path


#: 一次最多列多少件。清单是给人看的收尾说明，不是账本导出。
MAX_LISTED = 12

#: 每件产物最多带几个伴随文件（PDF / 图 / bundle）。
MAX_COMPANIONS = 6


#: 收集阶段的硬上限（防 metadata 异常膨胀）。排序截断用的是 MAX_COMPANIONS。
_COLLECT_CEILING = 64

#: 伴随文件按「对读者的可呈现性」排序，**不是**按遍历顺序。
#:
#: 2026-08-23 真产物实测（RW_FPT manuscript v4）：按遍历顺序取前 6，选出来的是
#: main.pdf / main_clean.pdf / bundle.zip / main.tex / frontmatter.tex /
#: abstract.tex —— 而两张真正该摆给用户看的图
#: （fig1_tail_loglog.png / fig2_mean_truncation.png）被 tex 碎片挤掉了。
#: 拿 dict 迭代顺序当重要性，和当初 orientation 拿字母序当重要性是同一个错。
#:
#: 排序而不是**排除**：`.tex` 不该硬拦（有人就是想看源码），只是排在后面。
#: 名单式排除会漏新格式，排序不会 —— 未知扩展名落在最后一档，仍然可达。
_PRESENTABILITY = (
    (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"),   # 能直接画进对话
    (".pdf",),                                            # 点开就能读
    (".zip", ".tar", ".gz", ".csv", ".xlsx"),             # 拿得走的成品
)


def _presentability_rank(path: str) -> tuple[int, str]:
    suffix = Path(path).suffix.lower()
    for rank, group in enumerate(_PRESENTABILITY):
        if suffix in group:
            return (rank, path)
    return (len(_PRESENTABILITY), path)


@dataclass
class Deliverable:
    """A submitted or legacy frozen output and its actual companion files."""
    artifact_id: str
    version: int
    path: str                     # 工作区相对
    node: str
    frozen_at: str
    companions: list[str] = field(default_factory=list)   # 工作区相对
    quality_status: str = ""
    delivery_basis: str = "frozen"
    content_revision: str = ""
    independent_review: str = ""

    @property
    def all_paths(self) -> list[str]:
        return [self.path, *self.companions]


def _relative_to_workspace(raw: str, workspace: Path,
                          bases: tuple[Path, ...] = ()) -> str | None:
    """把任意路径字符串归一成工作区相对路径；落在工作区外 → None。

    ## 三种真实形状都要能收（2026-08-23 实测，不是推演）

        绝对         metadata.pdf_path = "/Users/…/writing/latex_build/…/main.pdf"
        工作区相对   账本里的 path = "paper/manuscript__x.tex"
        **节点相对** clean_results 的 figure = "runtime/clean/fig1_tail_loglog.png"

    第三种是最容易漏的一种：产物记的路径相对于**它自己所在的节点目录**
    （这里是 `experiments/`）。只按工作区根解析，那两张真正该摆给用户看的图
    就永远找不到 —— 而"把图片摆出来"正好是这件事的一半。

    `bases` 是除工作区根之外还要试的基准目录，按顺序取第一个命中的。
    """
    value = (raw or "").strip()
    if not value or "\n" in value:
        return None
    candidate = Path(value)
    root = workspace.resolve()
    if candidate.is_absolute():
        tries = [candidate]
    else:
        tries = [workspace / candidate] + [base / candidate for base in bases]
    for attempt in tries:
        try:
            rel = attempt.resolve().relative_to(root)
        except (ValueError, OSError):
            continue
        text = rel.as_posix()
        # 平台记账目录不是给人看的交付物
        if not text or text.startswith(".git/") or text.startswith(".research/"):
            return None
        # `exists()` 不是无害的：它是一次真的 `stat()`，可以按 errno 抛出来
        # （#972 的现场是 ENAMETOOLONG）。上面那个 try 只包住了 resolve，
        # 这一句露在外面 —— 一个坏候选就能把整个项目的产出页打成 500。
        # 探到底是什么错不重要，重要的是**探不动就当没命中**，别往上抛。
        try:
            hit = attempt.exists()
        except OSError:
            continue
        if hit or not bases:
            # 有 bases 时要求"真的存在"才算命中，否则第一个基准会无条件吞掉
            # 后面的候选（工作区根下同名文件不存在，却仍返回一个死路径）。
            return text
    return None


#: 一个字符串里可能藏着路径的片段。
#:
#: 2026-08-23 Buffon 课题实测：图**确实**记在冻结产物的 metadata 里，但记成了
#: 带说明的句子，整串不是路径 ——
#:
#:     "runtime/out/convergence.png (log-log, 9 点 chi2 CI 误差线, OLS 线, …)"
#:     "Figure 1: convergence.png (300dpi, Chinese labels)"
#:
#: 只把**整个字符串**当路径试，这个课题的唯一一张图就一件都找不到。而"把图片
#: 摆出来"正好是用户要的一半。两个真项目两种写法，说明 metadata 里的路径本来
#: 就没有统一格式 —— 判据得能从散文里把路径捞出来。
#:
#: 误报不用怕：捞出来之后还要过"**这个文件在工作区里真的存在**"这一关。
#: 捞错的字符串命中不了真文件；碰巧命中的，那就是一个真文件。
_PATH_IN_PROSE = __import__("re").compile(r"[\w][\w./\-]*\.[A-Za-z0-9]{1,6}")

#: 一个字符串里最多试几个候选（防病态长文本把扫描拖垮）。
_MAX_CANDIDATES_PER_STRING = 8

#: 一段路径分量的字节上限。POSIX `NAME_MAX` 在 Linux/macOS 上都是 255；
#: 超过这个长度的字符串**不可能**是盘上任何一个文件名，连试都不该试。
#:
#: 这不是性能优化，是 #972：`_relative_to_workspace` 会把候选拼到工作区上
#: 调 `stat()`，而一整段中文业务 summary 当候选时，Linux 上直接
#: `OSError: [Errno 36] File name too long` —— 于是一个坏字段把整个项目的
#: `/catalog` 打成 500。**注意这条闸在 macOS 上看不出效果**：本机 Python 的
#: `Path.exists()` 把这个 errno 吞掉返回 False，现场是 Linux 后端才炸。
#: 所以判据不能落在"会不会抛"上，要落在"这个字符串有没有被交出去 stat"上。
_NAME_MAX_BYTES = 255


def _is_statable(candidate: str) -> bool:
    """这个字符串有没有资格被拿去 stat —— 任何一段超过 NAME_MAX 就没有。

    比长度用**字节**不用字符：NAME_MAX 是字节数，一个中文字 UTF-8 占 3 字节，
    按字符比会把 85 个汉字以上的串放过去（那正是 #972 的现场）。
    """
    for part in candidate.replace("\\", "/").split("/"):
        if len(part.encode("utf-8", "surrogatepass")) > _NAME_MAX_BYTES:
            return False
    return True


def _path_candidates(value: str) -> list[str]:
    """从一个字符串里取出所有可能是路径的写法，整串优先。

    **仍然是扫值，不是查字段名单**（见 `_companions_of` 的说明）：写死
    `("pdf_path", "figure_paths", …)` 就是名单式护栏，新加的键默认漏过。
    这里只加了一道机械闸 —— 不可能是文件名的字符串不交出去 stat。
    """
    text = (value or "").strip()
    if not text:
        return []
    out = [text] if _is_statable(text) else []
    if len(text) < 4096:
        for match in _PATH_IN_PROSE.finditer(text):
            token = match.group(0)
            if token != text and token not in out and _is_statable(token):
                out.append(token)
                if len(out) > _MAX_CANDIDATES_PER_STRING:
                    break
    return out


def _companions_of(record_path: Path, metadata: dict | None, workspace: Path) -> list[str]:
    """产物 metadata 里指到的、**盘上真的存在**的文件。

    判据是"扫值"，不是"查一份键名单"：写死 `("pdf_path", "figure_paths", …)`
    就是名单式护栏，新加的键默认漏过而且没人会发现
    （[[护栏要扫盘，不要写名单]]）。这里只问一件事 ——
    **这个字符串是不是一个落在工作区里、盘上存在的文件**。
    """
    found: list[str] = []
    seen: set[str] = set()
    # 产物记的相对路径可能以**它自己的节点目录**为基准（真实形状，见
    # `_relative_to_workspace` 的说明）。记录正文就在节点目录下，所以节点目录
    # 是它的父目录。
    node_dir = Path(record_path).parent

    def walk(node: object, depth: int = 0) -> None:
        # 这里**不能**按 MAX_COMPANIONS 提前收手：先收齐再排序再截断。
        # 按遍历顺序截断 = 谁先被 dict 迭代到谁入选，与"对读者有多大用"无关。
        if len(found) >= _COLLECT_CEILING or depth > 6:
            return
        if isinstance(node, str):
            for candidate in _path_candidates(node):
                rel = _relative_to_workspace(candidate, workspace, bases=(node_dir,))
                if rel and rel not in seen and (workspace / rel).is_file():
                    seen.add(rel)
                    found.append(rel)
        elif isinstance(node, dict):
            for value in node.values():
                walk(value, depth + 1)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value, depth + 1)

    walk(metadata if isinstance(metadata, dict) else {})
    found.sort(key=_presentability_rank)
    return found[:MAX_COMPANIONS]


def frozen_deliverables(workspace: Path | None, *, task=None, for_reply=False,
                        producers: set[str] | None = None) -> list[Deliverable]:
    """Compatibility name: current registered outputs and legacy frozen deliveries."""
    if workspace is None or not workspace.is_dir():
        return []
    from core.catalog import build
    out: list[Deliverable] = []
    for entry in build(workspace):
        if not entry.is_deliverable and entry.delivery_basis != "frozen":
            continue
        # Frozen logs and working records remain searchable in the catalog.
        # An automatic reply link must point to a reader-facing deliverable.
        if for_reply and not entry.is_deliverable:
            continue
        if producers is not None and entry.produced_by_run_id not in producers:
            continue
        if task is not None:
            from core.research_deadline import _issued_by_this_task
            try:
                if not _issued_by_this_task(task, entry):
                    continue
            except (OSError, ValueError, TypeError, KeyError):
                continue
        item = Deliverable(
            artifact_id=entry.artifact_id, version=entry.version, path=entry.record_path,
            node=entry.owner_node, frozen_at=entry.frozen_at,
            quality_status=entry.quality_status, delivery_basis=entry.delivery_basis,
            content_revision=entry.content_revision, independent_review=entry.independent_review,
        )
        item.companions = entry.files
        out.append(item)
    if not for_reply:
        out.sort(key=lambda d: (d.frozen_at, d.artifact_id))
    return out


def _markdown_targets(text: str) -> set[str]:
    """正文里 `[..](target)` / `![..](target)` 的全部 target。

    只认这一种形状是**故意**的：这正是渲染层会当成文件处理的那一种。
    路径被当普通文字提了一嘴（v27 的收尾汇报就是这样）不算"摆出来了"——
    用户点不开它（[[断言文案还在≈什么都没断言]]）。
    """
    return {m.group(1).strip() for m in re.finditer(r"!?\[[^\]]*\]\(([^)\s]+)\)", text or "")}


#: 用户点不开的前缀：run 的运行时目录（草稿、scratch、transcript）。
#: 判据只认这一个前缀 —— `.research/` 下别的东西（账本、会话记账）也不是给
#: 用户看的，但模型不会把它们摆进对话；真出现过的是 scratch 里的图。
_UNPRESENTABLE_PREFIXES = (".research/",)


def unpresentable_targets(text: str) -> list[str]:
    """正文里摆成可点形状、但落在运行时目录里的路径 —— 用户点开是 404 或废纸。

    调度器的草稿落 run 目录 `scratch/`（它没有私人抽屉），要给用户看的东西必须
    先入档：写进 `project/notes/…`、或 `save_artifact`。呈现即入档不是文案，
    是这里的判据：这些路径出现在交出去的正文里，收尾闸就把话递回去。
    """
    return sorted(
        target for target in _markdown_targets(text)
        if target.startswith(_UNPRESENTABLE_PREFIXES)
    )


def render_unpresentable(targets: list[str]) -> str:
    lines = "\n".join(f"  · {target}" for target in targets)
    return (
        "📎 呈现即入档：你刚才摆进正文的这些路径在 run 的运行时目录里，用户点不开，"
        "而且随这个 run 一起消失：\n\n"
        + lines
        + "\n\n先把它们放进研究记录再摆出来：\n"
        "  · 文件（图 / PDF / 表）：`write_file` 或 `run_bash cp` 到 "
        "`project/notes/<文件名>`，正文里写 `notes/<文件名>`\n"
        "  · 文字结论：`save_artifact`，或写 `project/notes/<名字>.md`\n"
        "草稿留在 scratch 里没问题 —— 只有给用户看的那几件要入档。"
    )


def unpresented(deliverables: list[Deliverable], text: str) -> list[Deliverable]:
    """哪些交付物在这段正文里**没有**被摆成可点的形状。

    一件产物只要它自己或它的任一伴随文件被摆出来了，就算交代过了 —— 论文的
    可点入口是 PDF，不是那份 json；要求两个都摆是无意义的形式主义。
    """
    targets = _markdown_targets(text)
    return [d for d in deliverables if not (targets & set(d.all_paths))]


def render(missing: list[Deliverable], *, total: int) -> str:
    """递给模型的清单。全部来自扫盘，一个字不是模型自报的。"""
    lines: list[str] = []
    for item in missing[:MAX_LISTED]:
        head = f"  · {item.artifact_id} (v{item.version}"
        if item.content_revision:
            head = (f"  · {item.artifact_id} (稿件内容 {item.content_revision.removeprefix('sha256:')[:12]}，"
                    f"登记记录 v{item.version}")
        if item.node:
            head += f"，由 {item.node} 提交" if item.delivery_basis == "registered" else f"，{item.node} 签的"
        if item.quality_status:
            head += f"，{item.quality_status}"
        lines.append(head + ")")
        for path in [item.path, *item.companions]:
            lines.append(f"      {path}")
    more = len(missing) - MAX_LISTED
    if more > 0:
        lines.append(f"  · …另有 {more} 件未列出（清单有上限，不是它们不存在）")
    return (
        f"📦 收尾对账：本项目有 {total} 件已登记或已冻结的交付物，其中 "
        f"{len(missing)} 件你刚才那段收尾汇报里没有摆出来。\n\n"
        + "\n".join(lines)
        + "\n\n"
        "路径是框架扫盘现算的，可以直接用。把该给用户看的那几件摆进正文：\n"
        "  · 图片：`![说明](路径)` —— 直接画在对话里\n"
        "  · PDF / 其它文件：`[说明](路径)` —— 用户点开进右栏\n"
        "只收**工作区相对路径**（上面这些就是）；绝对路径和外部 URL 会被渲染层\n"
        "拒掉，写了等于没写。\n\n"
        "顺带把这次交付说清楚：用户当初要的是什么、你做了什么、怎么做的、\n"
        "结论是什么、哪些**没**做到。\n\n"
        "⚠️ 这不是门禁：要不要摆、摆哪几件、怎么写，你自己定 —— 有的产物\n"
        "（中间态的 prereg、给审稿看的草稿）本来就不该往用户面前推。框架只负责\n"
        "让你**看得见有这些东西**，不让「忘了」和「不打算给」长成一个样子。"
    )



def existing_output_files(items, *, workspace: Path | None, run_root: Path | None) -> list[dict]:
    """Project precise runtime-observed files, without selecting scientific quality.

    The source is an existing native observation, not a project-wide PDF scan.
    Missing files or changed hashes invalidate a version claim, never completion.
    """
    from core.secrets import is_sensitive_path
    roots = [Path(root).resolve() for root in (workspace, run_root) if root is not None]
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("kind") not in {"source", "pdf"}:
            continue
        raw = item.get("path")
        if not isinstance(raw, str) or not raw:
            continue
        path = Path(raw)
        if not path.is_absolute():
            anchor = workspace or run_root
            if anchor is None:
                continue
            path = Path(anchor) / path
        try:
            path = path.resolve()
            if (not roots or not any(path.is_relative_to(root) for root in roots)
                    or not path.is_file() or is_sensitive_path(path)):
                continue
            actual = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
            expected = item.get("sha256")
            expected = ("sha256:" + expected if isinstance(expected, str)
                        and len(expected) == 64 else expected)
            current = bool(item.get("current")) and actual == expected
            display = (path.relative_to(Path(workspace).resolve()).as_posix()
                       if workspace is not None and path.is_relative_to(Path(workspace).resolve()) else str(path))
            out.append({"path": display, "sha256": actual, "kind": item["kind"],
                        "current": current,
                        "basis": str(item.get("basis") or "observed_file")[:120] if current else "observed_file",
                        **({"observed_before_sha256": expected} if isinstance(expected, str) and expected != actual else {})})
        except (OSError, ValueError, RuntimeError):
            continue
    return out


def observed_run_files(run_root: Path, workspace: Path | None = None) -> list[dict]:
    """Read the latest native Writing output observation from its original run."""
    latest = []
    try:
        with (Path(run_root) / "transcript.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("event") == "writing_delivery_observed":
                    latest = event.get("available_files") or []
    except OSError:
        return []
    return existing_output_files(latest, workspace=workspace, run_root=Path(run_root))


def _reply_observations(state, submission) -> tuple[list[dict], set[str]]:
    """Collect pending observations and this submission's producers in one pass.

    A presentation is a display boundary, not a delivery/quality registry. Old
    files stay readable; a new child or changed file observation can be shown.
    """
    producers = {state.run_id} if getattr(state, "run_id", None) else set()
    root = getattr(state, "root", None)
    if root is None:
        return [], producers
    workspace = getattr(state, "project_worktree", None)
    workspace = Path(workspace) if workspace is not None else None
    pending: dict[str, dict] = {}
    shown: dict[str, tuple] = {}

    def identity(item):
        return (item.get("sha256"), item.get("current"), item.get("basis"), item.get("origin_run_id"))

    try:
        with (Path(root) / "transcript.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("event") == "observed_output_links_presented":
                    for item in [*(event.get("files") or []), *(event.get("covered_by_submission") or [])]:
                        if isinstance(item, dict) and isinstance(item.get("path"), str):
                            shown[item["path"]] = identity(item)
                    # Pre-extension events with paths only still establish the
                    # display boundary. No file version is invented for them.
                    pending.clear()
                    continue
                if event.get("event") == "writing_delivery_observed":
                    origin_run_id = getattr(state, "run_id", Path(root).name)
                    items = existing_output_files(event.get("available_files") or [],
                        workspace=workspace, run_root=Path(root))
                elif event.get("event") == "subagent_call_end":
                    # Paths were projected from this accepted child's original
                    # observation, never inferred from arbitrary model prose.
                    child_root = event.get("child_state_dir")
                    child_id = event.get("child_run_id")
                    owner = event.get("work_submission_id") or event.get("submission_id")
                    if owner == submission and isinstance(child_id, str):
                        producers.add(child_id)
                    origin_run_id = child_id
                    child_root = (Path(child_root) if isinstance(child_root, str)
                                  and isinstance(child_id, str) and Path(child_root).name == child_id else Path(root))
                    items = existing_output_files(event.get("observed_files") or [],
                        workspace=workspace, run_root=child_root)
                else:
                    continue
                for item in items:
                    item = {**item, "origin_run_id": origin_run_id}
                    if shown.get(item["path"]) != identity(item):
                        pending[item["path"]] = item
    except OSError:
        pass
    return list(pending.values()), producers


def _linked_manuscript_versions(workspace: Path, targets: set[str], *, review_notes=None,
                                aliases=None, pinned=None, pairs=None) -> tuple[set[str], set[tuple[str, str]]]:
    """Resolve explicitly linked PDF/source pairs to their manuscript lineage.

    Older registered snapshots remain reachable through history. The working PDF
    is an alias only when its path and actual bytes match the selected version.
    """
    from core.artifact_delivery import SUBMISSION_FIELD, submission_receipt_errors
    from core.ledger import workspace_store

    selected = set()
    covered = set()
    if not targets:
        return selected, covered
    from core.review_observations import manuscript_review_history, manuscript_review_status, review_status_text
    store = workspace_store(workspace)
    heads = store.heads()
    reviews = None
    for head in heads.values():
        if head.artifact_type != "manuscript":
            continue
        submissions = [row for row in head.saves if row.get("produced_by_node_type") == "writing"
                       and isinstance(row.get("metadata", {}).get(SUBMISSION_FIELD), dict)
                       and isinstance(row["metadata"].get("delivery_snapshot"), dict)]
        for row in reversed(submissions):
            meta = row["metadata"]
            pair = (meta.get("pdf_path"), meta.get("source_bundle_path"))
            outputs = meta["delivery_snapshot"].get("working_outputs") or {}
            linked = set(targets)
            verified = {}
            # A convenience copy can stand in for its snapshot only while the
            # two hashes still agree. Never identify versions by filename.
            for field in ("pdf", "source_bundle"):
                key = field + "_path"
                alias = outputs.get(key) if isinstance(outputs, dict) else None
                if (not isinstance(alias, dict) or not isinstance(alias.get("path"), str)
                        or alias["path"] not in targets
                        or not meta.get(key) or alias.get("sha256") != meta.get(field + "_sha256")):
                    continue
                checked = existing_output_files([{**alias, "kind": "pdf" if field == "pdf" else "source",
                                                  "current": True}], workspace=workspace, run_root=None)
                if checked and checked[0]["current"]:
                    linked.add(meta[key])
                    verified[alias["path"]] = meta[key]
            if not any(isinstance(path, str) and path in linked for path in pair):
                continue
            if submission_receipt_errors(meta, row["sha256"], row["produced_by_node_type"]):
                continue
            # Notes and editable working copies have their own version status.
            # The claim made here is only about the two linked files.
            pair_files = existing_output_files([
                {"kind": kind, "path": meta.get(field + "_path"), "sha256": meta.get(field + "_sha256"),
                 "current": True} for kind, field in (("pdf", "pdf"), ("source", "source_bundle"))
            ], workspace=workspace, run_root=None)
            if pinned is not None:
                snapshot = meta["delivery_snapshot"].get("root")
                for alias, path in verified.items():
                    if (isinstance(snapshot, str) and snapshot
                            and not Path(path).is_absolute() and ".." not in Path(path).parts
                            and Path(path).is_relative_to(snapshot)
                            and any(item["current"] and item["path"] == path for item in pair_files)):
                        pinned.setdefault(alias, path)
            if aliases is not None:
                aliases.update(item["path"] for item in pair_files if item["current"] and item["path"] in linked)
            if (review_notes is not None and pair[0] in linked
                    and any(item["path"] == pair[0] and item["current"] for item in pair_files)):
                if reviews is None:
                    reviews = manuscript_review_history(store, heads)
                observed = reviews.get((head.artifact_id, row["version"], row["sha256"]), [])
                review = review_status_text(manuscript_review_status(meta, observed))
                review_notes.append(f"{head.name or head.artifact_id} v{row['version']} · {review}")
            if len(pair_files) != 2 or not all(item["current"] for item in pair_files):
                continue
            if pairs is not None:
                pairs.append((head.artifact_id, pair))
            if not all(path in linked for path in pair):
                continue
            selected.add(head.artifact_id)
            for old in submissions:
                previous = old["metadata"]
                if old is not row and submission_receipt_errors(previous, old["sha256"], old["produced_by_node_type"]):
                    continue
                snapshot_root = previous["delivery_snapshot"].get("root")
                for kind in ("pdf", "source"):
                    path = previous.get(kind + "_path")
                    digest = previous.get(kind + "_sha256")
                    if (isinstance(path, str) and isinstance(digest, str) and isinstance(snapshot_root, str)
                            and snapshot_root and Path(path).is_relative_to(snapshot_root)):
                        covered.add((path, digest))
            snapshot = meta["delivery_snapshot"]
            alias = outputs.get("pdf_path") if isinstance(outputs, dict) else None
            if isinstance(alias, dict) and isinstance(alias.get("path"), str) and alias.get("sha256") == meta["pdf_sha256"]:
                covered.add((alias.get("path"), alias["sha256"]))
            for source in snapshot.get("source_files") or []:
                if (isinstance(source, dict) and source.get("snapshot_path") == meta.get("source_path")
                        and source.get("sha256") == meta.get("source_sha256") and isinstance(source.get("path"), str)
                        and isinstance(source.get("sha256"), str)):
                    covered.add((source["path"], source["sha256"]))
            break
    return selected, covered


def _working_pdf_registration_note(workspace, targets) -> str:
    """Disclose a missing author receipt for the actual linked working PDF."""
    from core.artifact_delivery import submission_receipt_errors
    from core.ledger import workspace_store

    path = "paper/manuscript.pdf"
    if workspace is None or path not in targets:
        return ""
    files = existing_output_files([{"kind": "pdf", "path": path}], workspace=workspace, run_root=None)
    if not files or files[0]["path"] != path:
        return ""
    for head in workspace_store(workspace).heads().values():
        if head.artifact_type != "manuscript":
            continue
        # The linked bytes may match an earlier submission, including receipts
        # that predate immutable source bundles.
        for row in head.saves:
            if (row.get("produced_by_node_type") == "writing"
                    and row["metadata"].get("pdf_sha256") == files[0]["sha256"]
                    and not submission_receipt_errors(row["metadata"], row["sha256"], "writing")):
                return ""
    return "主稿登记核对：已保存工作 PDF，项目中未查到与这份 PDF 同版的作者提交回执。"


def _primary_paths(item: Deliverable) -> list[str]:
    """One readable entry point and its source bundle, never all metadata paths."""
    paths = item.companions or [item.path]
    if item.node == "writing":
        pdf = next((p for p in paths if p.lower().endswith(".pdf")), None)
        bundle = next((p for p in paths if p.lower().endswith(".zip")), None)
        if pdf or bundle:
            return [p for p in (pdf, bundle) if p]
    elif item.path.lower().endswith((".md", ".pdf")):
        # Reports can cite other research files. Their own text is the result.
        return [item.path]
    return paths[:1]


def _registered_reply(state, workspace, text, links, *, complete, producers):
    from core.review_observations import review_status_text

    review_notes = []
    aliases = set()
    pinned = {}
    pairs = []
    selected, covered = _linked_manuscript_versions(
        workspace, links, review_notes=review_notes, aliases=aliases, pinned=pinned, pairs=pairs)
    if pinned:
        # Only rewrite actual Markdown links, after verifying BOTH copies against
        # the author's submission receipt. A working path alone is not a version.
        text = re.sub(r"(!?\[[^\]]*\]\()([^)\s]+)\)",
                      lambda match: match[1] + pinned.get(match[2], match[2]) + ")", text)
        links = _markdown_targets(text)
    # A single explicit link selects its own revision, even when a newer
    # submission exists. Never join a working alias to a different revision.
    for artifact_id, pair in pairs:
        if not links.intersection(pair) or links.issuperset(pair):
            continue
        missing = [path for path in pair if path not in links]
        lines = ["**主要文件**", *(f"- [{Path(p).name}]({p})" for p in missing)]
        text = text.rstrip() + "\n\n" + "\n".join(lines)
        links.update(missing)
        state.append_transcript("closing_manifest_presented", artifact_ids=[artifact_id], paths=missing)
        selected, covered = _linked_manuscript_versions(workspace, links, review_notes=review_notes)
    # A damaged historical export cannot be repaired by appending a
    # different revision from the head of the ledger.
    historical = any(p.startswith("paper/deliveries/") and p.lower().endswith((".pdf", ".zip"))
                     for p in links)
    if complete and not selected and not pairs and not historical:
        task = state if getattr(state, "research_deadline", None) else None
        files = frozen_deliverables(workspace, task=task, for_reply=True,
                                    producers=None if task else producers)
        # Choose BEFORE checking what is missing. A second pass must not
        # promote the next dozen ledger entries after the main one is linked.
        if files:
            item = files[0]
            missing = [p for p in _primary_paths(item) if p not in links and p not in aliases]
            if missing:
                lines = ["**主要文件**", *(f"- [{Path(p).name}]({p})" for p in missing)]
                selected, covered = _linked_manuscript_versions(
                    workspace, links.union(missing), review_notes=review_notes)
                # Keep the author stage separate from independent review.
                # A verified PDF already gets an exact-version note below.
                stage = str(item.quality_status or "").replace("\n", " ")[:80]
                facts = [f"作者标记 {stage}"] if stage and stage != "ready" else []
                if item.independent_review and item.artifact_id not in selected and not review_notes:
                    facts.append(review_status_text(item.independent_review))
                if item.delivery_basis == "frozen":
                    facts.append("登记不表示科学审读通过")
                if facts:
                    lines[-1] += f"（{'，'.join(facts)}）"
                text = text.rstrip() + "\n\n" + "\n".join(lines)
                state.append_transcript("closing_manifest_presented",
                                        artifact_ids=[item.artifact_id], paths=missing)
    for note in dict.fromkeys(review_notes):
        if note not in text:
            text = text.rstrip() + "\n\n" + note
    return text, covered


def append_to_reply(state, text: str) -> str:
    """Project observed deliveries and registered final files for the settled turn."""
    if not text:
        return text
    try:
        from core.coordinator_turn import completed, current
        receipt = current(state)
        complete = completed(state) and (receipt.get("delivery") or getattr(state, "research_deadline", None))
        submission = receipt.get("submission") or getattr(state, "submission_id", None)
        known, producers = _reply_observations(state, submission)
        covered = set()
        links = _markdown_targets(text)
        if getattr(state, "project_worktree", None) is not None and (complete or any(p.lower().endswith((".pdf", ".zip")) for p in links)):
            try:
                text, covered = _registered_reply(
                    state, Path(state.project_worktree), text, links, complete=complete,
                    producers=producers if submission else None)
            except (OSError, ValueError, TypeError):
                pass  # Raw observed file links do not depend on registration/catalog availability.
        presented = _markdown_targets(text)
        acknowledged = [item for item in known if item["path"] in presented]
        unlinked = [item for item in known if item["path"] not in presented]
        superseded = [item for item in unlinked if (item["path"], item["sha256"]) in covered]
        observed = [item for item in unlinked if (item["path"], item["sha256"]) not in covered][:MAX_LISTED]
        body_version_notes = [item for item in acknowledged if not item.get("current")]
        if body_version_notes:
            notes = ["文件版本观察："]
            for item in body_version_notes:
                detail = "文件字节已变化；尚未核实同版" if item.get("observed_before_sha256") else "尚未核实同版"
                notes.append(f"- `{item['path']}`：{detail}。")
            text = text.rstrip() + "\n\n" + "\n".join(notes)
        if observed:
            lines = ["实际稿件文件（文件可用不表示科学审读或投稿通过）："]
            for item in observed:
                note = ("（文件字节已变化；尚未核实同版）" if item.get("observed_before_sha256") else
                        "（尚未核实同版）" if not item.get("current") else "")
                lines.append(f"- [{Path(item['path']).name}]({item['path']}){note}")
            text = text.rstrip() + "\n\n" + "\n".join(lines)
            acknowledged.extend(observed)
        if acknowledged or superseded:
            # A model-authored link counts as actual presentation too. Reuse
            # the same existing event rather than asking it to repeat a file.
            state.append_transcript("observed_output_links_presented",
                paths=[item["path"] for item in acknowledged],
                covered_by_submission=superseded,
                files=[{key: item.get(key) for key in ("path", "sha256", "current", "basis", "origin_run_id")}
                       for item in acknowledged])
        unavailable = unpresentable_targets(text)
        note = "框架记录：部分链接仍指向运行缓存，尚未登记为持久交付文件。"
        if unavailable and note not in text:
            text = text.rstrip() + "\n\n" + note + "\n" + "\n".join(f"- `{path}`" for path in unavailable[:20])
            state.append_transcript("presentation_links_unavailable", targets=unavailable[:20])
        registration = _working_pdf_registration_note(getattr(state, "project_worktree", None), _markdown_targets(text))
        if registration and registration not in text:
            text = text.rstrip() + "\n\n" + registration
    except Exception:
        # An observation can fail; it cannot swallow an existing answer.
        pass
    return text
