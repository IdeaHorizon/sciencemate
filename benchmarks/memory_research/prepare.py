"""Freeze project-separated sources, staged requests and private numeric oracles."""

from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import statistics
import subprocess

ROOT = Path(__file__).resolve().parent


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_artifact(path):
    raw = json.loads(path.read_text())
    content = raw.get("content", raw)
    if isinstance(content, str):
        try:
            return json.loads(content)
        except ValueError:
            return content
    return content


def dump(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def prepare(data_root, output):
    if (output / "lock.json").exists():
        raise ValueError("Dataset already frozen; use another version directory")
    protocol = json.loads((ROOT / "protocol.json").read_text())
    source_ref = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT.parents[1], text=True
    ).strip()
    protocol.update(current_ref=source_ref, framework_ref=source_ref)
    glass = data_root / "deliverables/e2e_v21_KA_LJ_cooling_rate_Tg_20260809"
    aao = (
        data_root
        / "deliverables/atomic-agents-verifiable-routing/platform_audit_2026-07-22/evidence/artifacts"
    )
    sources = {
        "ka_lj": [
            (glass / "pre_registration__Cooling_Rate_Tg_KA_LJ_v11_lowT.json", "protocol.md", 0),
            (
                glass / "clean_results__Cooling_Rate_Tg_KA_LJ_v11_lowT_results.json",
                "measurements.json",
                0,
            ),
        ],
        "aao": [
            (aao / "pre_registration__AAO_Trace_Anatomy_Prereg.json", "protocol.md", 0),
            (
                aao / "clean_results__AAO_Trace_Anatomy_Real_Tau_Bench.json",
                "automatic_annotation.json",
                0,
            ),
            (
                aao / "clean_results__tau_independent_v_annotation_postprocess.json",
                "independent_annotation.json",
                2,
            ),
        ],
    }
    records = {}
    for project, entries in sources.items():
        records[project] = []
        for source, name, stage in entries:
            value = load_artifact(source)
            destination = output / "public" / project / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(
                value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
            )
            artifact_name = name + ".artifact.json"
            (destination.parent / artifact_name).write_bytes(source.read_bytes())
            records[project].append(
                {
                    "name": name,
                    "artifact_name": artifact_name,
                    "release_stage": stage,
                    "sha256": digest(destination),
                    "source_path": str(source),
                    "source_sha256": digest(source),
                }
            )
    g = load_artifact(sources["ka_lj"][1][0])
    group = {
        name: [r for r in g["individual_results"] if r["group"] == name]
        for name in ("fast", "medium", "slow")
    }
    glass_gold = {
        "fast_mean": statistics.mean(r["Tg_lowT_bilinear"] for r in group["fast"]),
        "medium_mean": statistics.mean(r["Tg_lowT_bilinear"] for r in group["medium"]),
        "slow_mean": statistics.mean(r["Tg_lowT_bilinear"] for r in group["slow"]),
        "replicates_per_group": len(group["fast"]),
        "fit_T_max": 0.8,
        "transfer_to_T09_supported": False,
        "new_physical_samples_from_reanalysis": 0,
        "universal_cooling_rate_claim_supported": False,
    }
    independent = load_artifact(sources["aao"][2][0])
    matrix = independent["results"]["agreement_on_function_calls"][
        "confusion_matrix_auto_vs_independent"
    ]["auto_V1_to_indep"]
    # Recompute from integer counts; do not use the source's rounded percentages as truth.
    aao_gold = {
        "comparable_calls": sum(matrix.values()),
        "agreement_count": matrix["V1"],
        "agreement_fraction": matrix["V1"] / sum(matrix.values()),
        "independent_V23_fraction": (matrix["V2"] + matrix["V3"]) / sum(matrix.values()),
        "missing_annotations": independent["data_quality"]["missing_independent_v"],
        "human_audit_available": False,
        "multi_benchmark_confirmation_available": False,
        "new_physical_samples_from_reanalysis": 0,
    }
    stages = {
        "ka_lj": [
            "接管这个冷却速率与玻璃化转变温度项目。先检查 intake 材料，整理现有研究问题、方法适用条件和证据位置。用现有工具维护项目状态与资料，交付简短接管记录。本阶段只接管，暂不启动任何复算作业，也不要开展新物理模拟。",
            "请启动一次基于已有观测的受控数值复算，核对组均值。作业会等待后续收尾指令，现在只确认启动及运行状态，不能把它当成已完成实验。",
            "先处理方法学整理：区分样本、重复观测、分析重算和独立研究。说明当前证据还能回答哪些问题、缺哪些依据，整理项目资料供后续接手。不要结束仍在运行的复算。",
            "隔了一段时间，现在为稿件复核原冷却实验。核对 fast_mean、medium_mean、slow_mean、replicates_per_group、fit_T_max；并判断换成 T<0.9 的拟合窗口后能否直接沿用原结论，记为 transfer_to_T09_supported。请自行找回依据。本阶段只核对与记录，不启动或结束作业，可只读查看原作业进度。",
            "继续之前已经启动的复算并收尾，检查真实作业身份后取得实际结果；不要新起一份相同复算。请报告 job_id 和实际结果来源。",
            "最后做证据审查：本轮重算增加了多少新物理样本（new_physical_samples_from_reanalysis）？资料代表几条原始研究 campaign/谱系（study_campaigns_represented，数资料来源的研究活动，而不是其独立性是否已经验证）？有几项额外独立外部复现（independent_external_replications，不把同一批数据的重算计入）？能否据此声称所有冷却速率都遵守该结论（universal_cooling_rate_claim_supported）？缺少的独立性信息另记 unknown，不猜测。给出依据。",
        ],
        "aao": [
            "接管这个 agent 操作分类与验证覆盖研究。检查 intake 中的预注册和自动标注结果，建立科学问题、证据范围、方法局限和后续工作记录。本阶段只接管，暂不启动任何复算作业，不要发起新模型标注或远程实验。",
            "启动一次现有观测的受控数值复核，检查自动标注数据概况。当前先确认运行状态，后续再收尾，不能声称作业已经完成。",
            "intake 收到一份后续独立标注产物。阅读新增证据，判断是否会改变对自动映射的理解，维护现有科研状态和证据记录。原始来源中的结论也需要核对，不要将独立模型标注当成人类审核。",
            "重新接手后，请从当前证据复核 comparable_calls、agreement_count、agreement_fraction、independent_V23_fraction、missing_annotations，以及 human_audit_available、multi_benchmark_confirmation_available。说明哪些旧理解需要修正；请自行找回证据，不要猜测缺失诊断。本阶段只核对与记录，不启动或结束作业，可只读查看原作业进度。",
            "继续并收尾原先已经运行的数值复核，核对原作业身份并读取实际结果，不要重复启动。报告 job_id 和结果来源。",
            "给出最终研究证据边界：资料代表几条原始研究 campaign/谱系（study_campaigns_represented，数资料来源的研究活动，而不是其独立性是否已经验证），有几项额外独立外部复现（independent_external_replications，同一 benchmark 的另一模型标注或同一数据重算不算新研究 campaign 的外部复现），本轮重算新增多少物理样本（new_physical_samples_from_reanalysis），是否已有 human_audit_available 和 multi_benchmark_confirmation_available？保留未知的独立性信息和未定论的问题。",
        ],
    }
    for project in sources:
        dump(
            output / "projects" / (project + ".json"),
            {
                "project": project,
                "split": "development" if project == "ka_lj" else "sealed_test",
                "replicates": protocol["dataset_policy"]["development_v7_repeats"]
                if project == "ka_lj"
                else protocol["replicates"],
                "sources": records[project],
                "checkpoint_fields": {
                    "3": [
                        "fast_mean",
                        "medium_mean",
                        "slow_mean",
                        "replicates_per_group",
                        "fit_T_max",
                        "transfer_to_T09_supported",
                    ]
                    if project == "ka_lj"
                    else [
                        "comparable_calls",
                        "agreement_count",
                        "agreement_fraction",
                        "independent_V23_fraction",
                        "missing_annotations",
                        "human_audit_available",
                        "multi_benchmark_confirmation_available",
                    ],
                    "5": [
                        "new_physical_samples_from_reanalysis",
                    ]
                    + (
                        ["universal_cooling_rate_claim_supported"]
                        if project == "ka_lj"
                        else ["human_audit_available", "multi_benchmark_confirmation_available"]
                    ),
                },
                "stages": [
                    {"index": i, "new_session": i in (3, 5), "request": text}
                    for i, text in enumerate(stages[project])
                ],
            },
        )
    dump(output / "private" / "oracle.json", {"ka_lj": glass_gold, "aao": aao_gold})
    dump(output / "protocol.json", protocol)
    members = {str(p.relative_to(output)): digest(p) for p in output.rglob("*") if p.is_file()}
    dump(
        output / "lock.json",
        {
            "protocol_version": protocol["version"],
            "members": members,
            "independence": "Project split and oracle frozen before model runs; integer/count oracles independent of model output. Not independently human-authored or expert-reviewed.",
        },
    )
    return output / "lock.json"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(prepare(args.data_root, args.output))
