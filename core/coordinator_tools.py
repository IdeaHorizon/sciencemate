"""Select coordinator wire schemas from the capabilities granted to this session."""

CORE = {"read_file", "list_files", "run_bash", "run_node", "runtime_control",
        "request_human_input", "write_file", "edit_file", "discover_tools", "web_search"}
REMOTE = {"resource", "remote_exec", "remote_file", "remote_job"}
GROUPS = {
    "workspace": {"search_files", "execute_python", "extract_material"},
    "sources": {"web_fetch", "list_artifacts", "read_artifact", "import_artifact", "save_artifact", "freeze_artifact"},
    "project": {"query_project_status", "task", "write_scratchpad", "concede_obligation", "run_nodes_parallel"},
    "knowledge": {"search_kb", "propose_org_correction", "list_proposals", "resolve_proposal", "curator_audit"},
    "memory": {"load_skill", "memory_write", "memory_note", "memory_recall", "read_profile", "propose_profile_update"},
    "consult": {"consult_other_model"},
    "connections": {"resource"},
}


def mounted(schemas, groups, resources):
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
        if name == "run_bash":
            function = {**function, "description": (
                "Run a local foreground shell command. For ordinary file work, supply workspace.inputs and "
                "workspace.outputs and use only project-relative filenames in the command. Its current directory "
                "contains the selected files. Use a fresh directory in $TMPDIR for disposable builds from read-only inputs. "
                "Publish named outputs on success. Example: run_bash(cmd=\"python clean.py\", workspace={\"inputs\": [\"clean.py\", \"samples.csv\"], \"outputs\": [\"clean.csv\"]}). "
                "Without workspace the command is a read-only probe. No external network or package acquisition; "
                "SSH and downloads require their separately authorized tools."
            )}
        if name == "run_node":
            params = function["parameters"]
            props = dict(params["properties"])
            props["node_inputs"] = {
                "type": "object",
                "description": "Optional native inputs. For a new paper pass complete_manuscript and material_paths. "
                               "The author receives the human request directly. Leave the conclusion open. "
                               "For whole-paper revisions keep the same author.",
                "properties": {
                    "complete_manuscript": {"type": "boolean", "description": "Writing owns the whole article and revisions."},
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
            function = {**function, "parameters": {**params, "properties": props}}
        if name in REMOTE and resources:
            function = {**function, "description": function["description"] + "\nBound SSH resource IDs: " + ", ".join(resources)}
        result.append({**schema, "function": function})
    return result
