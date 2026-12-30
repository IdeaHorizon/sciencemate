"""Validate the effects of a route against the sender's instruction, before opening any source."""

import re
from pathlib import Path


class ScopeError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


_DENY = (
    r"(?:禁止|不得|不准|不要|不能|严禁|不许|无需|(?<!分)别(?!的)|do not|don't|never|without|不用)"
)
_READ = (
    r"(?:查|看|读|访问|对比|比较|参考|核对|引用|提取|借阅|核实|审阅|分析"
    r"|inspect|read|look|review|compar|check|consult|refer|verify|summari)"
)
_IMPORT = (
    r"(?:用|拷贝|复制|导入|转入|迁入|带入|加到|放到|移入|加入|引入|拿|取"
    r"|copy|use|transfer|import|bring|load)"
)
_OTHER = r"(?:其它|其他|别的|其余|旧|历史|之前|以往|other|previous|old|prior|another)"
_CURRENT = (
    r"(?:新传|新上传|新附件|刚才|刚上传|此次上传|本条(?:消息)?(?:的)?(?:附件|新?上传)"
    r"|(?:这次|本轮|本次)(?:的)?(?:附件|上传|文件|数据)|随附"
    r"|attached|this upload|current attachment)"
)
_BOTH = r"(?:都保留|两个版本|两份|新旧版本|both versions|keep both)"


def clauses(text):
    return re.split(r"[,，。；;！!\n]", text)


def older_version(name, text):
    """Resolve only explicit references to old versions, never the new study's code."""
    for part in clauses(text):
        if name not in part or re.search(_DENY, part, re.I):
            continue
        if re.search(_BOTH, part, re.I):
            return True
        for match in re.finditer(re.escape(name), part):
            prefix = part[: match.start()]
            if re.search(
                r"(?:旧版?|原有|历史|previous|older|old)\s*(?:的|那份)?\s*$", prefix, re.I
            ):
                return True
            if re.search(
                r"(?<![A-Za-z0-9])[A-Za-z]{1,8}[-_]?\d{1,8}\s*(?:中|里|的|上传的|原有的|原来的|'s)?\s*$",
                prefix,
                re.I,
            ):
                return True
    return False


def declined_only(name, text):
    mentions = [part for part in clauses(text) if name in part]
    return bool(mentions) and all(
        re.search(_DENY + ".{0,8}?" + _IMPORT + ".*?" + re.escape(name), part, re.I)
        for part in mentions
    )


def _blocked(text, purpose, name, codes, all_codes):
    # A prohibition on "other studies" cannot negate a positive request for
    # this source. Check the negated object, not the entire sentence.
    for part in clauses(text):
        denial = re.search(_DENY + ".{0,10}?" + purpose, part, re.I)
        if not denial:
            continue
        obj = part[denial.end() :]
        if re.search(_CURRENT, obj, re.I):
            continue
        denied_codes = {
            code
            for code in all_codes
            if re.search(r"(?<![A-Za-z0-9])" + re.escape(code) + r"(?![A-Za-z0-9])", obj, re.I)
        }
        if denied_codes and codes and not denied_codes.intersection(codes):
            continue
        if (
            name in obj
            or Path(name).name in obj
            or any(
                re.search(r"(?<![A-Za-z0-9])" + re.escape(code) + r"(?![A-Za-z0-9])", obj, re.I)
                for code in codes
            )
        ):
            return True
        if re.search(_OTHER, obj, re.I):
            positive = any(
                re.search(purpose, clause, re.I)
                and not re.search(_DENY, clause, re.I)
                and (name in clause or any(c in clause for c in codes))
                for clause in clauses(text)
            )
            if not positive:
                return True
    return False


def _labels(candidate):
    """A title can name a source or filename in addition to its own study code."""
    title = candidate.get("title", "")
    # The short leading code identifies the study. For free-form titles, only
    # use an unambiguous code outside provenance and filename annotations.
    code = r"[A-Za-z]{1,8}[-_]?\d{1,8}(?![A-Za-z0-9]|\.[A-Za-z])"
    main = re.match(r"^\s*(?:(?:研究|项目|代号|study)\s*[:：#]?\s*)?(" + code + ")", title, re.I)
    if main:
        return {main[1]}
    subject = re.split(r"复用|导入|源自|参考|来源|[（(]|from |using ", title, flags=re.I)[0]
    labels = set(re.findall(r"(?<![A-Za-z0-9])" + code, subject))
    return labels if len(labels) == 1 else set()


def check_permissions(choice, text, brief):
    """A model cannot grant itself access by naming a valid but unrelated study."""
    rows = {row["id"]: row for row in brief["candidates"]}
    labels = {key: _labels(row) for key, row in rows.items()}
    named = {
        key
        for key, codes in labels.items()
        if any(
            re.search(r"(?<![A-Za-z0-9])" + re.escape(code) + r"(?![A-Za-z0-9])", text, re.I)
            for code in codes
        )
    }
    all_codes = set().union(*labels.values())
    for transfer, ref in [
        *((False, ref) for ref in choice.references),
        *((True, ref) for ref in choice.materials),
    ]:
        mentioned = ref.workspace_id == brief.get("resolved_mention")
        if (
            mentioned
            and not transfer
            and re.search(
                _DENY
                + r".{0,6}?"
                + _READ
                + r"\s*(?:它|该研究|那项|前者|后者|第|that|it|the (?:former|latter)|"
                + r"(?:阅|取|询)?(?:了|任何文件)?(?:[，。,；;.！!\n]|$))",
                text,
                re.I,
            )
        ):
            raise ScopeError("SOURCE_FORBIDDEN")
        if _blocked(
            text,
            _IMPORT if transfer else _READ,
            ref.name,
            labels.get(ref.workspace_id, ()),
            all_codes,
        ):
            raise ScopeError("SOURCE_FORBIDDEN")
        if (
            named
            and labels.get(ref.workspace_id)
            and ref.workspace_id not in named
            and not mentioned
        ):
            # A current-study comparison may also refer to the current study by pronoun.
            if ref.workspace_id != brief.get("current") or not re.search(
                r"当前|这篇|本研究|这里|这个研究|current|this stud", text, re.I
            ):
                raise ScopeError("SOURCE_MISMATCH")
        if transfer:
            if not re.search(_IMPORT, text, re.I):
                raise ScopeError("IMPORT_NOT_REQUESTED")
            if ref.workspace_id == choice.workspace_id:
                raise ScopeError("SELF_IMPORT")
        elif ref.workspace_id != brief.get("current"):
            if not (
                re.search(_READ, text, re.I)
                or Path(ref.name).name in text
                or choice.action == "read"
                and (
                    ref.workspace_id in named
                    or (
                        mentioned
                        and ref.name in brief.get("resolved_files", ())
                        and re.search(r"多少|什么|哪|呢|[?？]|\bwhat\b", text, re.I)
                        and not re.search(_DENY + r".{0,6}?" + _READ, text, re.I)
                    )
                )
            ):
                raise ScopeError("REFERENCE_NOT_REQUESTED")
    if choice.action == "use":
        _check_destination(choice.workspace_id, text, labels, brief["current"])
    if choice.action == "use" and named and labels.get(choice.workspace_id):
        explicit_switch = re.search(r"切换到|切到|回到|转到|switch to|return to", text, re.I)
        if choice.workspace_id not in named and (
            choice.workspace_id != brief["current"] or explicit_switch
        ):
            raise ScopeError("DESTINATION_MISMATCH")


_TARGET = (
    r"(?:切换到|切到|回到|转到|留在|写入|写到|修改|更新|导入到|导入(?=已有|现有)|复用到"
    r"|switch to|return to|write to|edit|update)"
)
_TARGET_GAP = r"\s*(?:已有|现有|原有|当前的)?\s*(?:研究|项目|study)?\s*"


def _check_destination(target, text, labels, current):
    destinations = set()
    for part in clauses(text):
        if re.search(_DENY, part, re.I):
            if re.search(
                _DENY
                + r".{0,4}(?:动|修改|改动|切换到|edit|modify|switch to)"
                + _TARGET_GAP
                + r"(?:"
                + "|".join(re.escape(x) for x in labels.get(target, ()))
                + r")(?![A-Za-z0-9])",
                part,
                re.I,
            ) and labels.get(target):
                raise ScopeError("DESTINATION_FORBIDDEN")
            continue
        if current and re.search(_TARGET + r"\s*(?:当前|本研究|这里|the current)", part, re.I):
            destinations.add(current)
        for key, codes in labels.items():
            if any(
                re.search(_TARGET + _TARGET_GAP + re.escape(code) + r"(?![A-Za-z0-9])", part, re.I)
                for code in codes
            ):
                destinations.add(key)
    if destinations and destinations != {target}:
        raise ScopeError("DESTINATION_MISMATCH")


def version_preference(text):
    versions = set()
    for part in clauses(text):
        if re.search(_DENY, part, re.I):
            continue
        if re.search(
            r"(?:只用|仅用|使用|保留|选择)(?:这次|本次|新|刚)|换成新|替换|replace|only the new",
            part,
            re.I,
        ):
            versions.add("new")
        if re.search(
            r"(?:只用|仅用|使用|保留|选择)(?:最早|上次|第一|旧|原来)|only the (?:old|first)",
            part,
            re.I,
        ):
            versions.add("old")
    return versions.pop() if len(versions) == 1 else None


def attachment_selection(choice, uploads, text):
    """Compile a subset of the server's submission receipts. No lookup by model-generated path."""
    for names in (choice.excluded_attachments, choice.attachment_reads, choice.attachment_names):
        if len(set(names)) != len(names) or not set(names).issubset(uploads):
            raise ScopeError("UNKNOWN_ATTACHMENT")
    excluded = set(choice.excluded_attachments)
    for part in clauses(text):
        denial = re.search(
            r"(?:忽略|跳过|ignore|skip|" + _DENY + r".{0,8}?" + _IMPORT + r"|不用)", part, re.I
        )
        if not denial:
            continue
        obj = part[denial.end() :]
        # A file called other.txt is not a reference to a different study.
        description = obj
        for name in sorted(uploads, key=len, reverse=True):
            description = description.replace(name, "")
        current = re.search(_CURRENT, description, re.I)
        if not current and (
            re.search(_OTHER, description, re.I)
            or any(older_version(name, obj) for name in uploads)
        ):
            continue
        denied = {name for name in uploads if name in obj}
        if denied:
            excluded.update(denied)
        elif current or re.search(r"附件|attachments?", obj, re.I):
            excluded.update(uploads)
    if choice.action in {"use", "create", "fork"}:
        for name in choice.excluded_attachments:
            if any(
                re.search(_CURRENT, part, re.I)
                and re.search(_IMPORT, part, re.I)
                and not re.search(_DENY + r"|忽略|跳过|ignore|skip", part, re.I)
                and (name in part or not any(other in part for other in uploads))
                for part in clauses(text)
            ):
                raise ScopeError("REQUIRED_ATTACHMENT_OMITTED")
    if excluded.intersection(choice.attachment_reads) or excluded.intersection(
        choice.attachment_names
    ):
        raise ScopeError("ATTACHMENT_EXCLUDED")
    chosen = {name: item for name, item in uploads.items() if name not in excluded}
    aliases = {uploads[name]["id"]: new for name, new in choice.attachment_names.items()}
    names = [
        *choice.attachment_names.values(),
        *(getattr(x, "as_name", None) for x in choice.materials),
    ]
    if any(
        alias and (alias not in text or Path(alias).name != alias or "\\" in alias)
        for alias in names
    ):
        raise ScopeError("UNREQUESTED_RENAME")
    return [r["id"] for r in chosen.values()], aliases
