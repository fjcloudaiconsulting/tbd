// Shared paginated list envelope. Mirrors the backend Pydantic
// `ListEnvelope` ({items, total, limit, offset}) that every sortable +
// paginated list endpoint returns. Use this anywhere a list endpoint
// drives a `useTableState` + `Pagination` table.
export interface ListEnvelope<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
}

export interface User {
  id: number;
  username: string;
  email: string;
  first_name: string | null;
  last_name: string | null;
  phone: string | null;
  avatar_url: string | null;
  email_verified: boolean;
  // TBD-361. The address the user has CLAIMED but not yet proven, or null.
  // Optional so every existing User fixture keeps compiling: a required
  // field on this shared type breaks CI with no backend gate able to see it.
  pending_email?: string | null;
  role: "owner" | "admin" | "member";
  org_id: number;
  org_name: string;
  billing_cycle_day: number;
  is_superadmin: boolean;
  is_active: boolean;
  mfa_enabled: boolean;
  // BE-03. Whether a code sent to the account email may replace the
  // authenticator at sign-in. Off unless the user turns it on. Optional so
  // existing User fixtures keep compiling.
  mfa_email_fallback?: boolean;
  // False for Google SSO users who have not yet set a real password.
  // The Settings UI flips Change Password into "Set a Password" mode and
  // swaps the email-change re-auth from "current password" to a Google
  // step-up flow when this is false.
  password_set: boolean;
  // L3.3 first-run wizard: ISO-8601 timestamp once the user finishes
  // (or skips) onboarding, null otherwise. AppShell uses this to bounce
  // freshly authenticated users to /onboarding. Server-side so the flag
  // survives device changes.
  onboarded_at?: string | null;
  // Track E: org-level toggle controlling whether org admins can call
  // POST /api/v1/accounts/{id}/adjust-balance. Off by default. The
  // accounts page uses this (combined with isAdmin()) to gate the
  // "Adjust balance" button.
  allow_manual_balance_adjustment: boolean;
  subscription_status: SubscriptionStatus | null;
  subscription_plan: string | null;
  trial_end: string | null;
  // Optional platform permissions array. Forward-compat: when /me starts
  // returning effective permissions for non-superadmin platform admins,
  // hasPlatformPermission(user, key) will pick them up without further FE
  // changes. Today the field is undefined, so every gate degrades to the
  // is_superadmin short-circuit (current behavior).
  permissions?: string[];
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
}

export interface MfaChallengeResponse {
  mfa_required: boolean;
  mfa_token: string;
}

export interface MfaSetupResponse {
  qr_code: string;
  secret: string;
  uri: string;
}

export interface MfaEnableResponse {
  recovery_codes: string[];
}

export interface ApiError {
  detail: string;
}

export interface AccountType {
  id: number;
  name: string;
  slug: string | null;
  is_system: boolean;
  account_count: number;
}

export interface Account {
  id: number;
  name: string;
  account_type_id: number;
  account_type_name: string;
  account_type_slug: string | null;
  balance: number;
  currency: string;
  is_active: boolean;
  close_day: number | null;
  // CC billing cycle (spec 2026-05-28, Slice 2). Configurable payment day
  // for the resolver. Both null on non-CC accounts and null-by-default on
  // CC accounts (null => resolver default = day 1, month after close).
  // payment_day_relative_month: 0 = same calendar month as close, 1 = the
  // following month (the default), etc.
  payment_day?: number | null;
  payment_day_relative_month?: number | null;
  is_default: boolean;
  // L3.2 Wave 2A — user-stated starting amount. 0 for accounts that
  // pre-date migration 041; new accounts may set a non-zero value at
  // create time and edit it later. Marked optional on the TS type so
  // existing test fixtures and legacy-shape payloads keep compiling;
  // the runtime API always serializes both fields on AccountResponse.
  opening_balance?: number | string;
  // ISO-8601 yyyy-mm-dd. Set to today on existing rows by the
  // migration; user-editable in the account-edit form.
  opening_balance_date?: string | null;
  // Payment Source Foundation — the account this liability's bill is paid
  // FROM. Null for asset accounts and any liability with no source set.
  // The "Paid from" picker surfaces it on credit_card accounts (and loan
  // once that type lands); the source must be a checking/savings/cash
  // account in the same org.
  payment_source_account_id?: number | null;
  // Credit Card Model V1 (Slice 1). CC-only; null on asset accounts. The
  // API serializes Decimals as strings. payment_strategy is a closed enum;
  // null means "resolver default (full_balance)". Follow-ups Task 1
  // collapsed the enum to these two members (minimum_only /
  // custom_per_period dropped; the per-cycle override now applies to any
  // credit_card regardless of strategy).
  credit_limit?: number | string | null;
  apr?: number | string | null;
  payment_strategy?: "full_balance" | "fixed_amount" | null;
  fixed_payment_amount?: number | string | null;
  // Loan Account Type V1 (Slice 1). Loan-only; null on non-loan accounts.
  // The API serializes Decimals as strings. term_months is an integer
  // month count; origination_date / first_payment_date are ISO YYYY-MM-DD.
  principal_amount?: number | string | null;
  interest_rate_apr?: number | string | null;
  term_months?: number | null;
  origination_date?: string | null;
  first_payment_date?: string | null;
  // Computed loan metrics (pure math, no storage). Non-null only for a
  // fully-specified loan (slug == "loan" with all five fields set); see
  // backend loan_service. Read-only on responses; never sent on writes.
  loan?: LoanMetrics | null;
}

// Loan Account Type V1 (Slice 1) — computed metrics nested on
// AccountResponse. Null unless the account is a fully-specified loan. Money
// fields serialize as strings; dates are ISO YYYY-MM-DD. `status` drives the
// quiet payoff subline: `on_track` carries a live-solved projected payoff
// date, `paid_off` means the balance is already clear, and `interest_only`
// means the current payment never amortizes (projected_payoff_* are null).
export interface LoanMetrics {
  expected_monthly_payment: string;
  maturation_date: string;
  total_interest: string;
  projected_payoff_date: string | null;
  projected_payoff_months: number | null;
  status: "on_track" | "paid_off" | "interest_only";
}

// Credit Card Model V1 (Slice 2). One upcoming CC billing cycle with the
// planned per-cycle payment amount (null when unset). Dates come from the
// backend resolver so the FE never re-derives cycle math. Decimals serialize
// as strings.
export interface UpcomingCyclePayment {
  year: number;
  month: number;
  close_date: string; // ISO date (YYYY-MM-DD)
  due_date: string; // ISO date (YYYY-MM-DD)
  amount: string | null;
}

export interface Category {
  id: number;
  name: string;
  type: "income" | "expense" | "both";
  parent_id: number | null;
  parent_name: string | null;
  description: string | null;
  slug: string | null;
  is_system: boolean;
  transaction_count: number;
}

export interface Transaction {
  id: number;
  account_id: number;
  account_name: string;
  category_id: number;
  category_name: string;
  description: string;
  amount: number;
  type: "income" | "expense";
  status: "settled" | "pending";
  linked_transaction_id: number | null;
  // TBD-268: the partner leg's account name. Present only when the request
  // passed `collapse_transfers=true`, and only for a MUTUALLY-linked pair --
  // a one-way reconciliation match leaves it null. This is therefore the
  // mutuality-verified "is a real transfer" signal on the client; do NOT use
  // `linked_transaction_id !== null` for that, it also matches reconcile
  // matches. Once the server collapses a pair the partner row is never in the
  // page, so this is the only way to render "source -> destination".
  linked_account_name: string | null;
  recurring_id: number | null;
  date: string;
  settled_date: string | null;
  is_imported: boolean;
  // Track E: True for rows generated by the manual balance adjustment
  // endpoint. Standard CRUD (edit/delete/promote-to-recurring) refuses
  // to mutate them; bulk delete skips them silently.
  is_manual_adjustment: boolean;
  // TBD-309: True iff this row's amount was REVERTED out of the account
  // balance at a reconciliation transition, so it counts toward nothing: it is
  // outside every balance and every report while still sitting in the ledger.
  //
  // This is a DERIVED flag, not the raw reconciliation state, and that is
  // deliberate. Which states count as reverted is a roster that lives in ONE
  // language (the backend's REVERTED_RECONCILIATION_STATES). Mirroring it here
  // would create a second copy nothing can diff across the language boundary,
  // and the day it grows a member this client would keep rendering such rows
  // as ordinary with both suites green. Never reconstruct this from a state
  // string; ask the server.
  //
  // ⚠ NOT "excluded from totals". A manual balance adjustment is out of the
  // reportable aggregates but its amount IS inside the account balance, so it
  // is `is_reverted: false`. The two are separate booleans on purpose; compose
  // them, do not merge them.
  is_reverted: boolean;
  // TBD-273: this occurrence's amount differs from its recurring series.
  differs_from_series: boolean;
  // PR-Tags-A: tags attached to this transaction. Always present on
  // list/detail responses, empty array when none. The backend
  // populates this via a selectinload in the transactions service
  // so there is no N+1.
  tags: TagSummary[];
}

/** Per-transaction tag embed on list/detail responses (PR-Tags-A). */
export interface TagSummary {
  id: number;
  name: string;
}

export interface RecurringTransaction {
  id: number;
  account_id: number;
  account_name: string;
  category_id: number;
  category_name: string;
  description: string;
  amount: string;
  // TBD-600: a transfer moves money from `account_id` to `to_account_id`
  // (null otherwise); each occurrence is a linked transfer pair.
  type: "income" | "expense" | "transfer";
  to_account_id?: number | null;
  to_account_name?: string;
  frequency: "weekly" | "biweekly" | "monthly" | "quarterly" | "yearly";
  next_due_date: string;
  auto_settle: boolean;
  is_active: boolean;
  // Instalment series (TBD-275). `occurrence_count` null = open-ended, which
  // is what every template created before this feature is.
  //
  // There is deliberately NO `remaining` field on the wire: the server would
  // then carry a third representation of one fact, free to drift from the
  // pair beneath it. Subtract on the client, and note the difference can be
  // NEGATIVE when a user shortens a plan below what it has already delivered.
  occurrence_count: number | null;
  occurrences_elapsed: number;
}

export interface Budget {
  id: number;
  category_id: number;
  category_name: string;
  amount: number;
  spent: number;
  remaining: number;
  percent_used: number;
  // TBD-556: explicit, since percent_used is 0 for a 0-amount budget.
  over_budget: boolean;
  period_start: string;
  period_end: string;
}

export interface BillingPeriod {
  id: number;
  start_date: string;
  end_date: string | null;
}

export interface OrgSetting {
  key: string;
  value: string;
}

// Per-org scheduler automation toggles (GET/PUT /api/v1/scheduler/settings).
// automate_billing_close gates BOTH the pre-close reminder and the close
// job itself (see backend AUTOMATE_BILLING_KEY) — turning it off silences
// both.
export interface SchedulerSettings {
  automate_recurring_generation: boolean;
  automate_billing_close: boolean;
  billing_close_reminder_lead_days: number;
  // CC Statement Alerts V1 (Task 4). Mirrors automate_billing_close's
  // coupling pattern: automate_cc_statement_alerts gates the per-card
  // pre-close reminder notification. cc_statement_reminder_lead_days is
  // independent of billing_close_reminder_lead_days — separate draft
  // state, separate PUT patch.
  automate_cc_statement_alerts: boolean;
  cc_statement_reminder_lead_days: number;
}

export interface ForecastPlanItem {
  id: number;
  plan_id: number;
  category_id: number;
  category_name: string;
  parent_id: number | null;
  type: "income" | "expense";
  planned_amount: number;
  source: "manual" | "recurring" | "history";
  actual_amount: number;
  variance: number;
}

export interface ForecastPlan {
  id: number;
  billing_period_id: number;
  period_start: string;
  period_end: string | null;
  status: "draft" | "active";
  total_planned_income: number;
  total_planned_expense: number;
  total_actual_income: number;
  total_actual_expense: number;
  // Per-org build granularity (master | subcategory). Drives the add-item
  // picker mode and the master/subcategory disable predicate.
  forecast_input_granularity: "master" | "subcategory";
  items: ForecastPlanItem[];
}

// ── Import ──────────────────────────────────────────────────────────────────

export type SuggestionSource = "org_rule" | "shared_dictionary" | "default";

interface OfxRowFields {
  fitid?: string | null;
  bank_id?: string | null;
  account_type_ofx?: "CHECKING" | "SAVINGS" | "CREDITLINE" | "MONEYMRKT" | null;
}

export interface ImportPreviewRow extends OfxRowFields {
  row_number: number;
  date: string;
  description: string;
  amount: number;
  type: "income" | "expense";
  counterparty: string | null;
  transaction_type: string | null;

  // Existing duplicate-detection (different from transfer-leg duplicate)
  is_duplicate: boolean;
  duplicate_transaction_id: number | null;

  // Smart-rules suggestion
  suggested_category_id?: number | null;
  suggestion_source?: SuggestionSource | null;

  // Detector 1: matches an already-linked leg on the same account → drop default
  is_duplicate_of_linked_leg: boolean;
  duplicate_candidate?: DuplicateCandidate | null;
  default_action_drop: boolean;

  // Detector 2: cross-account un-linked match (transfer-pair candidate)
  transfer_match_action: "none" | "pair_with" | "suggest_pair" | "choose_candidate";
  transfer_match_confidence?: "same_day" | "near_date" | "multi_candidate" | null;
  pair_with_transaction_id?: number | null;
  transfer_candidates: TransferCandidate[];

  // Detector 3 (TBD-755): the recurring occurrence this bank row settles.
  // ``bind`` is preselected, ``suggest_bind`` offered, ``choose_occurrence``
  // needs a pick. Absent on previews from before the backend shipped it.
  occurrence_match_action?: "none" | "bind" | "suggest_bind" | "choose_occurrence";
  occurrence_candidates?: OccurrenceCandidate[];
}

export interface OccurrenceCandidate {
  recurring_id: number;
  occurrence_id: number | null; // null: not generated yet; the bind creates it
  due_date: string;
  expected_amount: string;
  description: string;
  date_diff_days: number;
  signal: "merchant" | "category" | "amount";
}

export interface ImportPreviewResponse {
  rows: ImportPreviewRow[];
  account_id: number;
  file_name: string;
  total_rows: number;
  duplicate_count: number;

  // New per-spec §3.2 summary counters (replace transfer_candidate_count)
  auto_paired_count: number;
  suggested_pair_count: number;
  multi_candidate_count: number;
  duplicate_of_linked_count: number;
  bind_count?: number; // rows whose occurrence_match_action is "bind" (TBD-755)

  // L3.2 Wave 2B: ``'csv'``, ``'ofx'`` or ``'tab'`` (ABN AMRO). The
  // frontend echoes this in the confirm payload so the backend can stamp
  // the new ``import_batches`` row with the correct origin.
  source_format?: "csv" | "ofx" | "tab";
}

export interface ImportConfirmRow extends OfxRowFields {
  row_number: number;
  date: string;
  description: string;
  amount: number;
  type: "income" | "expense";
  category_id: number | null;
  skip: boolean;
  // Spec §3.2 confirm-row action mapping
  action?:
    | "create"
    | "pair_with_existing"
    | "drop_as_duplicate"
    | "create_transfer_pair"
    | "bind_occurrence";
  pair_with_transaction_id?: number | null;
  duplicate_of_transaction_id?: number | null;
  partner_account_id?: number | null;
  transfer_category_id?: number | null;
  recategorize?: boolean;
  // Required iff action === "bind_occurrence" (TBD-755); bind_occurrence_id is
  // null for an occurrence not generated yet.
  bind_recurring_id?: number | null;
  bind_due_date?: string | null;
  bind_occurrence_id?: number | null;
  // Echoed from preview for accept-vs-override smart-rules detection
  suggested_category_id?: number | null;
  suggestion_source?: SuggestionSource | null;
}

export interface ImportConfirmRequest {
  account_id: number;
  default_category_id: number;
  rows: ImportConfirmRow[];
  // L3.2 Wave 2B (PR #247 P0 fix): both REQUIRED on every confirm so
  // the backend always opens an ``import_batches`` header row for the
  // imported transactions.
  file_name: string;
  source_format: "csv" | "ofx" | "tab";
  // TBD-737: one key per preview; a repeated confirm with it resumes or
  // replays instead of importing twice.
  idempotency_key: string;
}

export interface ImportRowError {
  row_number: number;
  error: string;
}

export interface ImportConfirmResponse {
  imported_count: number;
  paired_count: number;
  dropped_duplicate_count: number;
  // TBD-755: rows that settled a recurring occurrence, and rows whose bind was
  // refused and were imported plain instead (counted in imported_count).
  bound_count?: number;
  bind_fallbacks?: ImportRowError[];
  skipped_count: number;
  error_count: number;
  errors: ImportRowError[];
  // L3.2 Wave 2B: ID of the newly created ``import_batches`` row, or
  // ``null`` when no transactions were committed.
  import_id: number | null;
  // TBD-737: true when this answers a repeat of an earlier confirm with the
  // same idempotency key; the counters are those of the whole import.
  replayed?: boolean;
}

// L3.2 Wave 2A manual batch transaction entry. Wraps a TransactionCreate
// payload with a stable row_number for per-row outcome mapping.
export interface BatchTransactionRowInput {
  row_number: number;
  transaction: {
    account_id: number;
    category_id: number;
    description: string;
    amount: string;
    type: "income" | "expense";
    date: string;
    status?: "settled" | "pending";
    settled_date?: string | null;
  };
}

export interface BatchTransactionsRequestBody {
  rows: BatchTransactionRowInput[];
}

export interface BatchRowResult {
  row_number: number;
  transaction_id: number;
}

export interface BatchRowError {
  row_number: number;
  error: string;
}

export interface BatchTransactionsResponse {
  imported_count: number;
  error_count: number;
  results: BatchRowResult[];
  errors: BatchRowError[];
  // TBD-784: true when the server answered a repeat of the same
  // Idempotency-Key with the first result; nothing was written again.
  replayed?: boolean;
}

export interface Plan {
  id: number;
  name: string;
  slug: string;
  description: string;
  is_custom: boolean;
  is_active: boolean;
  sort_order: number;
  price_monthly: number;
  price_yearly: number;
  max_users: number | null;
  retention_days: number | null;
  features: PlanFeatures;
  usage_limits: PlanUsageLimits;
}

export type SubscriptionStatus = "trialing" | "active" | "past_due" | "canceled";

export interface SubscriptionDetail {
  id: number;
  org_id: number;
  plan: Plan;
  status: SubscriptionStatus;
  billing_interval: "monthly" | "yearly";
  trial_start: string | null;
  trial_end: string | null;
  current_period_start: string | null;
  current_period_end: string | null;
}

// L4.11 feature entitlements -------------------------------------------------

export type FeatureKey =
  | "ai.budget"
  | "ai.forecast"
  | "ai.smart_plan"
  | "ai.autocategorize"
  | "ai.agent"
  | "plans";

export interface PlanFeatures {
  "ai.budget": boolean;
  "ai.forecast": boolean;
  "ai.smart_plan": boolean;
  "ai.autocategorize": boolean;
  "ai.agent": boolean;
  plans: boolean;
}

// TBD-585 usage meters. Mirrors MeterKey / PlanUsageLimits in
// backend/app/auth/feature_catalog.py. `limit` null is unlimited, 0 is none.
export type MeterKey =
  | "assistant.turns"
  | "mcp.calls"
  | "platform_ai.tokens"
  | "platform_ai.micros";

export type UsagePeriod = "day" | "month";

export interface UsageLimitValue {
  period: UsagePeriod;
  limit: number | null;
}

export type PlanUsageLimits = Record<MeterKey, UsageLimitValue>;

// Notification preferences — mirrors the backend
// `NotificationPreferencesResponse` / `NotificationPreferencesUpdate`
// schemas (GET/PUT /api/v1/notifications/preferences). Two channels
// (email + in-app) across the five categories. The PUT replaces every
// toggle at once, so the settings page round-trips the full shape and
// only mutates the email side. `email_security` cannot be turned off
// (the API rejects it with code=security_emails_required).
export interface NotificationPreferences {
  email_security: boolean;
  email_account: boolean;
  email_org_admin: boolean;
  email_org_activity: boolean;
  email_cc_statement: boolean;
  in_app_security: boolean;
  in_app_account: boolean;
  in_app_org_admin: boolean;
  in_app_org_activity: boolean;
  in_app_cc_statement: boolean;
}

export interface OrgFeatureOverride {
  feature_key: FeatureKey;
  value: boolean;
  set_by: number | null;
  set_by_email: string | null;
  set_at: string;          // ISO 8601 UTC
  expires_at: string | null;  // ISO 8601 UTC
  note: string | null;
  is_expired: boolean;
}

export interface FeatureStateRow {
  key: FeatureKey;
  plan_default: boolean;
  effective: boolean;
  override: OrgFeatureOverride | null;
}

export interface OrgLimitOverride {
  meter: MeterKey;
  period: UsagePeriod;
  limit_value: number | null;
  set_by: number | null;
  set_by_email: string | null;
  set_at: string;          // ISO 8601 UTC
  expires_at: string | null;  // ISO 8601 UTC
  note: string | null;
  is_expired: boolean;
}

export interface LimitStateRow {
  meter: MeterKey;
  module: string;
  plan: UsageLimitValue;
  effective: UsageLimitValue;
  source: "override" | "plan" | "default";
  override: OrgLimitOverride | null;
}

export interface FeatureStateResponse {
  plan: { id: number; name: string; slug: string } | null;
  features: FeatureStateRow[];
  limits: LimitStateRow[];
}

// ── Transfer-pair shapes ─────────────────────────────────────────────────────

export interface TransferCandidate {
  id: number;
  date: string;
  settled_date: string | null;
  description: string;
  amount: number;
  account_id: number;
  account_name: string;
  date_diff_days: number;
  confidence: "same_day" | "near_date";
}

export interface TransferCandidatesResponse {
  candidates: TransferCandidate[];
}

export interface DuplicateCandidate {
  id: number;
  date: string;
  description: string;
  amount: number;
  account_id: number;
  account_name: string;
  existing_leg_is_imported: boolean;
}

export interface TransactionPairRequest {
  expense_id: number;
  income_id: number;
  transfer_category_id?: number | null;
  recategorize?: boolean;
}

export interface ConvertToTransferRequest {
  destination_account_id: number;
  pair_with_transaction_id?: number | null;
  transfer_category_id?: number | null;
  recategorize?: boolean;
}

export interface UnpairTransactionRequest {
  expense_fallback_category_id: number;
  income_fallback_category_id: number;
}

export interface AuditEvent {
  id: number;
  event_type: string;
  actor_user_id: number | null;
  actor_email: string;
  target_org_id: number | null;
  target_org_name: string | null;
  request_id: string | null;
  ip_address: string | null;
  outcome: "success" | "failure";
  detail: Record<string, unknown> | null;
  created_at: string;
}

export interface AuditEventListResponse {
  items: AuditEvent[];
  total: number;
}

// L4.8 — Role administration UI.

export interface RoleListItem {
  id: number;
  slug: string;
  name: string;
  description: string | null;
  is_system_frozen: boolean;
  permission_count: number;
  created_at: string;
  updated_at: string;
}

export interface RoleListResponse {
  items: RoleListItem[];
  total: number;
}

// Backend-whitelisted sort keys for the admin roles table. Unknown keys
// 400, so the page clamps a seeded URL value back to the default.
export type RoleSortField =
  | "name"
  | "slug"
  | "permission_count"
  | "is_system_frozen";

export interface RoleDetail {
  id: number;
  slug: string;
  name: string;
  description: string | null;
  is_system_frozen: boolean;
  permissions: string[];
  created_at: string;
  updated_at: string;
}

export interface RoleCreatePayload {
  slug: string;
  name: string;
  description?: string | null;
  permissions: string[];
}

export interface RoleUpdatePayload {
  name?: string;
  description?: string | null;
  permissions?: string[];
}

export interface PermissionCatalogResponse {
  namespaces: Record<string, string[]>;
  keys: string[];
}

// L4.6 — System usage analytics (counts-only first slice).

export interface DailyCount {
  date: string; // ISO date (YYYY-MM-DD).
  count: number;
}

export interface OrgTxVolume {
  rank: number;
  org_id: number;
  org_name: string;
  tx_count: number;
}

export interface DormantOrg {
  org_id: number;
  org_name: string;
  last_tx_at: string | null;
  days_since_last_activity: number | null;
}

export interface AnalyticsResponse {
  window_days: number;
  generated_at: string;
  logins_by_day: DailyCount[];
  tx_writes_by_day: DailyCount[];
  imports_by_day: DailyCount[];
  top_orgs_by_tx_volume: OrgTxVolume[];
  dormant_orgs: DormantOrg[];
}

// L3.2 Wave 2B: post-import reconciliation inbox types.
//
// Mirrors the Pydantic shapes in
// ``backend/app/schemas/import_reconciliation.py``. Keep field names
// in lock-step with the backend; the recon UI is the only consumer.

export type ReconciliationState =
  | "pending_review"
  | "matched"
  | "unmatched"
  | "skipped"
  | "edited"
  | "accepted"
  | "rejected";

export type ImportSourceFormat = "csv" | "ofx" | "tab";

export interface ImportBatchHeader {
  id: number;
  account_id: number;
  source_format: ImportSourceFormat;
  file_name: string;
  created_at: string;
  created_by_user_id: number;
  status: "open" | "closed";
  total_rows: number;
  pending_count: number;
}

export interface ReconciliationRow {
  transaction_id: number;
  date: string;
  description: string;
  amount: string;
  type: "income" | "expense";
  reconciliation_state: ReconciliationState;
  fitid: string | null;
  linked_transaction_id: number | null;
  duplicate_warning: boolean;
  duplicate_warning_target: number | null;
  /**
   * True iff this row is one leg of a REAL transfer -- the partner links back.
   * The inbox refuses every money-moving transition on such a row (TBD-385).
   *
   * ⚠ Do NOT substitute `linked_transaction_id !== null`. That column has three
   * writers and only one of them makes a transfer, so non-nullness ALSO catches
   * a stale one-way link left by a reopened reconcile match -- a row the server
   * legitimately still skips. Same rule as `linked_account_name` above.
   *
   * ⚠ The client cannot compute this. The partner is usually outside the batch
   * and therefore absent from the payload -- and even when it is not, mutuality
   * is a server fact, not something to re-derive here.
   */
  is_reciprocal_transfer_leg: boolean;
  /** Set iff this bank row settles a recurring occurrence (TBD-755). */
  bound_occurrence?: BoundOccurrence | null;
}

export interface BoundOccurrence {
  occurrence_id: number;
  description: string;
  date: string;
  amount: string;
  can_unbind: boolean; // false once the series is stopped or deleted
}

export interface ImportBatchDetail {
  batch: ImportBatchHeader;
  rows: ReconciliationRow[];
}

export interface ReconciliationEdits {
  description?: string;
  amount?: string;
  date?: string;
  category_id?: number;
}

export interface ReconciliationTransition {
  transaction_id: number;
  to_state: ReconciliationState;
  edits?: ReconciliationEdits;
  match_with_transaction_id?: number;
}

export interface ReconcileBatchRequest {
  transitions: ReconciliationTransition[];
}

export interface ReconcileBatchResponse {
  import_id: number;
  transitioned: number[];
  errors: { transaction_id: number; error: string }[];
  remaining_pending: number;
  batch_status: "open" | "closed";
}

// L4.5 — admin subscription & revenue view -----------------------------------
//
// These types mirror the schemas in
// `backend/app/schemas/admin_subscriptions.py`. Names are prefixed
// `AdminSubscription*` so they never collide with the existing
// `SubscriptionDetail` (which represents the current user's
// subscription, not a platform-admin drill-down).

export interface AdminSubscriptionListItem {
  subscription_id: number;
  org_id: number;
  org_name: string;
  plan_id: number | null;
  plan_slug: string | null;
  plan_name: string | null;
  status: SubscriptionStatus;
  billing_interval: "monthly" | "yearly";
  trial_start: string | null;
  trial_end: string | null;
  current_period_start: string | null;
  current_period_end: string | null;
  created_at: string;
  updated_at: string;
}

export interface AdminSubscriptionListResponse {
  items: AdminSubscriptionListItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface AdminSubscriptionPlanInfo {
  id: number;
  slug: string;
  name: string;
  description: string;
  // Money fields are returned as strings to preserve precision
  // (see project_decimal_typing_debt.md). The FE formats with
  // `Intl.NumberFormat` after parsing — never mutates the raw value.
  price_monthly: string;
  price_yearly: string;
  max_users: number | null;
  retention_days: number | null;
  features: Record<string, unknown>;
  is_custom: boolean;
  is_active: boolean;
}

export interface AdminSubscriptionOrgInfo {
  id: number;
  name: string;
  billing_cycle_day: number;
  created_at: string | null;
  member_count: number;
}

export interface AdminFeatureOverrideSnapshot {
  feature_key: string;
  value: boolean;
  set_at: string | null;
  expires_at: string | null;
  is_expired: boolean;
  note: string | null;
}

export interface AdminSubscriptionDetail {
  subscription_id: number;
  org: AdminSubscriptionOrgInfo;
  plan: AdminSubscriptionPlanInfo | null;
  status: SubscriptionStatus;
  billing_interval: "monthly" | "yearly";
  trial_start: string | null;
  trial_end: string | null;
  current_period_start: string | null;
  current_period_end: string | null;
  created_at: string;
  updated_at: string;
  feature_overrides: AdminFeatureOverrideSnapshot[];
  mock_revenue_amount: string;
  mock_revenue: boolean;
}

export interface AdminPlanDistributionItem {
  plan_id: number | null;
  plan_slug: string | null;
  plan_name: string | null;
  subscription_count: number;
}

export interface AdminSubscriptionKPIs {
  total_subscriptions: number;
  active: number;
  trial: number;
  past_due: number;
  cancelled: number;
  signups_last_7d: number;
  trial_expiring_next_7d: number;
  plan_distribution: AdminPlanDistributionItem[];
  mock_mrr: string;
  mock_arr: string;
  mock_revenue: boolean;
  generated_at: string;
}

// ── Notifications ──────────────────────
//
// Mirrors backend/app/schemas/notification.py. Five categories map to
// preference toggles; ``security`` is force-on per architect lock.
// ``cc_statement`` is the credit-card statement close / due-amount
// reminder (in-app only for now — the reminder job does not dispatch
// email). ``link_url`` is a relative app path, ``audit_event_id`` is
// the forensic correlation back to the audit row that triggered the
// notification (nullable — not every dispatch has an audit row).

export type NotificationCategory =
  | "security"
  | "account"
  | "org_admin"
  | "org_activity"
  | "cc_statement";

export interface Notification {
  id: number;
  category: NotificationCategory;
  event_type: string;
  title: string;
  body: string;
  link_url: string | null;
  seen_at: string | null;
  read_at: string | null;
  audit_event_id: number | null;
  created_at: string;
}

export interface NotificationListResponse {
  items: Notification[];
  next_cursor: string | null;
}

export interface NotificationUnseenCountResponse {
  count: number;
}

// L4.10 — rate-limit overrides admin shape.
// AI Forecast Refine — cost-confirmed estimate preflight (Task 8).
// Mirrors backend/app/schemas/ai_forecast.ForecastRefineEstimate.
export interface ForecastRefineEstimate {
  est_prompt_tokens: number;
  est_output_tokens: number;
  est_cost_cents: number;
  duration_band: string;
  can_proceed: boolean;
  reason: string | null;
}

export interface RateLimitOverride {
  id: number;
  org_id: number | null;
  user_id: number | null;
  endpoint_pattern: string;
  max_requests: number;
  period_seconds: number;
  expires_at: string | null;
  created_by_user_id: number | null;
  note: string | null;
  created_at: string;
  updated_at: string;
}

export interface RateLimitOverrideListResponse {
  items: RateLimitOverride[];
  total: number;
}

// AI readiness gating — PR1
export interface AIFeatureState { entitled: boolean; configured: boolean }
export interface MeterUsage {
  used: number;
  limit: number | null; // null = unlimited, 0 = closed
  period: "day" | "month";
  resets_at: string | null;
}
export interface AIStatus {
  categorize: AIFeatureState;
  forecast: AIFeatureState;
  budget: AIFeatureState;
  agent?: AIFeatureState;
  // This period's use per meter (TBD-581); platform meters for org admins only.
  usage?: Record<string, MeterUsage>;
}

// ── Email broadcasts (superadmin admin UI) ──────────────────────────────────
//
// Mirrors backend/app/schemas/email_broadcast.py. `Broadcast` mirrors
// `BroadcastResponse`, `BroadcastRecipient` mirrors `RecipientResponse`,
// `BroadcastPreview` mirrors `PreviewResponse`.

export type BroadcastStatus = "draft" | "sending" | "completed" | "failed";

export interface Broadcast {
  id: number;
  subject: string;
  body_template: string;
  segment: string;
  status: BroadcastStatus;
  created_by_user_id: number | null;
  total_recipients: number | null;
  // Recipients accepted by the mail provider for delivery (NOT confirmed
  // delivered). Label as "Queued" / "Accepted", never "Delivered" (Ruling R1
  // / R3 — batch-sending model, true delivery status needs the webhook).
  sent_count: number;
  failed_count: number;
  skipped_count: number;
  dry_run_sent_at: string | null;
  confirmed_at: string | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  // Live segment count while draft, else the materialized total_recipients.
  recipient_count: number | null;
  // Derived, compute-on-read Mailgun delivery counts (Ruling W9) — only
  // populate once the delivery webhook is configured.
  delivered_count: number;
  bounced_count: number;
  soft_bounced_count: number;
  complained_count: number;
}

export interface BroadcastRecipient {
  id: number;
  email: string;
  first_name: string | null;
  status: string;
  // Why the drain last touched this row (TBD-330). Deliberately NOT
  // rendered as a table column: an unanswered send now leaves its rows
  // `sent` with the reason here, and surfacing that is a design change
  // needing visual sign-off. The mirror is kept in sync so the next reader
  // does not have to rediscover the field.
  error: string | null;
  delivery_status: string | null;
  delivery_updated_at: string | null;
  sent_at: string | null;
}

export interface BroadcastPreview {
  subject: string;
  html: string;
  text: string;
}


// ---------------------------------------------------------------------------
// Superadmin Personal Access Tokens (PATs) — spec
// `specs/2026-07-21-superadmin-api-tokens-design.md`. Mirrors the backend
// schemas in `backend/app/schemas/api_token.py`. The plaintext token appears
// in exactly ONE place across the whole system: `MintTokenResponse.token`,
// returned once by `POST /api/v1/system/api-tokens`. Every other shape here is
// metadata-only.
// ---------------------------------------------------------------------------

export type ApiTokenScope = "read" | "write";

export type ApiTokenStatus = "active" | "expired" | "revoked";

// Metadata-only list/detail row (`ApiTokenOut`). NEVER carries the secret.
export interface ApiToken {
  id: number;
  name: string;
  // `pat_` + first 6-8 chars of the secret — a display hint, not the secret.
  prefix: string;
  scope: string;
  created_at: string;
  expires_at: string;
  last_used_at: string | null;
  status: ApiTokenStatus;
}

// Body for `POST /api/v1/system/api-tokens` — mint. The step-up proofs are all
// optional at the type layer; which one the backend requires depends on the
// operator's auth shape (password-set vs SSO, MFA-enabled or not).
export interface MintTokenRequest {
  name: string;
  scope: ApiTokenScope;
  expires_in_days: number;
  current_password?: string;
  stepup_token?: string;
  mfa_code?: string;
}

// Reveal-once mint response. `token` is the ONLY place the plaintext ever
// appears; the response also carries `Cache-Control: no-store`.
export interface MintTokenResponse {
  token: string;
  id: number;
  name: string;
  prefix: string;
  scope: string;
  created_at: string;
  expires_at: string;
}

// TBD-191 — admin-triggered password reset ------------------------------------
//
// Mirrors `backend/app/schemas/admin_users.py`'s AdminPasswordReset* pair.
// The response carries only the destination address: the reset link is a
// credential and reaches only the mailbox, never the operator's screen.

export interface AdminPasswordResetRequest {
  reason: string;
}

export interface AdminPasswordResetResponse {
  user_id: number;
  email: string;
}
