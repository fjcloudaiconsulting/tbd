/**
 * TBD-864: a purchase planned for a later month stays out of the per-account
 * "Pending" figure until that month starts. Amounts are asymmetric so a wrong
 * subset cannot add up to the right total.
 */
import { pendingByAccount } from "@/lib/pendingByAccount";
import type { BillingPeriod, Transaction } from "@/lib/types";

const TODAY = "2026-12-26";
const DEC: BillingPeriod = { id: 1, start_date: "2026-12-01", end_date: null };
const JAN: BillingPeriod = { id: 2, start_date: "2027-01-01", end_date: "2027-01-31" };

function row(date: string, amount: string, extra: Partial<Transaction> = {}): Transaction {
  return {
    account_id: 1, type: "expense", status: "pending", date, settled_date: null,
    amount, is_reverted: false, ...extra,
  } as unknown as Transaction;
}

const total = (rows: Transaction[], periods?: BillingPeriod[], day = 1, today = TODAY) =>
  pendingByAccount(rows, periods, day, today)[1] ?? 0;

describe("pendingByAccount", () => {
  it.each([
    ["the next period is on the roster", [JAN, DEC]],
    ["the current period is the last one", [DEC]],
  ])("leaves out later months when %s", (_name, periods) => {
    const rows = [row("2026-12-31", "10"), row("2027-01-01", "200"), row("2027-02-10", "4000")];
    expect(total(rows, periods)).toBe(-10);
  });

  it("counts the row once its month is the current one", () => {
    const rolled = [{ ...DEC, end_date: "2026-12-31" }, { ...JAN, end_date: null }];
    expect(total([row("2027-01-10", "200")], rolled, 1, "2027-01-02")).toBe(-200);
  });

  it("keeps old rows from earlier months", () => {
    expect(total([row("2026-10-05", "7")], [JAN, DEC])).toBe(-7);
  });

  it("goes by the expected settlement date when there is one", () => {
    const rows = [
      row("2026-12-20", "200", { settled_date: "2027-01-10" }),
      row("2026-12-20", "10", { settled_date: "2026-12-28" }),
    ];
    expect(total(rows, [JAN, DEC])).toBe(-10);
  });

  it("uses the roster's next start over the cycle day", () => {
    // A stretched December: January starts on the 5th.
    const late = { ...JAN, start_date: "2027-01-05" };
    expect(total([row("2027-01-04", "10"), row("2027-01-05", "200")], [late, DEC])).toBe(-10);
  });

  it("projects the end from a mid-month cycle day", () => {
    const mid = { ...DEC, start_date: "2026-12-15" };
    expect(total([row("2027-01-14", "10"), row("2027-01-15", "200")], [mid], 15)).toBe(-10);
  });

  it("never cuts before today when the open period is overdue for closing", () => {
    const stale = { ...DEC, start_date: "2026-10-01" };
    expect(total([row(TODAY, "10"), row("2026-12-27", "200")], [stale])).toBe(-10);
  });

  it("nets income against expense and skips reverted rows", () => {
    const rows = [
      row("2026-12-20", "10"),
      row("2026-12-20", "35", { type: "income" }),
      row("2026-12-20", "500", { is_reverted: true }),
    ];
    expect(total(rows, [DEC])).toBe(25);
  });

  it("counts everything while the periods are unknown", () => {
    expect(total([row("2027-01-10", "200")])).toBe(-200);
  });
});
