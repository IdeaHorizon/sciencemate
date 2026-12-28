"""把 Project 仓库与 Session worktree 搬到一个新的数据根，并让库跟着改。

这是**换根的唯一合法出口**。启动闸（`main._refuse_to_serve_where_the_data_is_not`）
在配置的根与库里记录的根不一致时会拒绝启动，并把这条命令报给你 —— 因为除此
之外的"换根"都不是换根，是把数据分裂成两处。

它做四件事，缺一件就是把问题往后挪：

1. 搬目录：`<旧根>/<project_id>` → `<新根>/<project_id>`，仓库与 worktree 都搬。
2. `git worktree repair`：Git 的 worktree 是**双向绝对路径**（worktree 里的
   `.git` 指向仓库的 `worktrees/<id>`，后者的 `gitdir` 又指回来）。只 mv 不
   repair，两边互相指着不存在的路径，`git status` 当场就废。
3. 改写 `sessions.git_worktree_path`：它是"数据当时放在哪"的证据，也是启动闸
   的判据。不改写 = 下次启动照样被拦。
4. 复核：搬完后按新根逐条核对原有工作区地址，全部落在实处才算成功。

用户自选的 Root Folder 保持原位；只把地址索引带到新的应用数据根。

默认 dry-run，`--apply` 才真动。搬之前请先停掉 App Server 与 worker：这个脚本
不会去猜"有没有人正在写"。
"""

import argparse
import json
import asyncio
import shutil
import subprocess
from collections import Counter
from pathlib import Path, PurePosixPath, PureWindowsPath
from uuid import uuid4

from sqlalchemy import text

from app.database import get_session_factory
from app.services.project_locations import ProjectLocations
from app.services.project_repository import GitProjectRepository, get_project_repository
from app.services.research_workspaces import workspace_relocation

LAYOUT = (("project-repositories", "repositories"), ("project-worktrees", "worktrees"))


def _repository_root_beside(worktree_root: Path) -> Path | None:
    """找与这个 worktree 根配对的仓库根。

    两种拼法都得认：`project-repositories`（shared 布局）与
    `project_repositories`（相对默认值那一版在 release 里建出来的）。只认一种
    的后果是搬走 worktree、把仓库留在原地 —— Git 的双向指针当场断掉，而
    `mv` 本身不会报任何错。
    """
    for name in ("project-repositories", "project_repositories"):
        candidate = worktree_root.parent / name
        if candidate.is_dir():
            return candidate
    return None


def _relocated(target_root: Path, recorded_path: str) -> Path:
    """记录的 worktree 路径在新根下的位置：换掉根、**保留最后两段目录名原样**。

    目录名怎么拼是 `project_repository` 的事（POSIX 用 id 原文，Windows 用 sha256 的前 12 位，
    见 `_worktree_dir_name`）；这里不重新算 —— 重算过一次，Windows 上就把 0/1 个会话判成
    "搬完仍然查无此处"（升级彩排抓到的）。路径即身份，身份不变，变的只是根。"""
    # The source platform determines the separator, not the host doing the restore.
    win = PureWindowsPath(recorded_path)
    old = win if win.drive else PurePosixPath(recorded_path)
    parts = (old.parent.name, old.name)
    if any(not name or name in {".", ".."} or Path(name).name != name for name in parts):
        raise ValueError("Invalid recorded worktree path")
    return target_root.joinpath("project-worktrees", *parts)


def _repository_dir_under(target_root: Path, project_id: str) -> Path | None:
    """这个项目的仓库在新根下的目录：id 原文，或 Windows 那种 hash 过的名字 —— 哪个在就是哪个。"""
    import hashlib

    for name in (project_id, hashlib.sha256(project_id.encode("utf-8")).hexdigest()[:12]):
        candidate = target_root / "project-repositories" / name
        if candidate.is_dir():
            return candidate
    return None


def _run(*command: str) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True)


def _link_file(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(text + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _relink_copy(
    repository: Path, old_repository: Path, moved: Path, old: Path, target_root: Path,
) -> None:
    """Rebase only matching Git pointers inside an explicitly copied data root.

    When both originals still exist, some versions of worktree repair accept
    the original .git pointer and report success. Do not let Git repair the
    source installation, or adopt a link from another project.
    """
    root = target_root.resolve()
    if (moved.resolve() != root / moved.relative_to(target_root)
            or repository.resolve() != root / repository.relative_to(target_root)
            or ".." in moved.relative_to(target_root).parts):
        raise SystemExit(f"工作树或仓库路径不属于目标目录：{moved}")
    marker = moved / ".git"
    git_dir = repository.resolve() / ".git"
    if marker.is_symlink() or git_dir.is_symlink():
        raise SystemExit(f"不能通过符号链接修复工作树：{marker}")
    prefix, separator, target = marker.read_text(encoding="utf-8").strip().partition(": ")
    pointer = (moved / target).resolve()
    metadata = git_dir / "worktrees" / pointer.name
    back = metadata / "gitdir"
    previous = old_repository / ".git" / "worktrees" / pointer.name
    if (prefix != "gitdir" or not separator or not target
            or pointer not in (previous.resolve(), metadata)
            or metadata.resolve() != metadata or back.is_symlink()
            or not back.is_file()):
        raise SystemExit(f"无法核实工作树元数据：{marker}")
    common = metadata / (metadata / "commondir").read_text(encoding="utf-8").strip()
    owner = metadata / back.read_text(encoding="utf-8").strip()
    if common.resolve() != git_dir or owner.resolve() not in (
        (old / ".git").resolve(), marker.resolve(),
    ):
        raise SystemExit(f"无法核实工作树反向引用：{back}")
    # The two writes are individually atomic and can be resumed after either.
    if pointer != metadata:
        _link_file(marker, f"gitdir: {metadata.as_posix()}")
    if owner.resolve() != marker.resolve():
        _link_file(back, marker.resolve().as_posix())


async def _recorded_paths() -> list[tuple[str, str, str]]:
    factory = get_session_factory()
    async with factory() as db:
        rows = await db.execute(
            text(
                "SELECT session_id, project_id, git_worktree_path FROM sessions "
                "WHERE archived_at IS NULL AND git_worktree_path IS NOT NULL"
            )
        )
        return [(str(a), str(b), str(c)) for a, b, c in rows.all()]


async def _rewrite(mapping: dict[str, str]) -> int:
    factory = get_session_factory()
    async with factory() as db:
        changed = 0
        for session_id, new_path in mapping.items():
            await db.execute(
                text("UPDATE sessions SET git_worktree_path = :p WHERE session_id = :s"),
                {"p": new_path, "s": session_id},
            )
            changed += 1
        await db.commit()
        return changed


def _move_project(kind_dir: str, project_id: str, source_root: Path, target_root: Path,
                  apply: bool) -> str | None:
    source = source_root / project_id
    target = target_root / project_id
    if not source.exists() and not source.is_symlink():
        return None
    if target.exists() and not target.is_symlink() and source.resolve() == target.resolve():
        return f"    已在位 {kind_dir}/{project_id}"
    if not apply:
        return f"    将搬 {source} → {target}"
    target_root.mkdir(parents=True, exist_ok=True)

    # 软链要按它指向的**真身**处理，别把链本身搬来搬去。两个方向都会遇到：
    #   source 是链：上一轮"临时桥接"在旧根里留下的指路牌；
    #   target 是链：同一次桥接在**新根**里留下的、正指着 source 的那一条 ——
    #     它让 `target.exists()` 为真，看起来像"目标已存在"，实则是同一份数据。
    #     不认这一种，脚本会在自己造的指路牌前止步（8-21 实测差点如此）。
    real = source.resolve()
    if target.is_symlink():
        if target.resolve() == real:
            target.unlink()
        else:
            return f"    ⛔ 目标是指向别处的软链，人工处置：{target} → {target.resolve()}"
    if source.is_symlink():
        source.unlink()
        if real == target:
            return f"    已解桥 {source}（数据本来就在 {target}）"
        shutil.move(str(real), str(target))
    else:
        if target.exists():
            return f"    ⛔ 目标已存在且不同源，人工处置：{target}"
        shutil.move(str(source), str(target))
    return f"    已搬 {source} → {target}"


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--to", required=True, help="新的 PLATFORM_DATA_ROOT（绝对路径）")
    parser.add_argument("--apply", action="store_true", help="真的动手（默认只打印计划）")
    parser.add_argument("--copied", action="store_true",
                        help="数据**已经**整份抄到 --to 了（升级彩排把上一版的数据根抄到新位置时就是这样）："
                             "不搬目录，只 git worktree repair + 改写 sessions.git_worktree_path + 复核")
    args = parser.parse_args()

    target_root = Path(args.to).expanduser()
    if not target_root.is_absolute():
        raise SystemExit(f"--to 必须是绝对路径，收到 {args.to!r}")

    # Explicit folders belong to the user, independently of the app data root.
    # Transfer their index; leave their repositories and session paths in place.
    source_locations = get_project_repository().locations
    custom_roots = source_locations.custom_roots()
    target_locations = ProjectLocations(target_root / "project-repositories")
    for project_id, root in custom_roots.items():
        existing = target_locations.custom_root(project_id)
        if existing is not None and existing != root:
            raise SystemExit(f"目标数据根已有不同的项目地址：{project_id} → {existing}")
    for project_id, root in custom_roots.items():
        print(f"保留根文件夹 {project_id}: {root}")
        if args.apply:
            source_locations.copy_address_to(project_id, target_locations)

    recorded = await _recorded_paths()
    if not recorded:
        print("库里没有任何活跃 Session 的 worktree 记录 —— 无需搬迁。")
        return

    roots = Counter(str(Path(p).parent.parent) for _, _, p in recorded)
    print(f"目标数据根: {target_root}")
    print("库里记录的 worktree 根：")
    for root, count in roots.most_common():
        mark = "（已是目标）" if root == str(target_root / "project-worktrees") else ""
        print(f"  {count:>4} 个会话  {root} {mark}")

    current_repository = get_project_repository()
    modern = {}
    for _, project_id, _ in recorded:
        source = current_repository.project_path(project_id) / ".git/research/workspaces.json"
        copied = target_root / "project-repositories" / project_id / ".git/research/workspaces.json"
        if source.is_file() or copied.is_file():
            modern[project_id] = json.loads((source if source.is_file() else copied).read_text())
    projects = sorted({project_id for _, project_id, _ in recorded} - custom_roots.keys())
    mode = "执行中" if args.apply else "（dry-run，加 --apply 才动手）"
    print(f"\n涉及 {len(projects)} 个 Project。{mode}")

    relocations = {}
    for project_id in projects:
        source_roots = {
            str(Path(p).parent.parent) for _, pid, p in recorded if pid == project_id
        }
        print(f"  {project_id}")
        if project_id in modern:
            data = modern[project_id]
            old_repository = Path(data["project_root"])
            old_worktrees = Path(data["worktree_root"])
            if not args.copied:
                if (
                    old_repository != current_repository.project_path(project_id)
                    or old_worktrees != current_repository.owned_worktrees(project_id, catalogue=data)
                ):
                    raise SystemExit(f"项目目录与安装记录不一致，未搬迁：{project_id}")
                for directory, source in [("project-repositories", old_repository), ("project-worktrees", old_worktrees)]:
                    line = _move_project(directory, source.name, source.parent, target_root / directory, args.apply)
                    if line:
                        print(line)
            if args.apply:
                repository = target_root / "project-repositories" / old_repository.name
                moved_worktrees = target_root / "project-worktrees" / old_worktrees.name
                relocations[project_id] = workspace_relocation(data, repository, moved_worktrees)
                result = _run("git", "-C", str(repository), "worktree", "list", "--porcelain")
                if result.returncode:
                    raise SystemExit(result.stderr)
                for row in result.stdout.splitlines():
                    if not row.startswith("worktree "):
                        continue
                    old = Path(row.removeprefix("worktree "))
                    if args.copied and old.is_relative_to(moved_worktrees):
                        # A previous repair may have moved only the backlink.
                        original = old_worktrees / old.relative_to(moved_worktrees)
                        if old.is_dir():
                            _relink_copy(repository, old_repository, old, original, target_root)
                    elif old.is_relative_to(old_worktrees):
                        moved = moved_worktrees / old.relative_to(old_worktrees)
                        if moved.is_dir():
                            if args.copied:
                                _relink_copy(repository, old_repository, moved, old, target_root)
                                continue
                            repaired = _run("git", "-C", str(repository), "worktree", "repair", str(moved))
                            if repaired.returncode:
                                raise SystemExit(repaired.stderr)
                relocated = GitProjectRepository(target_root / "project-repositories", target_root / "project-worktrees")
                relocated.workspace_catalogue(project_id).refresh_locations()
            continue
        for source_worktree_root in sorted(source_roots):
            if args.copied:
                print(f"    已抄到位（--copied），不搬：{source_worktree_root} → {target_root / 'project-worktrees'}")
                continue
            worktree_root = Path(source_worktree_root)
            repository_root = _repository_root_beside(worktree_root)
            if repository_root is None:
                print(f"    ⛔ 找不到与 {worktree_root} 配对的仓库根，人工处置")
                continue
            for name, kind in LAYOUT:
                src = repository_root if kind == "repositories" else worktree_root
                line = _move_project(name, project_id, src, target_root / name, args.apply)
                if line:
                    print(line)

        if args.apply:
            repository = _repository_dir_under(target_root, project_id)
            if repository is not None:
                for _, pid, path in recorded:
                    if pid != project_id:
                        continue
                    worktree = _relocated(target_root, path)
                    if not worktree.is_dir():
                        continue
                    result = _run("git", "-C", str(repository), "worktree", "repair", str(worktree))
                    status = "ok" if result.returncode == 0 else f"FAILED: {result.stderr.strip()}"
                    print(f"    worktree repair {worktree.name}: {status}")

    if not args.apply:
        print("\n（dry-run 结束，什么都没动。）")
        return

    # Relocate the same evidence as the catalogue. Looking up session_path()
    # here would silently replace an adopted checkout with today's primary.
    mapping = {}
    for session_id, project_id, path in recorded:
        if project_id in custom_roots:
            mapping[session_id] = path
        elif project_id in relocations:
            mapping[session_id] = relocations[project_id](path)
        else:
            mapping[session_id] = str(_relocated(target_root, path))
    changed = await _rewrite(mapping)
    print(f"\n已改写 {changed} 行 sessions.git_worktree_path")

    missing = [p for p in mapping.values() if not Path(p).is_dir()]
    print(f"复核：{len(mapping) - len(missing)}/{len(mapping)} 个会话的 worktree 落在实处")
    if missing:
        print("⛔ 以下会话搬完仍然查无此处 —— 别启动服务，先查：")
        for path in missing[:20]:
            print(f"    {path}")
        raise SystemExit(1)
    print(f"\n完成。把部署的 PLATFORM_DATA_ROOT 设成 {target_root} 再启动。")


if __name__ == "__main__":
    asyncio.run(main())
