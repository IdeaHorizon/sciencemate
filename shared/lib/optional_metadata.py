"""Preserve unparseable optional annotations without granting them authority."""
from copy import deepcopy


def retain_unparsed(metadata, fields):
    records = metadata.get("unparsed_optional_fields")
    records = deepcopy(records) if isinstance(records, list) else (
        [] if records is None else [{"field": "unparsed_optional_fields", "value": records,
                                    "status": "unverified"}])
    for field, expected in fields.items():
        value = metadata.get(field)
        if value is None or isinstance(value, expected):
            continue
        row = {"field": field, "value": deepcopy(value), "expected": expected.__name__,
               "status": "unverified", "note": "Original annotation retained; not consumed as a verification or fulfillment."}
        if row not in records:
            records.append(row)
        metadata.pop(field)
    observations = {}
    for row in records:
        if not isinstance(row, dict):
            continue
        field = row.get("field")
        if field in fields and not (isinstance(metadata.get(field), fields[field]) and metadata[field]):
            observations[field] = "Original unparseable optional annotation retained; scientific status is unverified."
    if records:
        metadata["unparsed_optional_fields"] = records
    return observations
