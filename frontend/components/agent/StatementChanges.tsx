import { changeValue, isNew, text } from "@/lib/agent/present";
import type { ActionChange, StagedAction } from "@/lib/agent/types";
import { focusInset } from "@/lib/styles";

const columns = ["date", "description", "type", "category_id", "amount"];
const grid = "grid grid-cols-2 items-start gap-x-3 gap-y-1 px-5 py-3 @2xl:grid-cols-[6rem_1fr_5rem_7rem_8rem]";

// Only collapse the known, uniform insert shape. Fall back to the full diff
// if a later tool version reports another field or a different settlement.
export function statementChanges(action: StagedAction) {
  const batch: Record<string, ActionChange> = {};
  const rows = new Map<string, Record<string, ActionChange>>();
  let balance: ActionChange | undefined;
  let deletion: ActionChange | undefined;
  for (const change of action.changes) {
    const { entity, id, field, before, after } = change;
    if (entity === "transactions") {
      if (typeof id !== "string" || !isNew(id) || before !== null) return null;
      const row = rows.get(id) ?? {};
      if (field in row) return null;
      row[field] = change;
      rows.set(id, row);
    } else if (entity === "import_batches") {
      if (id !== "new:batch" || before !== null || field in batch) return null;
      batch[field] = change;
    } else if (entity === "accounts" && field === "balance_delta") {
      if (balance) return null;
      balance = change;
    } else if (entity === "import_previews" && field === "user_id") {
      if (deletion || typeof id !== "number" || id !== before || after !== null) return null;
      deletion = change;
    } else return null;
  }
  if (!deletion || deletion.id !== batch.created_by_user_id?.after
    || (balance && balance.id !== batch.account_id?.after)) return null;
  if (!rows.size || rows.size !== batch.row_count?.after || rows.size !== batch.accepted_count?.after
    || !batch.account_id || !batch.source_format || !batch.created_by_user_id
    || Object.keys(batch).length !== 5 || typeof action.context?.skipped_count !== "number") return null;
  for (const row of rows.values()) {
    if (Object.keys(row).length !== 10 || !columns.every((key) => row[key])
      || row.account_id?.after !== batch.account_id?.after || row.status?.after !== "settled"
      || row.is_imported?.after !== true || row.import_batch_id?.after !== "new:batch"
      || row.settled_date?.after !== row.date.after) return null;
  }

  const value = (c: ActionChange) => changeValue(c, "after", undefined, action.context);
  return (
    <div className="@container mt-3 text-sm text-text-primary">
      <div className="space-y-1 px-5 pb-3">
        <p className="font-medium [overflow-wrap:anywhere]">
          New {text(batch.source_format.after).toUpperCase()} statement ·{" "}
          <bdi>{value(batch.account_id)}</bdi>
        </p>
        <p className="text-text-secondary">
          {rows.size} accepted · {text(action.context.skipped_count)} skipped · Imported and settled on each transaction date
        </p>
        {balance && <p>Balance change <bdi className="font-medium tabular-nums">{value(balance)}</bdi></p>}
      </div>
      <div role="region" aria-label="Statement transactions" tabIndex={0}
        className={`max-h-[50vh] overflow-y-auto border-y border-border-subtle ${focusInset}`}>
        <div aria-hidden className={`${grid} sticky top-0 hidden bg-surface-raised text-xs font-medium text-text-secondary @2xl:grid`}>
          <span>Date</span><span>Description</span><span>Type</span><span>Category</span><span className="text-right">Amount</span>
        </div>
        <ol className="divide-y divide-border-subtle">
          {Array.from(rows, ([id, row]) => (
            <li key={id} className={`${grid} tabular-nums [overflow-wrap:anywhere]`}>
              <time className="text-text-secondary" dateTime={value(row.date)}>{value(row.date)}</time>
              <bdi className="col-span-2 row-start-2 @2xl:col-span-1 @2xl:row-auto">{value(row.description)}</bdi>
              <span className="capitalize text-text-secondary">{value(row.type)}</span>
              <bdi className="text-right text-text-secondary @2xl:text-left">{value(row.category_id)}</bdi>
              <bdi className="col-start-2 row-start-1 text-right font-medium @2xl:col-auto @2xl:row-auto">{value(row.amount)}</bdi>
            </li>
          ))}
        </ol>
      </div>
    </div>
  );
}
