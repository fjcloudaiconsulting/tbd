"""Lossless storage for repeated transaction inserts. Never summarise settled rows."""
from itertools import groupby


def pack(preview: dict) -> dict:
    changes = preview["changes"]
    start = next(i for i, c in enumerate(changes) if c["entity"] == "transactions")
    inserts = [c for c in changes if c["entity"] == "transactions"]
    fields = [c["field"] for c in inserts if c["id"] == "new:0"]
    currency = next(c["currency"] for c in inserts if c["field"] == "amount")
    rows = [[c["after"] for c in group] for _, group in groupby(inserts, key=lambda c: c["id"])]
    packed = {
        **preview, "changes": changes[:start] + changes[start + len(inserts):],
        "statement": {"start": start, "fields": fields, "currency": currency, "rows": rows},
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
    inserts = [
        {"entity": "transactions", "id": f"new:{i}", "field": field, "before": None,
         "after": value, "currency": data["currency"] if field == "amount" else None}
        for i, row in enumerate(data["rows"])
        for field, value in zip(data["fields"], row, strict=True)
    ]
    changes, start = result["changes"], data["start"]
    result["changes"] = changes[:start] + inserts + changes[start:]
    return result
