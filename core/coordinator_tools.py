"""Select coordinator wire schemas from the capabilities granted to this session."""

CORE = {"research_library", "read_file", "list_files", "run_bash", "run_node", "runtime_control",
        "request_human_input", "write_file", "edit_file", "discover_tools", "web_search"}
REMOTE = {"resource", "remote_exec", "remote_file", "remote_job"}
GROUPS = {
    "workspace": {"inspect_environment", "search_files", "execute_python", "extract_material"},
    "sources": {"web_fetch", "list_artifacts", "read_artifact", "import_artifact", "save_artifact", "freeze_artifact"},
    "project": {"query_project_status", "task", "write_scratchpad", "concede_obligation", "run_nodes_parallel"},
    "knowledge": {"search_kb", "research_learning", "propose_org_correction", "list_proposals", "resolve_proposal", "curator_audit"},
    "memory": {"load_skill", "memory_write", "memory_note", "memory_review", "memory_recall", "read_profile", "propose_profile_update"},
    "consult": {"consult_other_model"},
    "connections": {"resource"},
}


def mount_for_request(state, message: str) -> None:
    """Expose relevant capabilities on the first call of a real human turn."""
    from core.memory_intent import memory_requested

    if memory_requested(message):
        groups = state.hook_state.setdefault("_coordinator_tool_groups", [])
        if "memory" not in groups:
            groups.append("memory")


def _brief_inputs(fields):
    # Keep the common input schema small. Native inputs remain accepted.
    return {
        "type": "object",
        "description": "Optional specialist inputs. The original request reaches the author directly.",
        "properties": {
            "reconsider_direction": fields["reconsider_direction"],
            "manuscript_review": fields["manuscript_review"],
            "study_comparison": fields["study_comparison"],
            "complete_manuscript": {"type": "boolean", "description": "Writing owns the whole article and revisions."},
            "writing_work": {"type": "object", "properties": {
                key: fields["writing_work"]["properties"][key]
                for key in ("final_review_scope", "requested_outputs", "editing_mode", "style_samples")
            }, "additionalProperties": True},
            "review_sequence": fields["review_sequence"],
            "revision_items": fields["revision_items"],
            "material_paths": {"type": "array", "items": {"type": "string"},
                               "description": "Evidence and supporting files, including contrary results."},
            "edit_target": {"type": "string", "description": (
                "Writing edit target. To resume a manuscript author use the project directory or "
                "main TeX entry. Describe a narrower section edit in task."
            )},
            "artifact_id": {"type": "string", "description": "Review the registered subject, e.g. a submitted manuscript."},
            "review_target": {"type": "string", "description": "For an unsaved draft or a focused review, select its project-relative text file."},
        },
        "additionalProperties": True,
    }


def describe_delegations(schemas, state, *, compact):
    """Project node-owned descriptions once per loop, before any late tool discovery."""
    from copy import deepcopy

    from core import callee_policy
    from core.loader import load_harness

    descriptions = []
    curation = False
    callees = callee_policy.available(state)
    for name in callees:
        try:
            child = load_harness(name)
            brief = child.delegation_summary
        except (OSError, ValueError, RuntimeError):
            continue
        if name == "_curator" and compact:
            from nodes._curator.background import available
            curation = available(state)
            if curation:
                brief += (" 科研交接时，随材料明确选中的已登记证据会并行索引到项目知识库，保留分歧。"
                          "仅供临时核对时传 curate_artifact_ids=[] 跳过。不必等待或轮询。")
            else:
                brief += " 仅应用户明确委托做前台整理。"
        if child.output_types:
            brief += f" 可指定交付类型：{', '.join(child.output_types)}。"
        descriptions.append(f"{name} — {brief}" if brief else name)
    guide = "按科学问题和所缺证据选择承办者。按需调用，顺序不限。"
    if descriptions:
        guide += "\n" + "\n".join(descriptions)
    else:
        guide = "No delegates available for this assignment."
    for schema in schemas:
        fn = schema["function"]
        if fn["name"] not in {"run_node", "run_nodes_parallel"}:
            continue
        # to_openai_schema shares nested parameters with the global tool registry.
        fn["parameters"] = deepcopy(fn["parameters"])
        props = fn["parameters"]["properties"]
        if fn["name"] == "run_nodes_parallel":
            props = props["jobs"]["items"]["properties"]
        props["node_type"]["description"] = guide
        if compact:
            props["node_inputs"] = _brief_inputs(props["node_inputs"]["properties"])
        if state.node_type != "_orchestrator" or "analysis" not in callees:
            props["node_inputs"]["properties"].pop("manuscript_review", None)
        if curation:
            props["curate_artifact_ids"] = {
                "type": "array", "items": {"type": "string"},
                "description": "Override the registered sources selected in material_paths or forward_artifact_ids. Pass [] to skip background indexing."}
            props["node_inputs"]["properties"]["artifact_ids"] = {
                "type": "array", "items": {"type": "string"}, "minItems": 1,
                "description": "For background _curator only. Select registered project evidence IDs."}
            props["background"] = {
                "type": "boolean", "default": False,
                "description": "Use true for non-blocking _curator evidence integration. Other shared workspace jobs remain serial."}


def _target_choices(function, state):
    """Project IDs into this request only. Free-form research text stays out of tools."""
    from copy import deepcopy

    from core.research_target import choices

    params = function["parameters"]
    props = params["properties"]
    if "target" not in props or "bind_research_target" not in props["action"].get("enum", ()):
        return function
    options = choices(state)
    if not options:
        return function
    target = deepcopy(props["target"])
    fields = target["properties"]
    for key, value in options["source"].items():
        fields["source"]["properties"][key]["enum"] = [value]
    if options.get("previous_binding"):
        fields["previous_binding"]["enum"] = [options["previous_binding"]]
    for field, records in (("required_all", "hypotheses"), ("required_issues", "critical_issues")):
        ids = [r["id"] for r in options[records]]
        # A large registry must not silently restrict selection to its first page.
        if 0 < len(ids) <= 32:
            fields[field]["items"] = {**fields[field]["items"], "enum": ids}
        elif not ids and field == "required_issues":
            fields[field].update(maxItems=0, description="本版没有 critical 缺口。省略此项。")
        elif not ids:
            fields[field]["description"] = "当前无可选命题。先委托 Analysis 登记待检验的核心假设。"
    return {**function, "parameters": {**params, "properties": {**props, "target": target}}}


def mounted(schemas, groups, resources, *, state=None):
    names = CORE.copy()
    for group in groups:
        names.update(GROUPS.get(group, ()))
    if resources:
        names.update(REMOTE)
    result = []
    for schema in schemas:
        function = schema["function"]
        name = function["name"]
        if name not in names:
            continue
        if name == "runtime_control" and state is not None:
            function = _target_choices(function, state)
        if name == "run_bash":
            function = {**function, "description": (
                "Run a local foreground shell command for ordinary tasks or a spot check. "
                "For dependencies, discover_tools(group='workspace') exposes inspect_environment. "
                "Prefer targeted lookups over walking the home directory or disk. "
                "If the comparison or scientific explanation is itself the assignment, delegate it before doing the work here. "
                "For ordinary file work, supply workspace.inputs and "
                "workspace.outputs and use only project-relative filenames in the command. Its current directory "
                "contains the selected files. Use a fresh directory in $TMPDIR for disposable builds from read-only inputs. "
                "Use workspace.mode=regenerate to recompute, create for new files, edit (default) to keep prior outputs. "
                "For a saved workspace_revision, select inputs by name and from_revision={id, files} "
                "(inputs, outputs or previous), with new output paths in create mode. "
                "Without workspace the command is a read-only probe. No external network authorization. "
                "Check installed dependencies via execute_python(requirements=[\"torch\"]) in group workspace. "
                "SSH and downloads require their separately authorized tools."
            )}
        if name in REMOTE and resources:
            function = {**function, "description": function["description"] + "\nBound SSH resource IDs: " + ", ".join(resources)}
        result.append({**schema, "function": function})
    return result
