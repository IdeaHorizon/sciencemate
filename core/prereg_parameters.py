"""Read the machine-comparable part of a frozen protocol without rewriting its scientific text."""

from typing import Any


def declared_execution_contract(metadata: dict[str, Any]) -> Any:
    declaration = metadata.get("execution_contract")
    fields = declaration if isinstance(declaration, dict) else {}
    version = fields.get("version") if isinstance(declaration, dict) else declaration
    if type(version) not in (int, str) or version not in (1, "1", "v1"):
        return declaration

    # Older producers embedded the protocol narrative in this object or stored
    # just its version. Their explicit expected_params is the comparison map.
    # Never infer parameters from the prose, or mask a malformed explicit map.
    params = fields.get("scientific_params", metadata.get("expected_params"))
    if "scientific_params" not in fields and (not isinstance(params, dict) or not params):
        return declaration
    return {**fields, "version": 1, "scientific_params": params,
            "runtime_params": fields.get("runtime_params", metadata.get("runtime_params", {}))}


def valid_execution_contract(contract: Any) -> bool:
    return (isinstance(contract, dict) and type(contract.get("version")) is int
            and contract["version"] == 1 and isinstance(contract.get("scientific_params"), dict)
            and isinstance(contract.get("runtime_params", {}), dict))


def same_parameters(first: Any, second: Any) -> bool:
    """Compare JSON structure, preserving key boundaries, booleans and empty objects."""
    import json
    try:
        return json.dumps(first, sort_keys=True, allow_nan=False) == json.dumps(
            second, sort_keys=True, allow_nan=False)
    except (ValueError, TypeError):
        return False


FORMAL_FIELDS = ("metric", "denominator", "comparator", "measurement_stage", "data_version",
                 "success_rule", "failure_rule", "on_exhaustion")


def formal_execution_contract(metadata: dict, supplement: dict | None = None) -> dict:
    """Resolve, never infer, the comparison map and conditions of a new test.

    A test may add details to an archived protocol. It cannot contradict one
    of the protocol's explicit commitments, even via a different JSON type.
    Older snapshots continue to use declared_execution_contract for reading.
    """
    from core.planned_task_proposal import ProposalPending

    def invalid(detail, **facts):
        raise ProposalPending("formal_execution_contract_invalid", detail, **facts)

    declared = metadata.get("execution_contract", {})
    if not isinstance(declared, dict):
        declared = {"version": declared}
    if supplement is not None and not isinstance(supplement, dict):
        invalid("execution_contract must be an object")
    fields = dict(declared)
    for key, value in (supplement or {}).items():
        if key in fields and not same_parameters(fields[key], value):
            if key != "version" or any(type(v) not in (str, int) or v not in ("1", "v1", 1)
                                       for v in (fields[key], value)):
                invalid(f"execution_contract.{key} conflicts with the frozen protocol")
        fields[key] = value
    fields.setdefault("version", 1)
    contract = declared_execution_contract({**metadata, "execution_contract": fields})
    if not valid_execution_contract(contract) or not same_parameters(contract, contract):
        invalid("A finite v1 execution_contract with scientific_params or frozen expected_params is required")
    params = contract["scientific_params"]
    if not params or any(not isinstance(key, str) or not key.strip() for key in params):
        invalid("scientific_params must name the committed scientific parameters")
    if "expected_params" in metadata and not same_parameters(metadata["expected_params"], params):
        invalid("Frozen expected_params conflicts with scientific_params. Amend the protocol first.")
    if set(params).intersection(contract.get("runtime_params", {})):
        invalid("A scientific parameter cannot also be a runtime parameter")
    if "randomized" in contract and type(contract["randomized"]) is not bool:
        invalid("Specify randomized as a boolean")
    seed_required = contract.get("randomized") or any(key in params for key in ("seed", "seeds"))
    required = (*FORMAL_FIELDS, *(("seed_rule",) if seed_required else ()))
    missing = [key for key in required
               if not isinstance(contract.get(key), str) or not contract[key].strip()]
    if type(contract.get("max_remedies")) is not int or contract["max_remedies"] < 0:
        missing.append("max_remedies")
    if missing:
        invalid(f"Analysis must declare {', '.join(missing)} before formal use", missing=missing)
    for field in ("implementation", "verification"):
        if field in contract and not isinstance(contract[field], dict):
            invalid(f"execution_contract.{field} must be an object")
    return contract
