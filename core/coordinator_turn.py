"""Durable facts about one user intake, shared by delivery and continuation."""


def identity(state):
    return {"session": getattr(state, "session_id", None),
            "submission": getattr(state, "unattended_submission_id", None),
            "intake": state.hook_state.get("human_intake_ref")}


def record(state, result):
    cause = result.terminal_cause
    wait = state.hook_state.get("scheduled_observation") or {}
    receipt = {**identity(state), "status": result.status, "cause": cause,
               "delivery": any(call.get("name") in {"run_node", "run_nodes_parallel", "freeze_artifact"}
                               for call in getattr(result, "tool_calls", ()))}
    if wait:
        receipt["observation"] = wait
    if state.hook_state.get("coordinator_turn") != receipt:
        if receipt["delivery"] and state.hook_state.get("_conversation_workspace"):
            tasks = state.hook_state.get("_assignment_dispatches", [])
            for call in result.tool_calls:
                if call.get("name") not in {"run_node", "run_nodes_parallel"}:
                    continue
                args = call.get("args") or {}
                if not isinstance(args, dict):
                    continue
                batch = args.get("jobs") if call["name"] == "run_nodes_parallel" else [args]
                for task in batch if isinstance(batch, list) else ():
                    if isinstance(task, dict):
                        inputs = task.get("node_inputs")
                        question = inputs.get("research_question") if isinstance(inputs, dict) else None
                        if text := task.get("task") or question:
                            tasks.append(str(text)[:700])
            state.hook_state["_assignment_dispatches"] = tasks[-8:]
        state.hook_state["coordinator_turn"] = receipt
        state.append_transcript("coordinator_turn_settled", **receipt)
    return receipt


def current(state):
    facts = getattr(state, "hook_state", {})
    receipt = facts.get("coordinator_turn") or {}
    return receipt if receipt and all(receipt.get(k) == v for k, v in identity(state).items()) else {}


def completed(state):
    receipt = current(state)
    return (receipt.get("status") == "completed" and
            receipt.get("cause") in {"model_finished", "hook_terminal_completed"} and
            not receipt.get("observation"))
