"""Model-side read and forecast API. Outcome, grant and activation are host-only."""

from core.research_learning import Notebook, link_method
from core.science_actions import OPERATIONS, SCHEMA
from core.side_effect_contract import promised_read_only
from core.tool_registry import ToolDefinition, register_tool
from shared.lib.external_content import frame_payload


async def research_learning(
    state,
    operation: str,
    topic: str = "",
    conditions: dict | None = None,
    decision: dict | None = None,
    application: dict | None = None,
    choice: dict | None = None,
    evidence: dict | None = None,
    probability: float | None = None,
    science: dict | None = None,
    **_,
):
    if not state.project_id:
        return {"status": "error", "reason": "project_required"}
    try:
        if operation in OPERATIONS:
            from core.science_actions import execute

            return execute(state, operation, science)
        if operation in ("protocol", "measure"):
            from core import study_runtime

            if operation == "protocol":
                view = study_runtime.inspect_study(state)
                protocol = view["protocol"]
                if "judgment" in protocol:
                    from core.research_learning import digest

                    state.append_transcript(
                        "judgment_protocol_returned",
                        view=digest(protocol["judgment"]),
                        action=protocol["judgment"]["transfer"]["action"],
                    )
                return {"status": "success", **view}
            result = await study_runtime.execute(
                state, choice, evidence=evidence, probability=probability
            )
            reply = {"status": "success", **result}
            if result["passed"] is False:
                reply["next_check"] = study_runtime.inspect_study(state, last=choice)["next_check"]
            return frame_payload(reply, via="kb")
        if operation in ("forecast", "apply") and promised_read_only(state) is not None:
            return {"status": "error", "reason": "read_only"}
        book = Notebook(state, read_only=operation not in ("forecast", "apply"))
        if book.read_only and not book.path.exists():
            if operation == "recall":
                return {
                    "status": "success",
                    "view": {"status": "ok", "records": [], "independent": 0},
                }
            return {"status": "success", "topics": [], "decisions": [], "proposals": []}
        if operation == "apply":
            return link_method(state, book, **(application or {}))
        if operation == "topics":
            return frame_payload({"status": "success", "topics": book.topics()}, via="kb")
        if operation == "forecast":
            data = dict(decision or {})
            key = data.pop("id")
            ref = book.decide(key, **data)
            state.append_transcript("decision_frozen", decision_id=key, digest=ref)
            return {"status": "success", "decision_id": key, "digest": ref}
        if operation == "recall":
            found = book.retrieve(topic, conditions or {})
            state.append_transcript(
                "learning_retrieved", topic=topic, records=[r["digest"] for r in found["records"]]
            )
            return frame_payload({"status": "success", "view": found}, via="kb")
        if operation == "decisions":
            data = book.recent("decision", 3)
            return frame_payload({"status": "success", "decisions": data}, via="kb")
        if operation == "review":
            from core.learning_review import pending_changes, review_guidance

            return frame_payload(
                {
                    "status": "success",
                    "proposals": pending_changes(book, live_only=True),
                    "guidance": review_guidance(book),
                },
                via="kb",
            )
        return {"status": "error", "reason": "unknown_operation"}
    except (KeyError, ValueError, TypeError, OSError) as exc:
        return {"status": "error", "reason": str(exc)[:180]}


register_tool(
    ToolDefinition(
        name="research_learning",
        description=(
            "图谱参数放 science。查实测先用 explore，kind 选 evidence，可省略 query。"
            "宿主绑定开放课题时 instrument 查设计与可用操作，discover(spec) 试探，"
            "confirm(plan,可选bridge) 锁定一次盲检。"
            "先独立判断方向，再用 landscape(query,可选domain,conditions,budget) 查同条件证据、"
            "反例、预测误差与待验证方向。domain 精确筛选登记研究，普通项目观测用 query。"
            "lessons(query,domain) 找可借鉴的跨学科检验，类比须在目标独立复验。"
            "inquire(key,domain,mode,protocol,scope,plan,可选bridge) 冻结预期，须宿主核验。"
            "survey(domain,mode,protocol,scope,spec) 汇总同口径结果，summarize_cases 同参数保存。"
            "pending() 查待审，reflect(registration,expected_digest,finding_digest,"
            "assessment_digest,stance,reason,boundary,next_test,revision_number) 用当前修订号重评。"
            "inspect(id) 查依据与关联，"
            "操作 index_claim 传原 id 补录本项目已有研究判断。"
            "frontier(query) 找反例、未决问题与新检验，history(id) 查修订。record(item) 登记想法，"
            "更新加 id 和 expected 当前版本，withdraw(id,expected_digest) 撤回自己的想法。"
            "check(predicate,conditions) 一次返回同条件实测值、方向和反例。"
            "synthesize(title,tests,conditions) 汇总后返回可用于交接的 node.id。"
            '新测量前用 research_learning(operation="register_pilot", science=...) 冻结预测策略。'
            "calibrate(tests,pilots,conditions) 核对试点收益与 validation，勿将回测作验证。"
            "distinguish(ids,budget) 比较预测。methods_for_skill(family,revision) 反查方法，"
            "bind_skill/unbind_skill 另需方法 id、expected_digest。所有建议都要独立复核。"
            "宿主已绑定研究时 protocol 查本轮可执行的选项，measure 用 choice 提交参数，"
            "先冻结再独立核验。comparison 仅记录相对损失，不能据此判断程序不合规。"
            "若 protocol 有 judgment，先核对本地 pilots。transfer 为 abstain 时不采纳历史排名。"
            "此时 measure 必须附 probability，表示所选方法取得最低留出损失的事前概率。"
            "如直接依赖一条实测结论，evidence 传 topic、conditions、digest 来复核当下资格，"
            "跨项目还须传 grant。"
            "关键决策前 topics 列出可见主题和条件，"
            "recall 查询已授权的条件证据，topic 和条件须精确匹配。"
            "先核对 direction 和 eligible。forecast 冻结事前选择、备选和推翻条件。"
            "decisions 查看本工作区近期决策，review 查看未生效的整理建议。"
            "apply 将已加载方法关联到冻结产物。产物 metadata.method_citations "
            "须包含 {decision: 事前摘要, family, revision}。引用不等于验证。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": [
                        *OPERATIONS,
                        "protocol",
                        "measure",
                        "forecast",
                        "apply",
                        "topics",
                        "recall",
                        "decisions",
                        "review",
                    ],
                },
                "science": SCHEMA,
                "topic": {"type": "string"},
                "conditions": {"type": "object"},
                "choice": {"type": "object", "additionalProperties": {"type": "string"}},
                "probability": {"type": "number", "minimum": 0, "maximum": 1},
                "evidence": {
                    "type": "object",
                    "properties": {
                        "topic": {"type": "string"},
                        "conditions": {"type": "object"},
                        "digest": {"type": "string"},
                        "grant": {"type": "string"},
                    },
                    "required": ["topic", "conditions", "digest"],
                    "additionalProperties": False,
                },
                "application": {
                    "type": "object",
                    "properties": {
                        **{
                            k: {"type": "string"}
                            for k in ("decision_id", "family", "revision", "artifact_id")
                        },
                        "version": {"type": "integer", "minimum": 1},
                    },
                    "required": ["decision_id", "family", "revision", "artifact_id", "version"],
                    "additionalProperties": False,
                },
                "decision": {
                    "type": "object",
                    "properties": {
                        **{
                            name: {"type": "string"}
                            for name in ("id", "question", "choice", "alternative", "falsifier")
                        },
                        "probability": {"type": "number", "minimum": 0, "maximum": 1},
                        "refs": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["id", "question", "choice", "alternative", "falsifier"],
                    "additionalProperties": False,
                },
            },
            "required": ["operation"],
            "additionalProperties": False,
        },
    ),
    research_learning,
)
