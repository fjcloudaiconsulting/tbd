"""Browser-only display names. Keep them out of stored previews and MCP replies."""
from itertools import chain

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.statement_preview import expand
from app.models.account import Account
from app.models.category import Category


def _references(preview: dict) -> tuple[set[int], set[int]]:
    accounts: set[int] = set()
    categories: set[int] = set()
    samples = (s["sample"] for s in preview.get("summaries", ()))
    for c in chain(preview.get("changes", ()), *samples):
        if c["entity"] == "accounts" and c["field"] == "balance_delta" and isinstance(c["id"], int):
            accounts.add(c["id"])
        field = c["field"]
        if field == "account_id" or field.endswith("_account_id"):
            ids = accounts
        elif field == "category_id" or (c["entity"] == "categories" and field == "parent_id"):
            ids = categories
        else:
            continue
        ids.update(v for v in (c["before"], c["after"]) if isinstance(v, int))
    return accounts, categories


async def browser_previews(db: AsyncSession, org_id: int, previews: list[dict]) -> list[dict]:
    """Batch each lookup across the page, then disclose only each card's own names."""
    result = [expand(p).copy() for p in previews]
    refs = [_references(p) for p in result]
    for model, key, groups in (
        (Account, "account_names", [a for a, _ in refs]),
        (Category, "category_names", [c for _, c in refs]),
    ):
        ids = set().union(*groups)
        if not ids:
            continue
        # Count before filtering to this page: a namesake may be absent from every card.
        org_names = select(
            model.id, model.name, func.count().over(partition_by=model.name).label("copies"),
        ).where(model.org_id == org_id).subquery()
        rows = await db.execute(select(org_names).where(org_names.c.id.in_(ids)))
        names = {i: f"{name} (#{i})" if copies > 1 else name for i, name, copies in rows}
        for preview, selected in zip(result, groups, strict=True):
            labels = {str(i): {"untrusted": names[i]} for i in selected if i in names}
            if labels:
                preview["context"] = {**preview["context"], key: labels}
    return result
