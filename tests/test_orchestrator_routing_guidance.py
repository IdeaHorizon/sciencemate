"""Normal source access and routing must not depend on optional record/review stages."""
from core.loader import load_harness
from core.context_engine import build_messages
from core.state import State


def _rules():
    return "\n".join(load_harness("_orchestrator").rules)


def test_existing_sources_are_usable_without_import_or_recreating_research():
    rules=_rules()
    assert "原始文件可直接读取" in rules
    assert "不必先登记或重跑生产节点" in rules
    assert "导入记录不是读取、引用或交付许可" in rules
    assert "为凑 experiment_log 等类型重跑" in rules
    assert "真实媒体" in rules and "imported provenance、sha256" in rules


def test_actual_work_and_authority_decide_dispatch_not_formal_quality_labels():
    rules=_rules()
    assert "需要完整写稿、专门实验或系统分析" in rules
    assert "真实 producer 仍是 `_orchestrator`" in rules
    assert "不得代称 Writing、Experiment 或 reviewer" in rules
    assert "不因正式产物、将被引用或需要独立审读就机械重跑" in rules
    assert "实际交付契约" in rules and "不能用该参数自授写权" in rules
    assert "要进 QC/review/引用链" not in rules


def test_prompt_keeps_real_shell_and_resource_boundaries_while_allowing_recomputation(tmp_path):
    h=load_harness("_orchestrator")
    state=State.new("_orchestrator",tmp_path/"runs")
    prompt="\n".join(m.content or "" for m in build_messages(h,state,{}))
    assert "不必仅因结果将用于研究就派节点" in prompt
    assert "实际输入、代码或计算方法、单位、比较集合及不确定性" in prompt
    assert "网络关闭" in prompt and "不能持久写入" in prompt
    assert "原始文件可直接读取" in prompt
    assert h.shell_probe_only is True
    assert "分钟级、不构成研究证据" not in prompt
