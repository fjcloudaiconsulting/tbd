"""Lossless storage for repeated transaction inserts. Never summarise settled rows."""
from itertools import groupby


def pack(preview: dict) -> dict:
    changes = preview["changes"]
    start = next(i for i, c in enumerate(changes) if c["entity"] == "transactions")
    inserts = [c for c in changes if c["entity"] == "transactions"]
    first = {c["field"]: c["after"] for c in inserts if c["id"] == "new:0"}
    shared = {key: first[key] for key in ("account_id", "status", "is_imported", "import_batch_id")}
    fields = [key for key in first if key not in shared and key != "settled_date"]
    currency = next(c["currency"] for c in inserts if c["field"] == "amount")
    rows = [
        [c["after"] for c in group if c["field"] in fields]
        for _, group in groupby(inserts, key=lambda c: c["id"])
    ]
    packed = {
        **preview, "changes": changes[:start] + changes[start + len(inserts):],
        "statement": {
            "start": start, "columns": list(first), "shared": shared,
            "fields": fields, "currency": currency, "rows": rows,
        },
    }
    # Fail closed if a new field or different insert shape breaks the encoding.
    if expand(packed) != preview:
        raise ValueError("Statement preview did not round-trip")
    return packed


def expand(preview: dict) -> dict:
    if "statement" not in preview:
        return preview
    result = preview.copy()
    data = result.pop("statement")
    inserts = []
    for i, row in enumerate(data["rows"]):
        values = dict(zip(data["fields"], row, strict=True))
        values.update(data["shared"])
        values["settled_date"] = values["date"]
        for field in data["columns"]:
            inserts.append({
                "entity": "transactions", "id": f"new:{i}", "field": field, "before": None,
                "after": values[field], "currency": data["currency"] if field == "amount" else None,
            })
    changes, start = result["changes"], data["start"]
    result["changes"] = changes[:start] + inserts + changes[start:]
    return result
