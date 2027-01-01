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
  pendingByAccount(rows, periods, day, [], today)[1] ?? 0;

describe("pendingByAccount", () => {
  it("buckets pending card rows on their expected settlement date like any account", () => {
    const accounts = [{ id: 1, account_type_slug: "credit_card" }];
    const dates = { settled_date: "2027-01-03" };
    const rows = [
      row("2026-12-30", "50", dates),
      row("2026-12-30", "12", { ...dates, type: "income" }),
      row("2026-12-30", "30", { ...dates, linked_transaction_id: 2 }),
      row("2026-12-20", "7", { settled_date: "2026-12-28" }),
    ];
    expect(pendingByAccount(rows, [JAN, DEC], 1, accounts, TODAY)[1]).toBe(-7);
  });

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

  it("ends the last period a month after its own start, not on the cycle day", () => {
    // Closed by hand: the period starts on the 10th, the cycle day is the 1st.
    const offCycle = { ...DEC, start_date: "2026-12-10" };
    expect(total([row("2027-01-09", "10"), row("2027-01-10", "200")], [offCycle], 1)).toBe(-10);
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

  const PAST: BillingPeriod = { id: 3, start_date: "2026-10-01", end_date: "2026-10-31" };
  describe.each([
    ["the list is empty", []],
    ["the list is not loaded", undefined],
    ["no listed period is open", [PAST]],
  ])("when %s", (_name, periods) => {
    it.each([
      // cycle day, today, last day in, first day out
      [1, TODAY, "2026-12-31", "2027-01-01"],
      [15, TODAY, "2027-01-14", "2027-01-15"],
      [15, "2026-12-10", "2026-12-14", "2026-12-15"],
      [15, "2027-01-02", "2027-01-14", "2027-01-15"],
    ])("falls back to the cycle of day %i on %s", (day, today, lastIn, firstOut) => {
      const rows = [row("2026-10-05", "7"), row(lastIn, "10"), row(firstOut, "200")];
      expect(total(rows, periods, day, today)).toBe(-17);
    });
  });

  it("ends a closed period of this cycle on its own end date", () => {
    const closed = { ...DEC, end_date: "2027-01-03" };
    expect(total([row("2027-01-03", "10"), row("2027-01-04", "200")], [closed])).toBe(-10);
  });
});
