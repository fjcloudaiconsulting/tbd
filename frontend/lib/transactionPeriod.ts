import type { Account, Transaction } from "@/lib/types";

type AccountType = Pick<Account, "id" | "account_type_slug">;

// Match effective_period_date_expr for links and totals computed in the browser.
export function transactionPeriodDate(tx: Transaction, accounts: readonly AccountType[]) {
  if (tx.type === "expense" && tx.linked_transaction_id == null && !tx.is_manual_adjustment &&
      accounts.find((a) => a.id === tx.account_id)?.account_type_slug === "credit_card") {
    return tx.date;
  }
  return tx.settled_date ?? tx.date;
}

export function transactionHighlightHref(tx: Transaction, accounts: readonly AccountType[]) {
  const day = transactionPeriodDate(tx, accounts);
  const params = new URLSearchParams({
    account_id: String(tx.account_id),
    transaction_id: String(tx.id),
    date_from: day,
    date_to: day,
  });
  return `/transactions?${params.toString()}`;
}
