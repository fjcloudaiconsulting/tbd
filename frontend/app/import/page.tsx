"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Fragment, Suspense, useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import useSWR from "swr";
import { apiFetch, ApiResponseError, extractErrorMessage } from "@/lib/api";
import AppShell from "@/components/AppShell";
import CategorySelect from "@/components/ui/CategorySelect";
import Spinner from "@/components/ui/Spinner";
import ImportMarkAsTransferModal from "@/components/transactions/ImportMarkAsTransferModal";
import CsvFormatHelp from "@/components/import/CsvFormatHelp";
import { input, label, btnPrimary, btnSecondary, card, cardHeader, cardTitle, error as errorCls, pageTitle, badgeWarning, badgeError, badgeInfo } from "@/lib/styles";
import { maskMoneyText } from "@/lib/format";
import { useAiStatus } from "@/lib/hooks/use-ai-status";
import { useMoney } from "@/lib/hooks/use-org-currency";
import type {
  Account,
  Category,
  ImportConfirmResponse,
  ImportConfirmRow,
  ImportPreviewResponse,
  ImportPreviewRow,
} from "@/lib/types";


type Step = "upload" | "preview" | "results";

// L3.2 OFX parser has a 10s server-side budget. Frontend default 10s
// races the server and can abort just before a valid response. Give
// the import flow a 15s margin so a parse near the cap doesn't show
// the user an ApiTimeoutError when the server actually succeeded.
const IMPORT_REQUEST_TIMEOUT_MS = 15_000;

// Transfer-pill UI state (parallel map keyed by row_number — UI only,
// independent of the confirm-payload row state).
type TransferUiState = {
  panelOpen: boolean;
  pairAccepted: boolean;
  selectedCandidateId: number | null;
  dropAccepted: boolean;
  // Manual "Mark as transfer..." choice for un-flagged rows. When set, the
  // row will be confirmed as create_transfer_pair with this as partner.
  markTransferDestAccountId: number | null;
};

/**
 * Build a confirm-payload row by combining the existing row state with the
 * preview detector outputs and per-row transfer-pill UI state. Pure function
 * (no side effects) so it can be unit-tested or batch-mapped.
 *
 * Action precedence (per spec §4.6):
 *   1. is_duplicate_of_linked_leg + dropAccepted → "drop_as_duplicate"
 *   2. transfer_match_action != "none" + user-confirmed pair → "pair_with_existing"
 *   3. a picked recurring occurrence (TBD-755) → "bind_occurrence"
 *   4. manual "Mark as transfer..." → "create_transfer_pair"
 *   5. otherwise → "create"
 *
 * Notes:
 * - skip semantics (UI-only "don't import this row") is unchanged. drop_as_duplicate
 *   is server-side: the row is still submitted, backend skips it after revalidation.
 * - When dropAccepted is FALSE on an is_duplicate_of_linked_leg row, we fall
 *   through to the pair / create branches: the user implicitly chose "Keep both",
 *   meaning the row imports as a regular transaction (or pairs if they also
 *   accepted a pair candidate).
 */
function buildConfirmRow(
  rowState: ImportConfirmRow,
  preview: ImportPreviewRow,
  ui: TransferUiState,
  // Index into preview.occurrence_candidates; null/undefined imports plain.
  bindPick?: number | null,
): ImportConfirmRow {
  const isDup = preview.is_duplicate_of_linked_leg;
  const matchAction = preview.transfer_match_action;

  if (isDup && ui.dropAccepted) {
    return {
      ...rowState,
      action: "drop_as_duplicate",
      duplicate_of_transaction_id: preview.duplicate_candidate?.id ?? null,
      pair_with_transaction_id: null,
      transfer_category_id: null,
      recategorize: undefined,
    };
  }

  const hasPairChoice =
    matchAction === "pair_with" || matchAction === "suggest_pair"
      ? ui.pairAccepted
      : matchAction === "choose_candidate"
      ? ui.selectedCandidateId !== null
      : false;

  if (matchAction !== "none" && hasPairChoice) {
    const partnerId =
      matchAction === "choose_candidate"
        ? ui.selectedCandidateId
        : preview.pair_with_transaction_id ?? null;
    return {
      ...rowState,
      action: "pair_with_existing",
      pair_with_transaction_id: partnerId,
      duplicate_of_transaction_id: null,
      transfer_category_id: null,
      recategorize: true,
    };
  }

  const occ = bindPick != null ? preview.occurrence_candidates?.[bindPick] : undefined;
  if (occ) {
    return {
      ...rowState,
      action: "bind_occurrence",
      bind_recurring_id: occ.recurring_id,
      bind_due_date: occ.due_date,
      bind_occurrence_id: occ.occurrence_id,
      pair_with_transaction_id: null,
      duplicate_of_transaction_id: null,
      transfer_category_id: null,
      recategorize: undefined,
    };
  }

  // Manual "Mark as transfer..." — the user flagged an un-detected row
  // and picked a destination account. Backend creates the CSV leg + a
  // synthetic partner leg on the chosen account, atomically.
  if (ui.markTransferDestAccountId !== null) {
    return {
      ...rowState,
      action: "create_transfer_pair",
      partner_account_id: ui.markTransferDestAccountId,
      pair_with_transaction_id: null,
      duplicate_of_transaction_id: null,
      transfer_category_id: null,
      recategorize: true,
    };
  }

  return {
    ...rowState,
    action: "create",
    pair_with_transaction_id: null,
    duplicate_of_transaction_id: null,
    transfer_category_id: null,
    recategorize: undefined,
  };
}

export default function ImportPage() {
  return (
    <Suspense>
      <ImportPageContent />
    </Suspense>
  );
}

function ImportPageContent() {
  const money = useMoney();
  const router = useRouter();
  const searchParams = useSearchParams();

  // ── Shared data ──────────────────────────────────────────────────────────
  const { data: accounts } = useSWR<Account[]>("accounts", () => apiFetch<Account[]>("/api/v1/accounts"));
  const { data: categories, mutate: mutateCategories } = useSWR<Category[]>("categories", () => apiFetch<Category[]>("/api/v1/categories"));

  const activeAccounts = useMemo(() => accounts?.filter((a) => a.is_active) ?? [], [accounts]);
  const defaultAccount = useMemo(() => activeAccounts.find((a) => a.is_default), [activeAccounts]);

  // Group categories by type for the dropdown
  const expenseCategories = useMemo(
    () => categories?.filter((c) => c.type === "expense" || c.type === "both") ?? [],
    [categories],
  );
  const incomeCategories = useMemo(
    () => categories?.filter((c) => c.type === "income" || c.type === "both") ?? [],
    [categories],
  );

  // ── Step state ───────────────────────────────────────────────────────────
  const [step, setStep] = useState<Step>("upload");
  const [errorMsg, setErrorMsg] = useState("");
  // Layer B preflight: when the upload returns
  // ``detail.code === "missing_category_type"`` we render a targeted
  // empty-state with a deep link to /categories instead of a plain banner.
  // Cleared on every new upload attempt and when the user navigates back.
  const [missingTypes, setMissingTypes] = useState<string[] | null>(null);
  const [loading, setLoading] = useState(false);

  // Upload step
  const [file, setFile] = useState<File | null>(null);
  const [accountId, setAccountId] = useState<number | "">("");

  // Preview step
  const [preview, setPreview] = useState<ImportPreviewResponse | null>(null);
  const [rowStates, setRowStates] = useState<ImportConfirmRow[]>([]);
  const [defaultCategoryId, setDefaultCategoryId] = useState<number | "">("");

  // Transfer-pill UI state (parallel map keyed by row_number — UI only).
  // Confirm-payload mapping happens via buildConfirmRow at submit time.
  const [transferUi, setTransferUi] = useState<Record<number, TransferUiState>>({});

  // TBD-755: the recurring occurrence each row settles, keyed by row_number:
  // an index into occurrence_candidates, null for "import as a plain row",
  // absent while a choose_occurrence row still needs a pick.
  const [bindPick, setBindPick] = useState<Record<number, number | null>>({});

  // Review pairings filter — when ON, table only renders rows with a
  // transfer detector match (Detector 1 or Detector 2).
  const [reviewPairingsOnly, setReviewPairingsOnly] = useState(false);

  // Results step
  const [results, setResults] = useState<ImportConfirmResponse | null>(null);
  // TBD-737: one idempotency key per preview. A retried confirm of the same
  // preview reuses it, so the server resumes or replays instead of importing
  // twice; a new upload gets a new key.
  const ai = useAiStatus();
  const [sharedId, setSharedId] = useState("");
  const [copyStatus, setCopyStatus] = useState("");
  const [sharing, setSharing] = useState(false);
  const [confirmKey, setConfirmKey] = useState("");

  // Pre-select account from URL param or default
  useEffect(() => {
    const paramId = searchParams.get("account");
    if (paramId) {
      // eslint-disable-next-line react-hooks/set-state-in-effect -- pre-select the import account from the ?account URL param, falling back to the default account
      setAccountId(Number(paramId));
    } else if (defaultAccount && accountId === "") {
      setAccountId(defaultAccount.id);
    }
  }, [defaultAccount, searchParams, accountId]);

  // ── Upload handler ───────────────────────────────────────────────────────
  const handleUpload = useCallback(async () => {
    if (!file || accountId === "") return;
    setErrorMsg("");
    setMissingTypes(null);
    setLoading(true);

    const formData = new FormData();
    formData.append("file", file);
    formData.append("account_id", accountId.toString());

    // Route by file extension first, then content-sniff as a fallback.
    // Rule: an explicit ``.ofx``/``.tab``/``.csv`` extension is ALWAYS respected
    // (no sniffing, no behavior change). Only for AMBIGUOUS names (``.txt``,
    // no extension, etc.) do we peek at the file head — a real ABN AMRO export
    // the browser/OS saved as ``.txt`` would otherwise hit the CSV parser and
    // yield a confusing error. ABN ``.TAB`` rows have exactly 8 tab-separated
    // fields, so a first non-empty line that splits into 8 tab-delimited
    // columns routes to the tab parser; anything else (or any read error)
    // defaults to CSV. Both endpoints share the multipart request and
    // ImportPreviewResponse shape; confirm echoes ``source_format``.
    const lowerName = file.name.toLowerCase();
    let previewEndpoint: string;
    if (lowerName.endsWith(".ofx")) {
      previewEndpoint = "/api/v1/import/ofx/preview";
    } else if (lowerName.endsWith(".tab")) {
      previewEndpoint = "/api/v1/import/tab/preview";
    } else if (lowerName.endsWith(".csv")) {
      // Explicit CSV is always respected, even if the content contains tabs.
      previewEndpoint = "/api/v1/import/preview";
    } else {
      // Ambiguous extension: sniff only the head of the file. Default to CSV
      // on any error so a malformed/unreadable file still hits the CSV path.
      previewEndpoint = "/api/v1/import/preview";
      try {
        const head = await file.slice(0, 4096).text();
        const firstLine = head.split("\n").find((line) => line.trim() !== "");
        if (firstLine !== undefined && firstLine.split("\t").length === 8) {
          previewEndpoint = "/api/v1/import/tab/preview";
        }
      } catch {
        // Keep the CSV default on any read/decode error.
      }
    }

    try {
      const data = await apiFetch<ImportPreviewResponse>(previewEndpoint, {
        method: "POST",
        body: formData,
        timeoutMs: IMPORT_REQUEST_TIMEOUT_MS,
      });
      setPreview(data);
      setSharedId("");
      setConfirmKey(crypto.randomUUID());

      // Initialize row states from preview
      setRowStates(
        data.rows.map((r: ImportPreviewRow) => ({
          row_number: r.row_number,
          fitid: r.fitid,
          bank_id: r.bank_id,
          account_type_ofx: r.account_type_ofx,
          date: r.date,
          description: r.description,
          amount: r.amount,
          type: r.type,
          category_id: r.suggested_category_id ?? null,
          skip: r.is_duplicate, // pre-skip duplicates
          action: "create" as const,
          suggested_category_id: r.suggested_category_id ?? null,
          suggestion_source: r.suggestion_source ?? null,
        })),
      );

      // Initialize transfer-pill UI state per row from preview detectors.
      const ui: Record<number, TransferUiState> = {};
      const picks: Record<number, number | null> = {};
      data.rows.forEach((r: ImportPreviewRow) => {
        if (r.occurrence_match_action === "bind") picks[r.row_number] = 0;
        else if (r.occurrence_match_action === "suggest_bind") picks[r.row_number] = null;
        ui[r.row_number] = {
          panelOpen: false,
          // pair_with (same_day) defaults checked. suggest_pair (near_date)
          // defaults unchecked. choose_candidate stays unchecked until user picks.
          pairAccepted: r.transfer_match_action === "pair_with",
          selectedCandidateId: null,
          dropAccepted: r.is_duplicate_of_linked_leg, // default Drop
          markTransferDestAccountId: null,
        };
      });
      setTransferUi(ui);
      setBindPick(picks);

      setStep("preview");
    } catch (err) {
      // Layer B: structured 400 with code=missing_category_type. The
      // backend's payload lists exactly which types are missing
      // (expense, income, or both) so the UI can render a deep link
      // to /categories without string-matching the message.
      if (
        err instanceof ApiResponseError &&
        err.code === "missing_category_type" &&
        err.detail &&
        typeof err.detail === "object" &&
        Array.isArray((err.detail as { missing_types?: unknown }).missing_types)
      ) {
        const types = (err.detail as { missing_types: unknown[] }).missing_types
          .filter((t): t is string => typeof t === "string");
        setMissingTypes(types);
        setErrorMsg("");
      } else {
        setErrorMsg(extractErrorMessage(err, "Failed to parse file"));
      }
    } finally {
      setLoading(false);
    }
  }, [file, accountId]);

  // ── Confirm handler ──────────────────────────────────────────────────────
  const handleConfirm = useCallback(async (share = false) => {
    if (!preview || defaultCategoryId === "") return;
    setSharing(share);
    setErrorMsg("");
    setLoading(true);

    // Map every row through buildConfirmRow so action / partner-id /
    // duplicate-id reflect the user's per-row transfer choices.
    const previewByRow = new Map(preview.rows.map((r) => [r.row_number, r]));
    const defaultUi: TransferUiState = {
      panelOpen: false,
      pairAccepted: false,
      selectedCandidateId: null,
      dropAccepted: false,
      markTransferDestAccountId: null,
    };
    const payloadRows = rowStates.map((rs) => {
      const pv = previewByRow.get(rs.row_number);
      if (!pv) return rs;
      const ui = transferUi[rs.row_number] ?? defaultUi;
      return buildConfirmRow(rs, pv, ui, bindPick[rs.row_number]);
    });

    try {
      const options = {
        method: "POST",
        body: JSON.stringify({
          account_id: preview.account_id,
          default_category_id: defaultCategoryId,
          rows: payloadRows,
          // Each confirm creates an import batch, so echo the filename and format
          // from preview. Legacy CSV responses predate the format field.
          file_name: preview.file_name,
          source_format: preview.source_format ?? "csv",
          idempotency_key: confirmKey,
        }),
        timeoutMs: IMPORT_REQUEST_TIMEOUT_MS,
      };
      if (share) {
        const { preview_id } = await apiFetch<{ preview_id: string }>("/api/v1/import/handoff", options);
        setSharedId(preview_id);
        setCopyStatus("");
        return;
      }
      const data = await apiFetch<ImportConfirmResponse>("/api/v1/import/confirm", options);
      setResults(data);
      setStep("results");
    } catch (err) {
      setErrorMsg(extractErrorMessage(err, share ? "Could not share the preview" : "Import failed"));
    } finally {
      setSharing(false);
      setLoading(false);
    }
  }, [preview, defaultCategoryId, rowStates, transferUi, bindPick, confirmKey]);

  // ── Row update helpers ───────────────────────────────────────────────────
  const updateRow = useCallback((rowNum: number, patch: Partial<ImportConfirmRow>) => {
    setRowStates((prev) =>
      prev.map((r) => (r.row_number === rowNum ? { ...r, ...patch } : r)),
    );
  }, []);

  const updateTransferUi = useCallback((rowNum: number, patch: Partial<TransferUiState>) => {
    setTransferUi((prev) => ({
      ...prev,
      [rowNum]: { ...(prev[rowNum] ?? {
        panelOpen: false,
        pairAccepted: false,
        selectedCandidateId: null,
        dropAccepted: false,
        markTransferDestAccountId: null,
      }), ...patch },
    }));
  }, []);

  // Modal state — when set, opens ImportMarkAsTransferModal for that row.
  const [markTransferModalRow, setMarkTransferModalRow] = useState<ImportPreviewRow | null>(null);

  const pickBind = useCallback((rowNum: number, idx: number | null) => {
    setBindPick((prev) => ({ ...prev, [rowNum]: idx }));
    // A bound row is not also a manual transfer.
    if (idx !== null) updateTransferUi(rowNum, { markTransferDestAccountId: null });
  }, [updateTransferUi]);

  const activeRows = rowStates.filter((r) => !r.skip);
  const skipCount = rowStates.filter((r) => r.skip).length;
  // choose_occurrence rows block confirm until the user picks (or opts out).
  const bindPicksNeeded =
    preview?.rows.filter(
      (r, idx) =>
        r.occurrence_match_action === "choose_occurrence" &&
        !rowStates[idx]?.skip &&
        !(r.row_number in bindPick),
    ).length ?? 0;

  // ── Render ───────────────────────────────────────────────────────────────
  return (
    <AppShell>
    <div className="mx-auto max-w-6xl space-y-6 p-6">
      <div className="flex items-center justify-between">
        <h1 className={pageTitle}>Import Transactions</h1>
        <button onClick={() => router.back()} className={btnSecondary}>
          Back
        </button>
      </div>

      {errorMsg && <div className={errorCls}>{errorMsg}</div>}

      {missingTypes && missingTypes.length > 0 && (
        <div
          className={`${card} p-6`}
          role="alert"
          data-testid="missing-category-type-error"
        >
          <p className="font-medium text-text-primary">
            {missingTypes.length === 2
              ? "Add an income and an expense category to continue."
              : missingTypes[0] === "expense"
                ? "This import has expense rows but you have no expense category."
                : "This import has income rows but you have no income category."}
          </p>
          <p className="mt-2 text-sm text-text-secondary">
            Categories are required so each imported row can land somewhere
            meaningful. You can restore the starter set from the Categories
            page, or add your own.
          </p>
          <Link
            href="/categories"
            className={btnPrimary + " mt-4 inline-flex items-center sm:min-h-0"}
          >
            Go to Categories
          </Link>
        </div>
      )}

      {categories === undefined && (
        <div className={card}>
          <Spinner />
        </div>
      )}

      {categories?.length === 0 && (
        <div className={`${card} p-10 text-center`}>
          <p className="text-text-secondary">No categories yet.</p>
          <p className="mt-2 text-sm text-text-muted">
            Add at least one category before importing transactions.
          </p>
          <Link
            href="/categories"
            className={btnPrimary + " mt-4 inline-flex items-center sm:min-h-0"}
          >
            Go to Categories
          </Link>
        </div>
      )}

      {step === "upload" && categories && categories.length > 0 && (
        <CsvFormatHelp />
      )}

      {/* ── Step 1: Upload ──────────────────────────────────────────────── */}
      {step === "upload" && categories && categories.length > 0 && (
        <div className={card}>
          <div className={cardHeader}>
            <h2 className={cardTitle}>Upload File</h2>
          </div>
          <div className="space-y-4 p-6">
            <div>
              <label htmlFor="import-target-account" className={label}>Target Account</label>
              <select
                id="import-target-account"
                value={accountId}
                onChange={(e) => setAccountId(e.target.value === "" ? "" : Number(e.target.value))}
                className={input}
              >
                <option value="">Select account...</option>
                {activeAccounts.map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.name} ({a.currency})
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label htmlFor="import-csv-file" className={label}>CSV, OFX or ABN AMRO .TAB File</label>
              <input
                id="import-csv-file"
                type="file"
                accept=".csv,.ofx,.OFX,.tab,.TAB"
                onChange={(e) => setFile(e.target.files?.[0] ?? null)}
                className="block w-full text-sm text-text-secondary file:mr-4 file:rounded-md file:border-0 file:bg-accent file:px-4 file:py-2 file:text-sm file:font-medium file:text-accent-text hover:file:bg-accent-hover"
              />
            </div>
            <button
              onClick={handleUpload}
              disabled={!file || accountId === "" || loading}
              className={btnPrimary + " w-full sm:min-h-0 sm:w-auto"}
            >
              {loading ? "Parsing..." : "Upload & Preview"}
            </button>
          </div>
        </div>
      )}

      {/* ── Step 2: Preview ─────────────────────────────────────────────── */}
      {step === "preview" && preview && categories && categories.length > 0 && (() => {
        // Account selected at upload time. Drives the eligible-for-manual-mark
        // check (need at least one OTHER same-currency account).
        const currentImportAccount = accounts?.find((a) => a.id === preview.account_id);
        const eligibleForManualMark =
          !!currentImportAccount &&
          (accounts?.filter(
            (a) =>
              a.id !== preview.account_id &&
              a.currency === currentImportAccount.currency &&
              a.is_active,
          ).length ?? 0) > 0;

        // Lookup map for rendering "Will create transfer to <name>" pill.
        const accountsById = new Map((accounts ?? []).map((a) => [a.id, a]));

        // Show the Transfer column when ANY row has a detector hit OR when
        // manual marking is possible (so even on a no-detector-hit import the
        // column appears with per-row "Mark as transfer..." buttons).
        const hasAnyTransferState =
          preview.auto_paired_count +
            preview.suggested_pair_count +
            preview.multi_candidate_count +
            preview.duplicate_of_linked_count >
            0 || eligibleForManualMark;
        return (
        <div className="space-y-4">
          {/* Summary bar */}
          <div className={card}>
            <div className="flex flex-col gap-3 px-6 py-4 text-sm sm:flex-row sm:flex-wrap sm:items-center sm:gap-4">
              <span className="font-medium text-text-primary">{preview.file_name}</span>
              <span className="text-text-muted">{preview.total_rows} transactions</span>
              {preview.duplicate_count > 0 && (
                <span className="rounded bg-warning-dim px-2 py-0.5 text-warning">
                  {preview.duplicate_count} duplicates
                </span>
              )}
              {preview.auto_paired_count > 0 && (
                <span className="rounded bg-accent/10 px-2 py-0.5 text-accent">
                  {preview.auto_paired_count} auto-paired
                </span>
              )}
              {preview.suggested_pair_count > 0 && (
                <span className={badgeWarning}>
                  {preview.suggested_pair_count} possible transfers
                </span>
              )}
              {preview.multi_candidate_count > 0 && (
                <span className={badgeWarning}>
                  {preview.multi_candidate_count} need a pick
                </span>
              )}
              {preview.duplicate_of_linked_count > 0 && (
                <span className={badgeError}>
                  {preview.duplicate_of_linked_count} dup of linked leg
                </span>
              )}
              {(preview.bind_count ?? 0) > 0 && (
                <span className={badgeInfo}>
                  {preview.bind_count} settle a recurring payment
                </span>
              )}
            </div>
          </div>

          {/* Default category */}
          <div className={card}>
            <div className="p-6">
              <label htmlFor="import-default-category" className={label}>
                Default Category (applied to rows without a specific category)
              </label>
              <select
                id="import-default-category"
                value={defaultCategoryId}
                onChange={(e) => setDefaultCategoryId(e.target.value === "" ? "" : Number(e.target.value))}
                className={input + " max-w-sm"}
              >
                <option value="">Select default category...</option>
                {categories?.filter((c) => !c.parent_id).map((c) => (
                  <option key={c.id} value={c.id}>{c.name}</option>
                ))}
              </select>
            </div>
          </div>

          {/* Review pairings filter toggle */}
          <div className={card}>
            <div className="flex flex-col gap-2 px-6 py-3 text-sm sm:flex-row sm:items-center sm:gap-4">
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={reviewPairingsOnly}
                  onChange={(e) => setReviewPairingsOnly(e.target.checked)}
                  className="rounded border-border"
                  data-testid="review-pairings-toggle"
                />
                <span className="font-medium text-text-primary">Review pairings only</span>
              </label>
              <span className="text-text-muted">
                {preview.auto_paired_count} auto-paired ·{" "}
                {preview.suggested_pair_count} suggested ·{" "}
                {preview.multi_candidate_count} multi-candidate ·{" "}
                {preview.duplicate_of_linked_count} duplicate
              </span>
            </div>
          </div>

          {/* Preview table */}
          <div className={card + " overflow-x-auto"}>
            <table className="w-full min-w-[720px] text-sm">
              <thead>
                <tr className="border-b border-border text-left">
                  <th className="px-4 py-3 text-xs font-medium uppercase tracking-wider text-text-muted">Skip</th>
                  <th className="px-4 py-3 text-xs font-medium uppercase tracking-wider text-text-muted">Date</th>
                  <th className="px-4 py-3 text-xs font-medium uppercase tracking-wider text-text-muted">Description</th>
                  <th className="px-4 py-3 text-xs font-medium uppercase tracking-wider text-text-muted">Amount</th>
                  <th className="px-4 py-3 text-xs font-medium uppercase tracking-wider text-text-muted">Type</th>
                  <th className="px-4 py-3 text-xs font-medium uppercase tracking-wider text-text-muted">Category</th>
                  {hasAnyTransferState && (
                    <th className="px-4 py-3 text-xs font-medium uppercase tracking-wider text-text-muted">Transfer</th>
                  )}
                </tr>
              </thead>
              <tbody>
                {preview.rows.map((previewRow, idx) => {
                  const rowState = rowStates[idx];
                  if (!rowState) return null;

                  // Apply Review pairings filter — when ON, only render rows
                  // with a transfer detector match (Detector 1 or Detector 2)
                  // OR a manual "Mark as transfer..." selection in the
                  // per-row UI state.
                  const manualMarkDestId =
                    transferUi[previewRow.row_number]?.markTransferDestAccountId ?? null;
                  const occMatch = previewRow.occurrence_match_action ?? "none";
                  const occCandidates = previewRow.occurrence_candidates ?? [];
                  if (
                    reviewPairingsOnly &&
                    previewRow.transfer_match_action === "none" &&
                    occMatch === "none" &&
                    !previewRow.is_duplicate_of_linked_leg &&
                    manualMarkDestId === null
                  ) {
                    return null;
                  }

                  const catOptions = rowState.type === "income" ? incomeCategories : expenseCategories;
                  const isDup = previewRow.is_duplicate;

                  let rowBg = "";
                  if (rowState.skip) rowBg = "opacity-40";
                  else if (isDup) rowBg = "bg-warning-dim";

                  const ui = transferUi[previewRow.row_number] ?? {
                    panelOpen: false,
                    pairAccepted: false,
                    selectedCandidateId: null,
                    dropAccepted: false,
                    markTransferDestAccountId: null,
                  };

                  // Pill rendering driven by detector outputs. Detector 1
                  // (is_duplicate_of_linked_leg) takes precedence over detector 2.
                  let pill: { text: string; classes: string } | null = null;
                  if (previewRow.is_duplicate_of_linked_leg) {
                    pill = {
                      text: "Drop as duplicate",
                      classes: "inline-flex items-center gap-1 rounded bg-danger-dim px-2 py-0.5 text-xs font-medium text-danger hover:bg-danger-dim/80",
                    };
                  } else if (previewRow.transfer_match_action === "pair_with") {
                    pill = {
                      text: "Pair as transfer",
                      classes: "bg-accent/15 text-accent hover:bg-accent/25",
                    };
                  } else if (previewRow.transfer_match_action === "suggest_pair") {
                    const cand = previewRow.transfer_candidates[0];
                    const days = cand ? Math.abs(cand.date_diff_days) : 0;
                    pill = {
                      text: `Possible transfer (±${days} day${days === 1 ? "" : "s"})`,
                      classes: "inline-flex items-center gap-1 rounded bg-warning-dim px-2 py-0.5 text-xs font-medium text-warning hover:bg-warning-dim/80",
                    };
                  } else if (previewRow.transfer_match_action === "choose_candidate") {
                    pill = {
                      text: "Multiple candidates",
                      classes: "inline-flex items-center gap-1 rounded bg-warning-dim px-2 py-0.5 text-xs font-medium text-warning hover:bg-warning-dim/80",
                    };
                  }

                  // Determine table column count for panel-row colspan.
                  // Tracks whether the Transfer column is rendered.
                  const COL_COUNT = hasAnyTransferState ? 7 : 6;

                  return (
                    <Fragment key={previewRow.row_number}>
                      <tr className={`border-b border-border ${rowBg}`}>
                        <td className="px-4 py-2">
                          <input
                            type="checkbox"
                            checked={rowState.skip}
                            onChange={(e) => updateRow(previewRow.row_number, { skip: e.target.checked })}
                            className="rounded border-border"
                          />
                        </td>
                        <td className="px-4 py-2 tabular-nums text-text-secondary">{previewRow.date}</td>
                        <td className="max-w-[300px] truncate px-4 py-2 text-text-primary" title={maskMoneyText(previewRow.description)}>
                          {maskMoneyText(previewRow.description)}
                          {isDup && (
                            <span className="ml-2 text-xs text-warning">duplicate</span>
                          )}
                        </td>
                        <td className="px-4 py-2 tabular-nums font-medium">
                          <span className={previewRow.type === "income" ? "text-success" : "text-danger"}>
                            {previewRow.type === "income" ? "+" : "-"}{money(previewRow.amount)}
                          </span>
                        </td>
                        <td className="px-4 py-2 capitalize text-text-secondary">{previewRow.type}</td>
                        <td className="px-4 py-2">
                          {!rowState.skip && (
                            <div className="flex items-center">
                              <CategorySelect
                                id={`cat-${previewRow.row_number}`}
                                categories={catOptions}
                                value={rowState.category_id ?? ""}
                                onChange={(id) =>
                                  updateRow(previewRow.row_number, {
                                    category_id: id === "" ? null : id,
                                  })
                                }
                                filterType={previewRow.type === "income" ? "income" : "expense"}
                                className={input + " !w-48"}
                                onCategoryCreated={() => {
                                  void mutateCategories();
                                }}
                              />
                              {previewRow.suggestion_source === "org_rule" && (
                                <span
                                  className="ml-2 text-xs text-text-muted"
                                  data-testid="suggestion-badge"
                                >
                                  Auto · org rule
                                </span>
                              )}
                              {previewRow.suggestion_source === "shared_dictionary" && (
                                <span
                                  className="ml-2 text-xs text-text-muted"
                                  data-testid="suggestion-badge"
                                >
                                  Auto · shared
                                </span>
                              )}
                            </div>
                          )}
                        </td>
                        {hasAnyTransferState && (
                          <td className="px-4 py-2">
                            {pill ? (
                              <button
                                type="button"
                                onClick={() =>
                                  updateTransferUi(previewRow.row_number, { panelOpen: !ui.panelOpen })
                                }
                                className={`rounded-full px-2.5 py-1 text-xs font-medium transition-colors ${pill.classes}`}
                                aria-expanded={ui.panelOpen}
                                data-testid={`transfer-pill-${previewRow.row_number}`}
                              >
                                {pill.text}
                              </button>
                            ) : previewRow.transfer_match_action === "none" &&
                              !previewRow.is_duplicate_of_linked_leg ? (
                              ui.markTransferDestAccountId !== null ? (
                                <span
                                  className="inline-flex items-center gap-1 rounded-full bg-accent/15 px-2.5 py-1 text-xs font-medium text-accent"
                                  data-testid={`mark-transfer-pill-${previewRow.row_number}`}
                                >
                                  <span>
                                    Will create transfer{" "}
                                    {previewRow.type === "expense" ? "to" : "from"}{" "}
                                    {accountsById.get(ui.markTransferDestAccountId)?.name ??
                                      "account"}
                                  </span>
                                  <button
                                    type="button"
                                    onClick={() =>
                                      updateTransferUi(previewRow.row_number, {
                                        markTransferDestAccountId: null,
                                      })
                                    }
                                    aria-label="Clear mark as transfer"
                                    className="ml-1 rounded text-accent hover:text-accent-hover"
                                    data-testid={`mark-transfer-clear-${previewRow.row_number}`}
                                  >
                                    x
                                  </button>
                                </span>
                              ) : eligibleForManualMark ? (
                                <button
                                  type="button"
                                  onClick={() => setMarkTransferModalRow(previewRow)}
                                  className="text-xs text-text-muted underline-offset-2 hover:text-accent hover:underline"
                                  data-testid={`mark-transfer-button-${previewRow.row_number}`}
                                >
                                  Mark as transfer...
                                </button>
                              ) : (
                                <span className="text-text-muted">—</span>
                              )
                            ) : (
                              <span className="text-text-muted">—</span>
                            )}
                          </td>
                        )}
                      </tr>

                      {occMatch !== "none" && occCandidates.length > 0 && !rowState.skip && (() => {
                        const pick = bindPick[previewRow.row_number];
                        const radio = (idx: number | null, text: ReactNode) => (
                          <li key={idx ?? "plain"}>
                            <label
                              className={`flex cursor-pointer items-center gap-2 rounded border px-2 py-1.5 ${
                                pick === idx ? "border-accent bg-accent/5" : "border-border"
                              }`}
                            >
                              <input
                                type="radio"
                                name={`occ-${previewRow.row_number}`}
                                checked={pick === idx}
                                onChange={() => pickBind(previewRow.row_number, idx)}
                              />
                              <span className="text-text-secondary">{text}</span>
                            </label>
                          </li>
                        );
                        return (
                          <tr
                            className="border-b border-border bg-surface-raised/50"
                            data-testid={`bind-panel-${previewRow.row_number}`}
                          >
                            <td colSpan={COL_COUNT} className="px-6 py-3">
                              <fieldset className="space-y-2 text-sm">
                                <legend className="font-medium text-text-primary">
                                  {occMatch === "bind"
                                    ? "Settles a recurring payment"
                                    : occMatch === "suggest_bind"
                                    ? "May settle a recurring payment (same amount)"
                                    : "Pick the recurring payment this settles"}
                                  {pick === undefined && (
                                    <span className="ml-2 text-xs text-warning">(required)</span>
                                  )}
                                </legend>
                                <ul className="mt-2 space-y-1">
                                  {occCandidates.map((c, idx) =>
                                    radio(
                                      idx,
                                      <>
                                        {maskMoneyText(c.description)} · due {c.due_date} ·{" "}
                                        <span className="tabular-nums">{money(c.expected_amount)}</span>
                                        {c.occurrence_id === null && (
                                          <span className="ml-2 text-xs text-text-muted">
                                            (not generated yet)
                                          </span>
                                        )}
                                      </>,
                                    ),
                                  )}
                                  {radio(null, "Import as a plain row")}
                                </ul>
                              </fieldset>
                            </td>
                          </tr>
                        );
                      })()}

                      {pill && ui.panelOpen && (
                        <tr
                          className="border-b border-border bg-surface-raised/50"
                          data-testid={`transfer-panel-${previewRow.row_number}`}
                        >
                          <td colSpan={COL_COUNT} className="px-6 py-3">
                            {/* Detector 1: matches an already-linked leg on this account → Drop. */}
                            {previewRow.is_duplicate_of_linked_leg && previewRow.duplicate_candidate && (
                              <div className="space-y-2 text-sm">
                                <div className="font-medium text-text-primary">Matches an existing linked leg</div>
                                <div className="text-text-secondary">
                                  {previewRow.duplicate_candidate.date} · {previewRow.duplicate_candidate.account_name} ·{" "}
                                  <span className="tabular-nums">
                                    {money(previewRow.duplicate_candidate.amount)}
                                  </span>{" "}
                                  · {maskMoneyText(previewRow.duplicate_candidate.description)}
                                </div>
                                {previewRow.duplicate_candidate.existing_leg_is_imported === false && (
                                  <span className={badgeInfo}>
                                    Synthetic leg from convert-to-transfer
                                  </span>
                                )}
                                <label className="flex items-center gap-2">
                                  <input
                                    type="checkbox"
                                    checked={ui.dropAccepted}
                                    onChange={(e) =>
                                      updateTransferUi(previewRow.row_number, { dropAccepted: e.target.checked })
                                    }
                                    className="rounded border-border"
                                  />
                                  <span>{ui.dropAccepted ? "Drop this row" : "Keep both"}</span>
                                </label>
                              </div>
                            )}

                            {/* Detector 2: pair_with / suggest_pair (single candidate). */}
                            {!previewRow.is_duplicate_of_linked_leg &&
                              (previewRow.transfer_match_action === "pair_with" ||
                                previewRow.transfer_match_action === "suggest_pair") &&
                              previewRow.transfer_candidates[0] && (
                                <div className="space-y-2 text-sm">
                                  <div className="font-medium text-text-primary">
                                    {previewRow.transfer_match_action === "pair_with"
                                      ? "Same-day match found"
                                      : "Near-date match found"}
                                  </div>
                                  <div className="text-text-secondary">
                                    {previewRow.transfer_candidates[0].date} ·{" "}
                                    {previewRow.transfer_candidates[0].account_name} ·{" "}
                                    <span className="tabular-nums">
                                      {money(previewRow.transfer_candidates[0].amount)}
                                    </span>{" "}
                                    · {maskMoneyText(previewRow.transfer_candidates[0].description)}
                                  </div>
                                  <label className="flex items-center gap-2">
                                    <input
                                      type="checkbox"
                                      checked={ui.pairAccepted}
                                      onChange={(e) =>
                                        updateTransferUi(previewRow.row_number, {
                                          pairAccepted: e.target.checked,
                                        })
                                      }
                                      className="rounded border-border"
                                    />
                                    <span>
                                      {ui.pairAccepted ? "Pair as transfer" : "Don't pair"}
                                    </span>
                                  </label>
                                </div>
                              )}

                            {/* Detector 2: choose_candidate (multi-candidate radio list). */}
                            {!previewRow.is_duplicate_of_linked_leg &&
                              previewRow.transfer_match_action === "choose_candidate" && (
                                <div className="space-y-2 text-sm">
                                  <div className="font-medium text-text-primary">
                                    Pick a candidate to pair with
                                  </div>
                                  <ul className="space-y-1">
                                    {previewRow.transfer_candidates.map((cand, candIdx) => {
                                      // Closest candidate (smallest |date_diff_days|, first in list)
                                      // is pre-highlighted via a subtle border, but NOT pre-selected.
                                      const isClosest = candIdx === 0;
                                      const isSelected = ui.selectedCandidateId === cand.id;
                                      return (
                                        <li key={cand.id}>
                                          <label
                                            className={`flex cursor-pointer items-center gap-2 rounded border px-2 py-1.5 ${
                                              isSelected
                                                ? "border-accent bg-accent/5"
                                                : isClosest
                                                ? "border-warning/40"
                                                : "border-border"
                                            }`}
                                          >
                                            <input
                                              type="radio"
                                              name={`cand-${previewRow.row_number}`}
                                              checked={isSelected}
                                              onChange={() =>
                                                updateTransferUi(previewRow.row_number, {
                                                  selectedCandidateId: cand.id,
                                                  pairAccepted: true,
                                                })
                                              }
                                            />
                                            <span className="text-text-secondary">
                                              {cand.date} · {cand.account_name} ·{" "}
                                              <span className="tabular-nums">
                                                {money(cand.amount)}
                                              </span>{" "}
                                              · {maskMoneyText(cand.description)}
                                              {isClosest && (
                                                <span className="ml-2 text-xs text-warning">closest</span>
                                              )}
                                            </span>
                                          </label>
                                        </li>
                                      );
                                    })}
                                    <li>
                                      <label className="flex cursor-pointer items-center gap-2 rounded border border-border px-2 py-1.5">
                                        <input
                                          type="radio"
                                          name={`cand-${previewRow.row_number}`}
                                          checked={ui.selectedCandidateId === null && ui.pairAccepted === false}
                                          onChange={() =>
                                            updateTransferUi(previewRow.row_number, {
                                              selectedCandidateId: null,
                                              pairAccepted: false,
                                            })
                                          }
                                        />
                                        <span className="text-text-secondary">Skip, don&apos;t pair</span>
                                      </label>
                                    </li>
                                  </ul>
                                </div>
                              )}
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>

          {/* Actions */}
          <div className="flex flex-col-reverse gap-2 sm:flex-row sm:items-center sm:gap-4">
            {bindPicksNeeded > 0 && (
              <span className="text-sm text-warning sm:order-4" role="status">
                {bindPicksNeeded} row{bindPicksNeeded === 1 ? " needs" : "s need"} a recurring
                payment pick
              </span>
            )}
            {skipCount > 0 && (
              <span className="text-sm text-text-muted sm:order-3">{skipCount} skipped</span>
            )}
            <button
              onClick={() => { setStep("upload"); setPreview(null); setFile(null); }}
              className={btnSecondary + " min-h-[44px] w-full sm:order-2 sm:min-h-0 sm:w-auto"}
            >
              Start Over
            </button>
            <button
              onClick={() => handleConfirm()}
              disabled={
                defaultCategoryId === "" || activeRows.length === 0 || bindPicksNeeded > 0 || loading
              }
              className={btnPrimary + " w-full sm:order-1 sm:min-h-0 sm:w-auto"}
            >
              {loading && !sharing
                ? "Importing..."
                : `Import ${activeRows.length} transaction${activeRows.length === 1 ? "" : "s"}`}
            </button>
          </div>

          {ai?.agent?.entitled && (
            <section aria-label="Share with assistant" className={card + " space-y-3 p-4 text-sm"}>
              <h2 className="font-medium text-text-primary">Review with your assistant</h2>
              <p className="text-text-muted">
                Share a copy of the selected rows for 15 minutes. Your assistant can read dates,
                descriptions and amounts. You still confirm any import in the app.
              </p>
              {sharedId && (
                <div className="space-y-2">
                  <p role="status">Paste this preview ID into chat or your connected assistant.
                    Later edits need a new ID.</p>
                  <div className="flex flex-wrap items-center gap-2">
                    <code className="select-all break-all">{sharedId}</code>
                    <button className={btnSecondary} onClick={async () => {
                      try {
                        await navigator.clipboard.writeText(sharedId);
                        setCopyStatus("Copied");
                      } catch {
                        setCopyStatus("Select the ID above and copy it manually.");
                      }
                    }}>Copy ID</button>
                    <span role="status">{copyStatus}</span>
                  </div>
                </div>
              )}
              <button
                className={btnSecondary}
                disabled={defaultCategoryId === "" || activeRows.length === 0 || bindPicksNeeded > 0 || loading}
                onClick={() => handleConfirm(true)}
              >
                {sharing ? "Sharing..." : sharedId ? "Replace shared preview" : "Share preview"}
              </button>
            </section>
          )}

          {/* Mark-as-transfer modal (manual flag for un-detected rows). */}
          {markTransferModalRow && currentImportAccount && (
            <ImportMarkAsTransferModal
              rowNumber={markTransferModalRow.row_number}
              rowDescription={markTransferModalRow.description}
              rowAmount={markTransferModalRow.amount}
              rowDate={markTransferModalRow.date}
              rowType={markTransferModalRow.type}
              importAccountId={preview.account_id}
              importAccountName={currentImportAccount.name}
              importAccountCurrency={currentImportAccount.currency}
              accounts={accounts ?? []}
              initialDestAccountId={
                transferUi[markTransferModalRow.row_number]?.markTransferDestAccountId ?? null
              }
              onConfirm={(destAccountId) => {
                updateTransferUi(markTransferModalRow.row_number, {
                  markTransferDestAccountId: destAccountId,
                });
                // A manual transfer is not also bound to an occurrence.
                pickBind(markTransferModalRow.row_number, null);
                setMarkTransferModalRow(null);
              }}
              onCancel={() => setMarkTransferModalRow(null)}
            />
          )}
        </div>
        );
      })()}

      {/* ── Step 3: Results ─────────────────────────────────────────────── */}
      {step === "results" && results && (
        <div className={card}>
          <div className={cardHeader}>
            <h2 className={cardTitle}>Import Complete</h2>
          </div>
          <div className="space-y-2 p-6 text-sm">
            <p className="text-success">
              {results.imported_count} transaction{results.imported_count === 1 ? "" : "s"} imported
            </p>
            {results.paired_count > 0 && (
              <p className="text-text-muted">
                {results.paired_count} paired as transfer{results.paired_count === 1 ? "" : "s"}
              </p>
            )}
            {results.dropped_duplicate_count > 0 && (
              <p className="text-text-muted">
                {results.dropped_duplicate_count} dropped as duplicate of existing transfer leg
              </p>
            )}
            {(results.bound_count ?? 0) > 0 && (
              <p className="text-text-muted">
                {results.bound_count} settled a recurring payment
              </p>
            )}
            {results.skipped_count > 0 && (
              <p className="text-text-muted">{results.skipped_count} skipped</p>
            )}
            {results.bind_fallbacks && results.bind_fallbacks.length > 0 && (
              <div data-testid="bind-fallbacks">
                <p className="font-medium text-warning">
                  {results.bind_fallbacks.length} imported as plain row
                  {results.bind_fallbacks.length === 1 ? "" : "s"} because the recurring
                  payment could not be settled:
                </p>
                <ul className="ml-4 mt-1 list-disc text-text-secondary">
                  {results.bind_fallbacks.map((e) => (
                    <li key={e.row_number}>Row {e.row_number}: {e.error}</li>
                  ))}
                </ul>
              </div>
            )}
            {results.error_count > 0 && (
              <div>
                <p className="font-medium text-danger">{results.error_count} errors:</p>
                <ul className="ml-4 mt-1 list-disc text-danger">
                  {results.errors.map((e) => (
                    <li key={e.row_number}>Row {e.row_number}: {e.error}</li>
                  ))}
                </ul>
              </div>
            )}
          </div>
          <div className="flex flex-col-reverse gap-2 border-t border-border px-6 py-4 sm:flex-row sm:gap-4">
            <button
              onClick={() => { setStep("upload"); setPreview(null); setResults(null); setFile(null); }}
              className={btnSecondary + " min-h-[44px] w-full sm:order-3 sm:min-h-0 sm:w-auto"}
            >
              Import Another File
            </button>
            <button
              onClick={() => router.push("/transactions")}
              className={btnSecondary + " min-h-[44px] w-full sm:order-2 sm:min-h-0 sm:w-auto"}
            >
              View Transactions
            </button>
            {/* L3.2 Wave 2B (PR #247 P0): deep-link straight to the
                reconciliation inbox for the batch we just created.
                Shown only when the backend created a batch (i.e. at
                least one row committed), per the contract. */}
            {results.import_id != null && (
              <button
                onClick={() => router.push(`/import/${results.import_id}/reconcile`)}
                className={btnPrimary + " min-h-[44px] w-full sm:order-1 sm:min-h-0 sm:w-auto"}
                data-testid="go-reconcile"
              >
                Reconcile import
              </button>
            )}
          </div>
        </div>
      )}
    </div>
    </AppShell>
  );
}
