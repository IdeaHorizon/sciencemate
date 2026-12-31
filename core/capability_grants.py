"""受控能力授权：撞墙时问人，答复在本次 run 内生效（#770）。

## 现状是什么

出网白名单只有五个域（pypi / files.pythonhosted / github / githubusercontent /
zenodo），**全是装软件用的，没有一个科学数据源**。于是每个真实数据任务都会撞墙，
而撞墙之后节点只能打印一句"把这个域加进 HARNESS_SANDBOX_EGRESS_ALLOWLIST 后重试"
—— 需要人去改环境变量、重启服务、重跑课题。节点侧的测试还专门钉死了
"不许悄悄写进 os.environ"，那是对的：一个 agent 能自己改自己的墙就没有墙。

缺的不是"放松一点"，是**一条通道**：让 agent 能在撞墙的那一刻把这件事呈到人面前，
人点一下，本次 run 继续。

## 这里提供什么

* :func:`request_network_grant` —— 走**现有的 HITL pause 通道**（和
  ``request_human_input`` 同一条路，不新造一套），把"要连哪个主机、为什么、
  谁在问"呈上去。
* :func:`grant_from_answer` —— 把人的答复翻译成一条授权记录。
* :func:`is_granted` / :func:`granted_hosts` —— 给调用方查"现在准不准"。

## 三条不打算让步的

**一、授权按 run 计，随 run 的 checkpoint 恢复，不进环境。** 恢复不会扩大到其他
run；长期配置仍由人显式修改。网络授权存于已有 hook_state，GPU 能力仍以真实 lease 为准。

**二、主机逐个批，不批通配。** 批 ``data.example.org`` 不等于批
``*.example.org``。父域放行会让一次点击的含义变得没边 —— 人以为批了一个数据源，
实际批了别人整个域下的任何主机。

**三、没答就是没批。** 拿不到答复（无人值守、超时、人没看见）一律按未授权，
不许因为"问过了"就放行。问过和批过是两件事。

## 为什么不写成"记住这个域"

那会让白名单悄悄变长、没人复核。真到了一天要点五次的时候再加"记住"，
而且那时它应该是一个显式的、带审计的动作，不是一个顺手的复选框。
"""

from __future__ import annotations

import weakref
from dataclasses import dataclass, field
from typing import Any

#: pause 载荷里标记这是一次能力授权请求。UI 可据此画确认卡而不是普通问答框。
GRANT_PAUSE_TYPE = "capability_grant"

#: 人答什么算"准"。大小写无关，两端空白忽略。
_YES = frozenset({"allow", "yes", "y", "grant", "approve", "ok",
                  "允许", "同意", "批准", "可以", "准"})
_NO = frozenset({"deny", "no", "n", "refuse", "reject",
                 "拒绝", "不允许", "不同意", "不行"})


@dataclass(frozen=True)
class NetworkGrant:
    """一次"准你连这个主机"的记录。"""

    host: str
    reason: str
    asked_by_node_type: str = ""
    asked_by_run_id: str = ""
    answer: str = ""
    #: Original user approval or inheritance within its explicitly approved scope.
    source: str = "person"
    basis: str = ""
    scope: str = "run"
    review_binding: dict | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "reason": self.reason,
            "asked_by_node_type": self.asked_by_node_type,
            "asked_by_run_id": self.asked_by_run_id,
            "answer": self.answer,
            "source": self.source,
            "scope": self.scope,
            **({"review_binding": self.review_binding} if self.review_binding else {}),
            **({"basis": self.basis} if self.basis else {}),
        }


def normalize_host(raw: str) -> str:
    """取出可比较的主机名：去 scheme、去路径、去端口、小写。

    **用 `urlsplit` 拆，不手拼**（#1068 补充三第 3 条）。手拼那版先按第一个 `/`
    截断、再取最后一个 `@` 之后，不认 `?` 和 `#`：

        https://evil.example?@psl.noaa.gov/data/x.nc
            手拼 → psl.noaa.gov          ← 卡片上问的
            urlsplit().hostname → evil.example   ← curl / git / wget 真正要连的

    确认卡上问的主机和请求真正要连的主机不是同一个，人批的就不是他以为的那件事。
    判据只能是**真正解析这条 URL 的那套语法**，不能是我们自己再写一遍。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    from urllib.parse import urlsplit

    candidate = text if "://" in text else f"//{text}"
    try:
        host = urlsplit(candidate).hostname or ""
    except ValueError:
        # 畸形 URL（非法 IPv6 括号之类）—— 认不出来就不认，**不回落到手拼**：
        # 回落等于把刚拆掉的那套规则又请回来，而且只在畸形输入上生效。
        return ""
    return host.strip().lower().rstrip(".")


#: 确认卡的选项。**纯字符串**，不是 `{label, description}` 对象（#1068 补充三第 2 条）。
#:
#: 那两个 dict 一路把这条链堵死：平台 `PendingApprovalOut.options: list[str]` 校验
#: 失败 → 会话详情与会话列表 **500**，人连这条会话都打不开；前端 `map(String)` 之后
#: 点任一选项发出的都是 `"[object Object]"`；CLI 把它原样印成
#: `[1] {'label': '允许', …}`。高危确认卡一直用的就是纯字符串，这条没有理由另立一套。
_ALLOW_OPTION_PREFIX = "允许"
_DENY_OPTION_PREFIX = "拒绝"


def grant_options(host: str, scope: str = "run") -> tuple[str, str]:
    """确认卡的两个选项（顺序固定：0=允许，1=拒绝）。"""
    reach = "本次运行及其子运行" if scope == "descendants" else "本次 run 内"
    return (
        f"{_ALLOW_OPTION_PREFIX} —— {reach}准许连接 {host}",
        f"{_DENY_OPTION_PREFIX} —— 不连它，节点换一条路或如实报卡住",
    )


def read_answer(answer: Any) -> bool | None:
    """把人的答复读成 允许 / 拒绝 / 读不出来。

    认四种写法，顺序是**先结构、后自由文本**：
      1. 结构化答复 `{"choice_id": "allow"|"deny"}`（平台按钮）；
      2. 裸序号 `1` / `2`（CLI 界面印的就是 `[1] …`）；
      3. 选项原文或它的前缀词（`允许 —— 本次 run…` / `允许`）；
      4. 关键词（`allow` / `同意` / `deny` / `不行` …）。

    读不出来返回 `None` —— 它和「拒绝」在记账上是两件事：拒绝是人做了决定，
    读不出来是**这条链某处坏了**，而把后者记成前者会让那处坏掉的地方永远查不到。
    调用方对两者的处理可以一样（都不批），但不能分不清。
    """
    if isinstance(answer, dict):
        choice = str(answer.get("choice_id") or answer.get("choice") or "").strip().lower()
        if choice in {"allow", "grant", "approve"}:
            return True
        if choice in {"deny", "refuse", "reject"}:
            return False
        answer = answer.get("response") or answer.get("note") or ""
    text = str(answer or "").strip()
    if not text:
        return None
    if text in {"1", "[1]", "（1）", "(1)"}:
        return True
    if text in {"2", "[2]", "（2）", "(2)"}:
        return False
    lowered = text.lower()
    if text.startswith(_ALLOW_OPTION_PREFIX):
        return True
    if text.startswith(_DENY_OPTION_PREFIX):
        return False
    first = lowered.split()[0].strip("。．.,:：、") if lowered.split() else ""
    if first in _NO or lowered in _NO:
        return False
    if first in _YES or lowered in _YES:
        return True
    return None


def _in_deployment_allowlist(host: str) -> bool:
    """这个主机在**部署白名单**里吗（不是本 run 的授权）。

    口径与取物端一致：host 等于该域，或是它的子域。延迟 import 免得
    `core.sandbox` 与本模块互相 import。
    """
    if not host:
        return False
    try:
        from core.sandbox import effective_egress_policy

        entries = effective_egress_policy().get("from_environment") or []
    except Exception:
        return False
    for entry in entries:
        domain = str(entry or "").strip().lower().lstrip(".")
        if domain and (host == domain or host.endswith("." + domain)):
            return True
    return False


def _grants(state: Any) -> dict[str, NetworkGrant]:
    """Run-scoped grants survive a worker restart through its existing snapshot."""
    from core.network_review import identity

    stored = state.hook_state.get("network_grants") or {}
    # Historical dispatch declarations were made from mutable node state.
    # Only a person's decision can be inherited across checkpoint boundaries.
    return {host: NetworkGrant(**record) for host, record in stored.items()
            if record.get("asked_by_run_id") == getattr(state, "run_id", "")
            and (not record.get("review_binding") or record["review_binding"] == identity(state))
            and (record.get("source", "person") == "person" or (
                record.get("source") == "dispatch" and str(record.get("basis")).startswith("approved:")))}


def _save_grants(state, grants):
    state.hook_state["network_grants"] = {host: grant.as_dict() for host, grant in grants.items()}


def granted_hosts(state: Any) -> tuple[str, ...]:
    """本次 run 已经批过的主机，排序后返回（给记账和展示用）。"""
    from core.offline_resources import authorized_hosts
    return tuple(sorted(_grants(state).keys() | authorized_hosts(state).keys()))


def is_granted(state: Any, host_or_url: str) -> bool:
    """这个主机现在准不准连。

    **逐个主机比，不做父域匹配**：批了 ``data.example.org`` 不等于批了
    ``evil.example.org``。
    """
    host = normalize_host(host_or_url)
    return bool(host) and host in granted_hosts(state)


def covers_request(state, host_or_url, scope):
    """A run grant cannot satisfy a request for descendants."""
    if scope == "run":
        return is_granted(state, host_or_url)
    grant = _grants(state).get(normalize_host(host_or_url))
    return bool(scope == "descendants" and grant and grant.scope == scope)


def _offered_grant(state, result):
    from core.decision_offer import Choice, Offer, PAUSE_OFFER_KEY
    import hashlib
    import json
    payload = result["pause_event"]
    identity = json.dumps(payload["metadata"], sort_keys=True, ensure_ascii=False)
    offer = Offer(decision_id=f"{state.run_id}:capability:{hashlib.sha256(identity.encode()).hexdigest()}",
                  kind="capability_grant", question=payload["question"], context=payload["context"],
                  choices=(Choice(id="approve", label=payload["options"][0]),
                           Choice(id="deny", label=payload["options"][1])), recommended_id="deny").to_pause_payload()
    result["pause_event"] = {**payload, **offer, PAUSE_OFFER_KEY: offer}
    return result


def request_network_grant(
    state: Any,
    host_or_url: str,
    reason: str,
    *,
    what_for: str = "",
    redirect_of: str = "", scope: str = "run",
) -> dict[str, Any]:
    """把"要连这个主机"呈到人面前。返回一个 pause 结果。

    走的是和 ``request_human_input`` 同一条 HITL 通道 —— 不新造一套。
    UI 可以按 ``metadata.type == "capability_grant"`` 画确认卡。

    ``reason`` 是给人看的一句话："为什么这一步需要连它"。人就靠这句判断，
    所以调用方别写"需要访问网络"这种没有信息的话。
    """
    host = normalize_host(host_or_url)
    if not host:
        raise ValueError("request_network_grant needs a host or URL")
    if scope not in ("run", "descendants"):
        raise ValueError("Unknown network access scope")
    question = (f"允许本次运行和它派生的子运行连接 {host} 吗？" if scope == "descendants" else
                f"允许这次课题连接 {host} 吗？")
    context_lines = [
        f"主机：{host}",
        f"用途：{reason.strip() or '（调用方没说，这本身是个问题）'}",
    ]
    if what_for:
        context_lines.append(f"要取的东西：{what_for}")
    if redirect_of:
        origin = normalize_host(redirect_of)
        # 来路有**三种**，不是两种（#1068 补充四）。
        #
        # 此前只问一句 `is_granted(state, origin)`，于是「部署白名单早就放行的来路」
        # 和「来路不明」落到同一句话上 —— 两行除主机名外一字不差，都写着"这是在
        # 换源"。而 huggingface.co → us.aws.cdn.hf.co 这种正当伴随域恰恰是前者。
        if origin and is_granted(state, origin):
            context_lines.append(
                f"来路：{origin} 把请求 302 到了这里（{origin} 本次已获授权）。"
                "（实测活例：huggingface.co 的权重文件会重定向到 us.aws.cdn.hf.co ——"
                "声明得再完整也只有跑到那一步才知道。）"
            )
        elif origin and _in_deployment_allowlist(origin):
            context_lines.append(
                f"来路：{origin} 把请求 302 到了这里（{origin} 在**部署白名单**里，"
                "本次 run 没有单独授权过它）。伴随域常见于 CDN 下载。"
            )
        elif origin:
            context_lines.append(
                f"⚠️ 声称是 {origin} 重定向过来的，而 {origin} 既不在部署白名单里、"
                "本次 run 也没授权过 —— 这不像伴随域，更像在换源。"
            )
    reach = "本次运行和它派生的子运行" if scope == "descendants" else "本次 run"
    context_lines.append(
        f"批准只在**{reach}** 内有效：随本 run 的恢复断点保存、不含子域。"
        "要长期放行请改部署配置。"
    )
    result = {
        "status": "pause",
        "pause_event": {
            "question": question,
            "context": "\n".join(context_lines),
            "header": "出网授权",
            "asking_node_type": getattr(state, "node_type", "") or "",
            "asking_run_id": getattr(state, "run_id", "") or "",
            "options": list(grant_options(host, scope)),
            "recommended_option_index": 1,
            "metadata": {
                "type": GRANT_PAUSE_TYPE,
                "header": "出网授权",
                "capability": "network_egress",
                "scope": scope,
                "host": host,
                "reason": reason,
                "what_for": what_for,
                "redirect_of": normalize_host(redirect_of) if redirect_of else "",
            },
        },
    }
    return _offered_grant(state, result)


def grant_from_answer(
    state: Any,
    host_or_url: str,
    answer: str | None,
    *,
    reason: str = "", scope: str = "run", review_binding: dict | None = None,
) -> bool:
    """把人的答复落成授权。返回是否批准。

    **没答就是没批**：``None`` / 空串 / 认不出来的答复一律不批。无人值守下
    这条尤其重要 —— 没人看见的问题不能因为"问过了"就算批过。
    """
    host = normalize_host(host_or_url)
    if not host:
        return False
    verdict = read_answer(answer)
    if verdict is not True or scope not in ("run", "descendants"):
        return False
    grants = _grants(state)
    grants[host] = NetworkGrant(
        host=host,
        reason=reason,
        asked_by_node_type=getattr(state, "node_type", "") or "",
        asked_by_run_id=getattr(state, "run_id", "") or "",
        answer=str(answer or ""), scope=scope, review_binding=review_binding,
    )
    _save_grants(state, grants)
    return True


def grants_ledger(state: Any) -> list[dict[str, Any]]:
    """本次 run 批过的全部授权 —— 给记账/收尾清单用。"""
    from core.offline_resources import authorized_hosts
    return [
        *(g.as_dict() for _, g in sorted(_grants(state).items())),
        *({"host": host, "source": "operator", "scope": "project_node", "expires_at": expiry}
          for host, expiry in sorted(authorized_hosts(state).items())),
    ]


def inherit_network_grants(state: Any, parent: Any) -> list[str]:
    """A run-only decision, including a historical protocol-based grant, ends at that run."""
    grants = _grants(state)
    inherited = []
    if any(getattr(state, key, None) != getattr(parent, key, None)
           for key in ("project_id", "tenant_id", "session_id")):
        return []
    for host, grant in _grants(parent).items():
        if grant.scope != "descendants" or host in grants:
            continue
        grants[host] = NetworkGrant(host=host, reason=grant.reason, source="dispatch",
                                    asked_by_node_type=state.node_type, asked_by_run_id=state.run_id,
                                    scope="descendants", review_binding=grant.review_binding,
                                    basis=grant.basis or f"approved:{parent.run_id}")
        inherited.append(host)
    if inherited:
        _save_grants(state, grants)
    return sorted(inherited)


# ── 无人值守下没人答 = 没批，并且如实记成被挡住（RFC D6）─────────────────────────


def prior_egress_denial(state: Any, metadata: dict[str, Any]) -> dict | None:
    """A missing human decision only applies to the same operation scope."""
    from core.execution_target import current
    if metadata.get("capability") != "network_egress":
        return None
    host = normalize_host(metadata.get("host", ""))
    if not host:
        return None
    for blocker in reversed(state.hook_state.get("blockers") or []):
        if (blocker.get("reported_by") == "framework:capability_grants"
                and blocker.get("capability") == "egress_host"
                and blocker.get("denied_run_id") == getattr(state, "run_id", None)
                and blocker.get("subject") == host
                and blocker.get("scope") == metadata.get("scope", "run")
                and blocker.get("execution_target") == current().spec
                and blocker.get("attempt_id") == getattr(state, "platform_attempt_id", None)):
            return blocker
    return None


def record_not_granted(
    state: Any, metadata: dict[str, Any], *, operation_id: str = ""
) -> dict[str, Any] | None:
    """无人值守时没有人批准一张授权卡 → 这个 run 缺一个前提，记成 blocker。

    人亲手点「拒绝」**不**走这里：那是一个决定，模型可以换路。这里记的是「没有人在，
    所以没批」—— 不记的话 run 照样 completed，谁也不知道它其实少了一样东西
    （#1254：0.5.6 Windows，一张出网卡 1.2 秒内被替人拒掉，人在旁边连打六次「允许」）。
    """
    from core.blockers import record_blocker
    from core.execution_target import current

    existing = prior_egress_denial(state, metadata)
    if existing is not None:
        return existing

    capability = str(metadata.get("capability") or "")
    if capability == GPU_CAPABILITY:
        subject = f"{int(metadata.get('gpus') or 1)} 张本机 GPU"
        kind = GPU_CAPABILITY
    else:
        subject = normalize_host(str(metadata.get("host") or "")) or str(metadata.get("host") or "?")
        kind = "egress_host"
    declared = None
    if kind == "egress_host":
        try:
            from core.prereg_sources import declared_hosts_for_run

            hosts, basis = declared_hosts_for_run(state)
            declared = (subject in hosts) if basis.get("bound") else None
        except Exception:
            declared = None
    review = {}
    if capability == "network_egress" and operation_id:
        review = {
            "operation_id": operation_id,
            "reason": str(metadata.get("reason") or "")[:2000],
            "what_for": str(metadata.get("what_for") or "")[:1000],
            "redirect_of": metadata.get("redirect_of", ""),
            "task_instance_uuid": getattr(state, "task_instance_uuid", None),
            "task_contract_digest": getattr(state, "task_contract_digest", None),
        }
    blocker = record_blocker(
        state,
        summary=(f"无人值守，没有人批准这个 run 使用 {subject}（{kind}），系统自动拒绝。"
                 f"用到它的那一步没有做。"),
        category="permission",
        requested_action=(
            "在原会话核对材料和在途作业。若仍缺材料，请申请复核并回答新的授权卡。"
            if review else "请核对所需能力并在新的申请中明确授权。"),
        retryable_after_change=True,
        reported_by="framework:capability_grants",
        facts={"kind": "capability_not_granted", "capability": kind, "subject": subject,
               "declared_in_prereg": declared, "scope": metadata.get("scope", "run"),
               "denied_run_id": getattr(state, "run_id", None),
               "attempt_id": getattr(state, "platform_attempt_id", None),
               "execution_target": current().spec, **review},
    )
    return blocker


# ── GPU 运行时（#893 阶段 1 / #1174，wangd 10-21 裁决）────────────────────────────
#
# Approval is a per-run concurrent ceiling. Device reservations are short
# lived and pass to one job. CPU commands have no access to this grant.

#: state 上挂 GPU 授权的属性名。只在内存里。
_GPU_ATTR = "_capability_gpu"
GPU_CAPABILITY = "gpu_runtime"


@dataclass(frozen=True)
class GpuGrant:
    requested: int
    lease: Any                     # core.gpu.GpuLease | None（批了但卡被占满时为 None）
    reason: str = ""
    answer: str = ""
    busy: bool = False
    error: str = ""                # 批了但账本读写不了：分不了卡的原因
    target: str = ""
    cleanup: weakref.finalize | None = field(default=None, compare=False, repr=False)

    def as_dict(self) -> dict[str, Any]:
        return {"capability": GPU_CAPABILITY, "requested": self.requested,
                "indices": list(self.lease.indices) if self.lease else [],
                "busy": self.busy, "reason": self.reason, "answer": self.answer,
                **({"error": self.error} if self.error else {})}


def gpu_grant(state: Any) -> GpuGrant | None:
    value = getattr(state, _GPU_ATTR, None)
    return value if isinstance(value, GpuGrant) else None


def gpu_lease(state: Any):
    """Return this run's approved lease for the currently selected target."""
    from core import execution_target, gpu

    grant = gpu_grant(state)
    lease = grant.lease if grant is not None else None
    if lease is None:
        return None
    try:
        if lease.target == execution_target.current().spec and gpu.reserved(lease):
            return lease
    except (OSError, execution_target.ExecutionTargetError):
        return None
    return None


def gpu_count_available(state: Any, cap: Any, count: int) -> bool:
    """A reservation already held by this run counts toward resubmission."""
    lease = gpu_lease(state)
    owned = len(lease.indices) if lease else 0
    return owned >= count or (cap.schedulable and (
        cap.available_count is None or owned + cap.available_count >= count))


def require(state: Any, kind: str, subject: Any, *, reason: str = "") -> dict[str, Any] | None:
    """节点的提交路径问「这个能力批了没有」（RFC_CAPABILITY_GRANTS_LAYERING §3.2）。

    返回 None = 已批，照常往下走；返回一个结果 = 原样交回给 loop：没批就是那张授权卡
    （pause），后端开不了这个口就是带事实的 error（§3.3，没有卡片 —— 批了也用不上的卡
    不弹）。需要与否从作业声明机械可得，所以由框架问，不交给模型去申请。

    今天落地的 kind 只有 ``gpu_runtime``（subject = 卡数）；``egress_host`` 仍走
    ``request_network_grant``，``job_tcp`` 未实施。
    """
    if kind != GPU_CAPABILITY:
        raise ValueError(f"capability {kind!r} has no require() path yet")
    from core import approvals as _approvals
    from core import execution_target as _execution_target
    from core.sandbox import gpu_capability

    gpus = max(1, int(subject or 1))
    lease = gpu_lease(state)
    if lease is not None and len(lease.indices) >= gpus:
        return None
    cap = gpu_capability()
    if not gpu_count_available(state, cap, gpus):
        return {"status": "error", "error_code": "capability_not_enforceable",
                "capability": GPU_CAPABILITY, "error": f"需要 {gpus} 张。{cap.sentence()}", "gpu": cap.as_dict(),
                "side_effects": "none"}
    target = _execution_target.current().spec
    prior = gpu_grant(state)
    if prior and prior.target == target and prior.requested >= gpus and read_answer(prior.answer):
        grant_gpu_from_answer(state, gpus, prior.answer, reason=reason, target=target)
        if gpu_lease(state) is None:
            return {"status": "error", "error_code": "gpu_reservation_unavailable",
                    "capability": GPU_CAPABILITY, "side_effects": "none",
                    "error": "当前任务已获授权，但并发配额、设备或台账暂不可用。请等待已有作业结束或核对设备状态。"}
        return None
    session_match = _approvals.match_session_grant(
        state,
        {
            "kind": "capability_grant",
            "capability": GPU_CAPABILITY,
            "execution_target": target,
            "max_gpus": gpus,
        },
        execution_target=target,
    )
    if session_match is not None:
        if grant_gpu_from_answer(state, gpus, "approve", reason=reason, target=target):
            if gpu_lease(state) is not None and len(gpu_lease(state).indices) >= gpus:
                state.append_transcript(
                    "capability_grant_answered",
                    capability=GPU_CAPABILITY,
                    gpus=gpus,
                    granted=True,
                    answered_by="session_grant",
                    source_operation_id=session_match.get("source_operation_id"),
                )
                return None
    return request_gpu_grant(state, gpus, reason)


def request_gpu_grant(state: Any, gpus: int, reason: str) -> dict[str, Any]:
    """把「这个 run 要用 N 张 GPU」呈到人面前。返回一个 pause 结果（同出网那张卡的形状）。"""
    from core import execution_target
    from core.sandbox import gpu_capability

    target = execution_target.current().spec
    gpus = max(1, int(gpus or 1))
    cap = gpu_capability()
    location = "本机" if target == "local" else target
    question = f"允许这个 run 使用 {gpus} 张 GPU（{location}）吗？"
    context = "\n".join([
        f"申请：{gpus} 张",
        f"用途：{reason.strip() or '（调用方没说，这本身是个问题）'}",
        cap.sentence(),
        "批准后，本次运行可在并发上限内为各作业申请 GPU。普通命令与只读探测不获卡。",
        "受管作业只可使用分配的设备。跨用户隔离由站点保障。运行结束时仍在执行的作业会持卡到退出。",
        "批准后由框架续执行原调用；提交涉及其他权限时会另行说明。",
    ])
    result = {
        "status": "pause",
        "pause_event": {
            "question": question,
            "context": context,
            "header": "GPU 授权",
            "asking_node_type": getattr(state, "node_type", "") or "",
            "asking_run_id": getattr(state, "run_id", "") or "",
            "options": ["允许", "拒绝"],
            "recommended_option_index": 1,
            "metadata": {
                "type": GRANT_PAUSE_TYPE,
                "header": "GPU 授权",
                "capability": GPU_CAPABILITY,
                "gpus": gpus,
                "execution_target": target,
                "reason": reason,
            },
        },
    }
    return _offered_grant(state, result)


def grant_gpu_from_answer(state: Any, gpus: int, answer: str | None, *,
                          reason: str = "", target: str | None = None) -> bool:
    """人批了就分卡。返回是否批准（批了但卡被占满也算批准，``busy`` 记下来）。"""
    from core import execution_target
    from core import gpu as _gpu

    if read_answer(answer) is not True:
        return False
    active = execution_target.current().spec
    if target is not None and target != active:
        return False
    gpus = max(1, int(gpus or 1))
    run_id = str(getattr(state, "run_id", "") or "run")
    previous_grant = gpu_grant(state)
    previous = previous_grant.lease if previous_grant is not None else None
    if gpu_lease(state) is not None and len(previous.indices) >= gpus:
        return True                  # 已经够用：同一个 run 不重复占卡
    ceiling = max(gpus, previous_grant.requested
                  if previous_grant and previous_grant.target == active else 0)
    if previous is not None:
        release_gpu(state)
    error = ""
    try:
        lease = _gpu.acquire(run_id, gpus, ceiling=ceiling)
    except OSError as exc:
        lease, error = None, f"{exc.__class__.__name__}: {exc}"
    cleanup = None
    if lease is not None:
        try:
            cleanup = _gpu.finalize_run_lease(state, lease)
        except (TypeError, OSError):
            pass  # some callers supply a state that does not support weakrefs
    grant = GpuGrant(requested=ceiling, lease=lease, cleanup=cleanup, reason=reason,
                     answer=str(answer or ""), target=active,
                     busy=lease is None and not error, error=error)
    try:
        setattr(state, _GPU_ATTR, grant)
    except Exception:
        if lease is not None:
            _gpu.release_run(lease)
        if cleanup is not None:
            cleanup.detach()
        return False
    return True


def release_gpu(state: Any) -> list[int]:
    """run 结束放卡（幂等）。返回真正空出来的卡。"""
    from core import gpu as _gpu

    grant = gpu_grant(state)
    if grant is None:
        return []
    freed = _gpu.release_run(grant.lease) if grant.lease is not None else []
    if grant.cleanup is not None:
        grant.cleanup.detach()
    try:
        setattr(state, _GPU_ATTR, None)
    except Exception:
        pass
    return freed
