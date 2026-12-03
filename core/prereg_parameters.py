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
