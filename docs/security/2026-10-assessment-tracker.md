# Security assessment tracker: October 2026

This is the shared record of the static security assessment of 2026-10-23. It
lists every finding, the pull request that addresses it and what is left to do.
Agents with Jira access use it to create, update and close the Jira issues.
Every agent working on this effort keeps it current, so the next one starts from
the real state and nobody needs a live conversation to catch up.

Last updated: 2026-12-08 by the TBD Triager coordination session.

## Disclosure note

This repository is public, and [SECURITY.md](../../SECURITY.md) asks that
security problems are not discussed in public. So this file lists every finding
by ID with a neutral title, its severity, status and fix, and **no exploit
detail**. Fixed findings are described in their PRs. The full assessment report
(`SECURITY_ASSESSMENT.md`, with affected code, impact and suggested fixes for
every finding) is held privately by the owner and is not committed. Do not paste
exploit detail into public issues, PRs or commit messages.

## Current state

- **2026-12-08 (latest):**
  - **Merged** the stored scheduler failure message cleanup
    ([#1169](https://github.com/fjcloudaiconsulting/tbd/pull/1169), TBD-822)
    as `2d12a287`. The dependency table records the 13 dependency PRs merged today.
  - **Dependabot:** 0 open alerts after [#1178](https://github.com/fjcloudaiconsulting/tbd/pull/1178) (TBD-831).
  - **INF-05 is Fixed.** [#1095](https://github.com/fjcloudaiconsulting/tbd/pull/1095)
    merged the first-user bootstrap token (TBD-654 PR 3). The account purge
    (PR 4) remains open work.
- **2026-11-26:**
  - **#1007, #1089 and #1096 are merged** (2026-11-26) after the owner's
    production checks: the committed-secret check (TBD-739), then the
    `APP_ENV`, database-password and captcha check for #1096. They ship in
    v0.315.0, which is released but not yet deployed.
  - **Still Partial:** INF-05 (the first-user bootstrap token is in #1095,
    open) and INF-06 (nested org-workflow pins, TBD-826, and dropping
    `secrets: inherit` on the release job).
- **2026-11-03:**
  - **Register response (TBD-654 item 2):** PR 1 of 4, the backend
    email-first sign-up endpoints, merged as #1077. It ships in v0.306.0.
    The frontend (PR 2) must wait until that release is live. #1045 stays
    open until PR 3 replaces it.
  - **Related auth fixes merged:** #1068 (TBD-583, whole-second session
    cutoff on MySQL), #1070 (TBD-782, password hashing off the event loop)
    and #1071 (TBD-783, the captcha check fails closed on malformed
    replies).
  - **Release:** v0.306.0 (#1081) is merged; its tag was pending CI at
    handoff. Production still runs v0.305.0.
  - **Waiting on the owner:** #1007, item 1 of the owner decision queue
    (TBD-739).
- **2026-11-01:**
  - **Follow-up PRs:** all of them are merged. Eleven merged on 2026-10-25;
    #1035, #1041, #1042 and #1043 merged on 2026-11-01.
  - **Releases:** v0.304.0 and v0.305.0 were released on 2026-11-01.
    **Production runs v0.305.0** (cloud-infra #321), which carries every
    follow-up above. Neither release contains #1007, so the INF-03 secret
    gate did not apply.
  - **Waiting on the owner:** #1007, item 1 of the owner decision queue
    (TBD-739).
  - **Register response (TBD-654 item 2):** #1045 does not close the leak and
    is replaced by an approved email-first sign-up design, tracked in
    TBD-654. It ships in four PRs: the backend endpoints, the frontend, a
    setup-only `/register`, and a purge of never-verified accounts. Its
    follow-ups are TBD-778, TBD-779 and TBD-780.
  - **New follow-ups from the reviews of today's PRs:** TBD-766, TBD-767 and
    TBD-768.
- **Merged to `main` on 2026-10-24:** #1006, #1009, #1005, #1008 and #1004
  (security), #1003, #978, #1002, #872 and #941 (dependencies), and #1010 (this
  file). Later the same day, the owner-decision PRs #1019, #1020 and #1021
  (security) and #1016 (this file), then #1024 (BE-13 streaming caps), #1017
  (Python 3.14), #1023 (this file) and #1025 (test durations). Every check
  passed on each one before it merged. That covers 41 of the 58 findings; see the Merged column.
- **Live in `cloud-infra` (2026-10-24):** the production CORS list (FE-01), the
  edge request body limit (BE-13), tunnel-only access to the API with a
  network policy (INF-01), the client-IP header on the MCP workload (INF-02)
  and the readiness probes off the public route (INF-09). Each was checked from
  outside or with a read-only cluster check.
- **Waiting on the owner:** #1007 (check the production secrets first, item 1 of
  the owner decision queue; its 9 findings are not merged) and #929 (PyYAML
  builds from source on Python 3.15). #937 was closed in favour of #1003.
- **Release:** v0.303.1 was released on 2026-10-24 (release commit `cb42ff03`).
  It carries every merged fix above, plus Python 3.14, and three migrations:
  two additive `users` columns and one batched data clean-up of the tag
  dictionary. Production still runs 0.302.0. Renovate's staging bump to 0.303.1
  is waiting to automerge. The production bump,
  [cloud-infra #301](https://github.com/fjcloudaiconsulting/cloud-infra/pull/301),
  is pinned by digest and waits for staging by design. Jira TBD-750 tracks the
  deploy and its follow-ups:
  - the smoke false alarms (cloud-infra #282) clear;
  - drop the `--forwarded-allow-ips` `args` override;
  - confirm the Grafana uptime check;
  - tell MFA users that email codes are opt-in.

  The INF-03 secret gate does not apply to 0.303.1, which does not contain
  #1007. The apex landing site deploys from `main` on its own, so its changes
  are already live.
- **Follow-ups merged:** #1014 (tracker refresh) and #1015 (test durations).
- **Jira:** every finding has an issue (Jira column), labelled
  `security-assessment-2026-10`. Merged Fixed and Partial findings are Done,
  with their remaining work in a linked follow-up or owner-decision issue. The
  #1007 findings are In Progress. Needs owner and Not fixed findings are open.
  The project has no Jira versions, so the release is recorded in issue comments and in TBD-750.
- **Follow-up PRs (2026-10-25):** the open follow-ups and earlier-audit
  issues now have PRs. See "Follow-up PRs" below. None is merged yet.
- **Next:** the owner works through the decision queue (item 1 first) and
  releases #1011; the coding session takes the follow-ups and "Incoming from
  Jira" below.

## How to pick this up (any agent)

1. Read this whole file, then the handoff log at the end. The tables are a
   snapshot: confirm a PR's state with
   `gh pr view <n> --json state,mergedAt,mergeCommit` before acting on it.
2. Do your part (Jira, code, infrastructure checks, owner follow-ups).
3. Update this file in the same pass. You may change, add or remove anything:
   - change a row whose status, PR, Jira key or owner action moved;
   - add a row for a new finding or follow-up (next free ID in its layer, for
     example `BE-33`), or a row in the owner queue;
   - remove a row or section that no longer applies, and say why in the log;
   - keep the counts table in step with the findings table;
   - refresh the Merged and State columns with `gh` (the assessment session
     used a small script for this; a manual edit is fine).
4. Add an entry at the **top** of the handoff log: date, who you are, what you
   did, what you changed here, what comes next, and any questions for the
   owner. Do not rewrite other agents' entries; correct them in your own.
5. Ship the edit as a `docs(security): ...` PR from a fresh branch off `main`.
   First check that no other open PR edits this file; if one does, add to it or
   wait for it. The owner merges.
6. Keep it public-safe: neutral titles, no exploit detail, no secrets, no
   personal data.

## For the Jira agent

1. Use one Jira issue per finding ID. Put the ID first in the summary
   (`[BE-01] Bound decimal inputs on amount fields`) and add the label
   `security-assessment-2026-10`. Search for an existing issue with that ID or
   label before creating one.
2. Priority from severity: High → High, Medium → Medium, Low → Low,
   Info → Lowest.
3. Record the outcome on each issue: the status here, the PR link(s), the
   squash commit on `main` (State column of the PR tables), and the **Owner
   action** text as the remaining work. The **Commit** column names the
   finding's commit on its PR branch; after the squash merge it is still visible
   in the PR's Commits tab, but not on `main`.
4. Transition rules:
   - **Fixed**, and the Merged column shows a date: Done. Comment with the PR
     and its squash commit, and set the fix version once release-please
     publishes the release that contains it.
   - **Fixed**, not merged yet: In review, linked to the PR.
   - **Partial**: when the PR is merged, comment what was done. Then either keep
     the issue open for the remaining work, or close it and open a follow-up
     issue for the rest. Record both keys in the Jira column
     (`TBD-1, follow-up TBD-2`).
   - **Needs owner** / **Not fixed**: open, assigned to the owner, with the
     decision or follow-up from **Owner action**.
   - **Accepted**: close as Won't Do, with the reason.
5. Write each Jira key into the **Jira** column, following "How to pick this
   up".
6. The TBD workflow has only To Do, In Progress and Done. "In review" maps to
   In Progress, and "Won't Do" to Done with the reason in a comment.
7. Restricted detail for an issue's description comes from the owner's private
   report, never from this file.

## Pull requests

| PR | Branch | Scope | Findings | State |
|---|---|---|---|---|
| [#1006](https://github.com/fjcloudaiconsulting/tbd/pull/1006) | `security/input-bounds` | Request input bounds | BE-01, BE-07, BE-08, BE-11, BE-13, BE-16, BE-22, BE-27 | Merged 2026-10-24 as `2f365949` |
| [#1009](https://github.com/fjcloudaiconsulting/tbd/pull/1009) | `security/auth-sessions` | Sign-in, MFA and sessions | BE-02, BE-04, BE-21, BE-25, BE-26, BE-32, DB-06, FE-02, FE-03 | Merged 2026-10-24 as `8b9c95a3` |
| [#1005](https://github.com/fjcloudaiconsulting/tbd/pull/1005) | `security/tenant-logic` | Billing, invitations, accounts, settings | BE-05, BE-06, BE-14, BE-15, BE-17, BE-19, BE-23 | Merged 2026-10-24 as `772ab8e3` |
| [#1008](https://github.com/fjcloudaiconsulting/tbd/pull/1008) | `security/egress-audit` | AI provider reads, CSP sink, admin, webhooks | BE-09, BE-10, BE-12, BE-20, BE-24, BE-29, BE-30, DB-02, FE-03 | Merged 2026-10-24 as `7f478681` |
| [#1004](https://github.com/fjcloudaiconsulting/tbd/pull/1004) | `security/frontend` | CSV export, token URLs, apex CSP, security.txt | FE-01, FE-03, FE-04, INF-14 | Merged 2026-10-24 as `47b8e9f0` |
| [#1007](https://github.com/fjcloudaiconsulting/tbd/pull/1007) | `security/config-infra` | Production config, compose, export CLI, apex deploy, dependencies | INF-01, INF-03, INF-04, INF-05, INF-07, INF-10, INF-11, INF-15, DB-05 | Merged 2026-11-26 as `f54d37da` |
| [#1089](https://github.com/fjcloudaiconsulting/tbd/pull/1089) | `security/config-infra-followups` | Org workflow pins, apex build/deploy split, per-run smoke secrets (stacked on #1007) | INF-03, INF-06, INF-07 | Merged 2026-11-26 as `2155bd52` |
| [#1096](https://github.com/fjcloudaiconsulting/tbd/pull/1096) | `security/config-infra-followups-2` | `APP_ENV` defaults to production, dev DB password and open captcha refused in production (stacked on #1089) | INF-04, INF-05 | Merged 2026-11-26 as `a76290b1` |
| [#1095](https://github.com/fjcloudaiconsulting/tbd/pull/1095) | `TBD-654-register-setup-only` | Setup-only registration and first-user bootstrap token (TBD-654 PR 3) | INF-05 | Merged 2026-12-08 as `9d778b17` |
| [#1010](https://github.com/fjcloudaiconsulting/tbd/pull/1010) | `docs/security-assessment-tracker` | This file | none | Merged 2026-10-24 as `35caaab9` |
| [#1019](https://github.com/fjcloudaiconsulting/tbd/pull/1019) | `security/auth-audit-decisions` | Owner decisions: MFA email fallback, audit growth | BE-03, BE-10 | Merged 2026-10-24 as `a131686a` |
| [#1020](https://github.com/fjcloudaiconsulting/tbd/pull/1020) | `security/tenant-data-decisions` | Owner decisions: billing entitlements, org names, email addresses, tag dictionary | BE-05, DB-03, DB-01, BE-18 | Merged 2026-10-24 as `9c6f8148` |
| [#1021](https://github.com/fjcloudaiconsulting/tbd/pull/1021) | `security/infra-followups` | Public-only smoke test, proxy trust list, environment docs | INF-09, INF-01, INF-02 | Merged 2026-10-24 as `1fe8adaf` |
| [#1024](https://github.com/fjcloudaiconsulting/tbd/pull/1024) | `security/be13-body-stream-cap` | Streaming body caps on the CSP report and Mailgun routes | BE-13 | Merged 2026-10-24 as `8e1d127c` |

Dependency PRs handled in the same pass:

| PR | Change | State |
|---|---|---|
| [#1003](https://github.com/fjcloudaiconsulting/tbd/pull/1003) | Hold TypeScript below 7 in Renovate (replaces #937) | Merged 2026-10-24 as `993ebec1` |
| [#978](https://github.com/fjcloudaiconsulting/tbd/pull/978) | uv 0.13.5 | Merged 2026-10-24 as `c9203f83` |
| [#1002](https://github.com/fjcloudaiconsulting/tbd/pull/1002) | FastAPI 0.162.0 (routine Renovate update, not from the assessment) | Merged 2026-10-24 as `0e6fe9a7` |
| [#872](https://github.com/fjcloudaiconsulting/tbd/pull/872) | recharts 3.10.1; line charts animate unless the user prefers reduced motion | Merged 2026-10-24 as `238c793a` |
| [#941](https://github.com/fjcloudaiconsulting/tbd/pull/941) | react-resizable 4 | Merged 2026-10-24 as `effc9098` |
| [#929](https://github.com/fjcloudaiconsulting/tbd/pull/929) | Python 3.15 runtime (replaced by #1017) | Closed |
| [#937](https://github.com/fjcloudaiconsulting/tbd/pull/937) | TypeScript 7 (replaced by #1003) | Closed |
| [#1017](https://github.com/fjcloudaiconsulting/tbd/pull/1017) | Python 3.14 runtime, Renovate held below 3.15 until PyYAML ships cp315 wheels (replaces #929) | Merged 2026-10-24 as `807721ee` |
| [#1177](https://github.com/fjcloudaiconsulting/tbd/pull/1177) | uv update with upstream security fixes | Merged 2026-12-08 as `339b979f` |
| [#1174](https://github.com/fjcloudaiconsulting/tbd/pull/1174) | Renovate container dependency updates | Merged 2026-12-08 as `4b7dad1b` |
| [#1176](https://github.com/fjcloudaiconsulting/tbd/pull/1176) | Renovate backend framework update | Merged 2026-12-08 as `905f96eb` |
| [#1175](https://github.com/fjcloudaiconsulting/tbd/pull/1175) | Renovate charting dependency update | Merged 2026-12-08 as `29c83ccc` |
| [#1178](https://github.com/fjcloudaiconsulting/tbd/pull/1178) | Frontend dependency advisory fixes (TBD-831) | Merged 2026-12-08 as `e1925a79` |
| [#1180](https://github.com/fjcloudaiconsulting/tbd/pull/1180) | Renovate setup-node update to 7.2.0 | Merged 2026-12-08 as `45d2d57d` |
| [#1181](https://github.com/fjcloudaiconsulting/tbd/pull/1181) | Renovate uvicorn update to 0.56.0 | Merged 2026-12-08 as `bb18578f` |
| [#1182](https://github.com/fjcloudaiconsulting/tbd/pull/1182) | Renovate OpenTelemetry update to 1.46.1 | Merged 2026-12-08 as `a7566169` |
| [#1183](https://github.com/fjcloudaiconsulting/tbd/pull/1183) | Renovate Python non-major updates | Merged 2026-12-08 as `a430b69c` |
| [#1184](https://github.com/fjcloudaiconsulting/tbd/pull/1184) | Renovate jest-dom update to v8 | Merged 2026-12-08 as `0fa74650` |
| [#1185](https://github.com/fjcloudaiconsulting/tbd/pull/1185) | Renovate cryptography update to v51 | Merged 2026-12-08 as `a23f0134` |
| [#1186](https://github.com/fjcloudaiconsulting/tbd/pull/1186) | Renovate glob update to v15 | Merged 2026-12-08 as `d0d88f76` |
| [#1195](https://github.com/fjcloudaiconsulting/tbd/pull/1195) | npm non-major updates with a Vitest compatibility fix (TBD-837), superseding #1179 | Merged 2026-12-08 as `593409ea` |

## Follow-up PRs

Opened on 2026-10-25 for the follow-ups listed in **Owner action** and the
"Incoming from Jira" issues. All are merged: #1035, #1041, #1042 and #1043
on 2026-11-01, the rest on 2026-10-25.

| PR | Jira | Finding | Scope |
|---|---|---|---|
| [#1033](https://github.com/fjcloudaiconsulting/tbd/pull/1033) | TBD-735, TBD-716, TBD-654 | BE-02, BE-26 | Per-user failure window on the remaining password re-checks; single-use TOTP on token-mint step-ups; reset tokens bound to a jti and an email digest |
| [#1034](https://github.com/fjcloudaiconsulting/tbd/pull/1034) | TBD-654 | FE-03 | The MFA page no longer reads the challenge token from the query string |
| [#1027](https://github.com/fjcloudaiconsulting/tbd/pull/1027) | TBD-718 | BE-27 | Tag-suggestion prefix escaping |
| [#1031](https://github.com/fjcloudaiconsulting/tbd/pull/1031) | TBD-736 | BE-07 | Set-based import preview detectors |
| [#1039](https://github.com/fjcloudaiconsulting/tbd/pull/1039) | TBD-737 | BE-08 | Chunked, idempotent import confirm (migration) |
| [#1032](https://github.com/fjcloudaiconsulting/tbd/pull/1032) | TBD-726 | BE-22 | Scenario simulation off the event loop, per-user rate limits |
| [#1036](https://github.com/fjcloudaiconsulting/tbd/pull/1036) | TBD-727 | BE-23 | One lock order for invitation create and accept |
| [#1038](https://github.com/fjcloudaiconsulting/tbd/pull/1038) | TBD-738, follow-up TBD-751 | FE-03 | Invitation preview token in a request body; the GET form stays one release |
| [#1041](https://github.com/fjcloudaiconsulting/tbd/pull/1041) | TBD-692 | BE-28 | Merchant dictionary votes computed server-side, one per org (migration) |
| [#1030](https://github.com/fjcloudaiconsulting/tbd/pull/1030) | TBD-655 | DB-04 | App support for a separate migrations database URL; the user split stays in cloud-infra |
| [#1035](https://github.com/fjcloudaiconsulting/tbd/pull/1035) | TBD-584 | none | Removes the local-model provider; base for the AI adapter follow-ups (migration) |
| [#1042](https://github.com/fjcloudaiconsulting/tbd/pull/1042) | TBD-607 | BE-09 | Typed errors for malformed provider responses; token counts and costs never negative (stacked on #1035) |
| [#1043](https://github.com/fjcloudaiconsulting/tbd/pull/1043) | TBD-719 | DB-06 | AI-key fingerprint keyed with an HMAC; old rows upgrade on revalidate (stacked on #1035) |
| [#1029](https://github.com/fjcloudaiconsulting/tbd/pull/1029) | TBD-749 | none | Trial and period dates use the UTC date |
| [#1040](https://github.com/fjcloudaiconsulting/tbd/pull/1040) | TBD-661 | FE-01 | Docs only: the founder-count endpoint has no caller |

Merge notes for this set:

- #1035, #1039 and #1041 each add a `095_*` migration on top of `094`. Merge
  them one at a time; re-point the next one's `down_revision` to the previous
  head (and renumber it) before merging.
- #1032 and #1038 both edit `test_rate_limit_catalogue_drift.py` on different
  lines; #1038 also moves the public-route count from 30 to 31.

## Merge notes

- Every backend PR regenerated `backend/.test_durations`, so later PRs
  conflicted on that file. The merge run combined both sides' entries, and the
  durations fence passes on `main`. A fresh harvest from the test-durations
  workflow on `main` is in
  [#1015](https://github.com/fjcloudaiconsulting/tbd/pull/1015).
- When #1007 is merged after #1004, `docs/operations/ENVIRONMENT.md` conflicts
  on the `BACKEND_CORS_ORIGINS` row: keep #1004's row and append #1007's
  sentence about the `config.production_open_default` warning.

## Findings

Status values: Fixed, Partial, Needs owner, Not fixed, Accepted. **Merged**
shows the date every listed PR reached `main`, `partly` when only some have,
`no` when none has, and `–` when there is no PR.

| Severity | Total | Fixed | Partial | Needs owner | Not fixed | Accepted |
|---|---|---|---|---|---|---|
| High | 1 | 1 | 0 | 0 | 0 | 0 |
| Medium | 11 | 8 | 3 | 0 | 0 | 0 |
| Low | 33 | 26 | 5 | 2 | 0 | 0 |
| Info | 13 | 6 | 4 | 2 | 0 | 1 |
| **All** | **58** | **41** | **12** | **4** | **0** | **1** |

| ID | Title | Severity | Status | PR | Merged | Commit | Owner action | Jira |
|---|---|---|---|---|---|---|---|---|
| BE-01 | Bound decimal inputs on amount fields | High | Fixed | #1006 | 2026-10-24 | `10dd5a3d` | | TBD-672 |
| BE-02 | Per-account limits on password and second-factor attempts | Medium | Fixed | #1009 | 2026-10-24 | `82c7c52e`, `591c50fe` | Follow-up: route the remaining password re-checks (password change, email change, token-minting step-ups) through the per-user window | TBD-677, follow-up TBD-735 |
| BE-03 | Email-code MFA fallback policy | Medium | Fixed | #1019 | 2026-10-24 | `4c5bf67e`, `3117581e` | After the release, tell MFA users that email codes are now opt-in | TBD-680 |
| BE-04 | End sessions on password reset and change | Medium | Fixed | #1009 | 2026-10-24 | `7ceb5679` | | TBD-685 |
| BE-05 | Self-service plan change restrictions | Medium | Partial | #1005, #1020 | 2026-10-24 | `f862b6c2`, `5f1b4f04` | Decide whether paid plans require payment, and enforce seat limits, once billing is live | TBD-689 |
| BE-06 | Invitation limits and response uniformity | Medium | Fixed | #1005 | 2026-10-24 | `933b79a1` | | TBD-693 |
| BE-07 | CSV import preview row cap | Medium | Fixed | #1006 | 2026-10-24 | `a90b05b6` | Follow-up: batch the per-row preview detectors | TBD-697, follow-up TBD-736 |
| BE-08 | Import confirm row cap | Medium | Fixed | #1006 | 2026-10-24 | `17e3630e` | Follow-up: chunked commits and an idempotent confirm | TBD-701, follow-up TBD-737 |
| BE-09 | Size cap on AI provider responses | Medium | Fixed | #1008, #1042 | 2026-10-24, 2026-11-01 | `c55f200a`, `f79250eb` | | TBD-705, TBD-607 |
| BE-10 | Audit-log growth controls | Medium | Partial | #1008, #1019 | 2026-10-24 | `9db358e9`, `1fe1b17c`, `56dfe283`, `42d419f0` | Confirm the CSP drop alert (cloud-infra #281) once the release runs | TBD-709 |
| BE-11 | Reports filter list bounds | Medium | Fixed | #1006 | 2026-10-24 | `18a5a090` | | TBD-713 |
| INF-01 | Origin client-IP trust | Medium | Partial | #1007, #1021 | partly | `adb3004e`, `0f243931` | Release #1007 after the production secret check (owner item 1); the cloud-infra checks are done | TBD-717 |
| FE-01 | CORS origin list for the apex and www hosts | Low | Fixed | #1004 | 2026-10-24 | `d4b157be` | | TBD-720 |
| FE-02 | Google SSO callback token binding | Low | Fixed | #1009 | 2026-10-24 | `ff722648` | Deploy the backend before or with the frontend | TBD-728 |
| FE-03 | One-time tokens in URLs | Low | Partial | #1004, #1008, #1009 | 2026-10-24 | `33543891`, `3f00189c`, `582f71f9` | Delete existing stored CSP report rows. Follow-ups: the invitation preview token moved to a request body (#1038), and the GET form that took it in the URL is removed (TBD-751) | TBD-729, follow-ups TBD-738, TBD-751 |
| FE-04 | CSV export formula neutralisation | Low | Fixed | #1004 | 2026-10-24 | `3385f921` | | TBD-730 |
| BE-12 | Secret fields in validation error bodies | Low | Fixed | #1008 | 2026-10-24 | `1254d326` | | TBD-731 |
| BE-13 | Upload size enforcement while reading | Low | Fixed | #1006 | 2026-10-24 | `cf41e6e8` | | TBD-732 |
| BE-14 | Role check on balance-moving account edits | Low | Fixed | #1005 | 2026-10-24 | `601acc54` | | TBD-733 |
| BE-15 | Concurrent balance update safety | Low | Fixed | #1005 | 2026-10-24 | `a8b9b95a` | | TBD-734 |
| BE-16 | Loan input validation | Low | Fixed | #1006 | 2026-10-24 | `e70cb11b` | | TBD-674 |
| BE-17 | Balance tracking when converting skipped import rows | Low | Fixed | #1005 | 2026-10-24 | `e5e3a023` | | TBD-676 |
| BE-18 | Shared tag dictionary contribution threshold | Low | Fixed | #1020 | 2026-10-24 | `dee1418e` | | TBD-678 |
| BE-19 | Reserved settings key normalisation | Low | Fixed | #1005 | 2026-10-24 | `1e55827e` | Check production `org_settings` for non-ASCII keys | TBD-682 |
| BE-20 | Interactive session for admin subscription and announcement writes | Low | Fixed | #1008 | 2026-10-24 | `519234eb` | | TBD-684 |
| BE-21 | Atomic recovery-code consumption | Low | Fixed | #1009 | 2026-10-24 | `cf2ea62c` | | TBD-687 |
| BE-22 | Scenario simulation input bounds | Low | Partial | #1006 | 2026-10-24 | `962d4dd3` | Follow-up: run the simulation off the event loop | TBD-690, follow-up TBD-726 |
| BE-23 | Plan limit enforcement | Low | Partial | #1005 | 2026-10-24 | `b14936d2` | Decide seat limits during the beta and when to enforce the `plans` entitlement; follow-up: take the org and invitation locks in the same order on create and accept | TBD-696, follow-up TBD-727 |
| BE-24 | Mailgun webhook input validation | Low | Fixed | #1008 | 2026-10-24 | `f504ae4e` | | TBD-699 |
| BE-25 | Login timing uniformity | Low | Fixed | #1009 | 2026-10-24 | `b813f523` | | TBD-702 |
| BE-32 | Second factor for MFA management and email change | Low | Fixed | #1009 | 2026-10-24 | `4091ef92`, `44740681` | | TBD-706 |
| DB-01 | Email collation for identity matching | Low | Fixed | #1020 | 2026-10-24 | `83803591` | | TBD-708 |
| DB-02 | Credentials in AI provider base URLs | Low | Partial | #1008 | 2026-10-24 | `29cefd9e` | Find stored base URLs with credentials and ask those orgs to rotate | TBD-711 |
| DB-03 | Org-name uniqueness scope | Low | Fixed | #1020 | 2026-10-24 | `8cc501b0` | | TBD-715 |
| DB-04 | Database principal separation | Low | Needs owner | | – | | Split migrator and runtime database users (cloud-infra) | TBD-721 |
| DB-05 | Export CLI file permissions | Low | Fixed | #1007 | 2026-11-26 | `d803ce12` | | TBD-722 |
| INF-02 | MCP failed-auth ceiling keying | Low | Fixed | #1021 | 2026-10-24 | `e06d770a` | Carry the same setting to the production MCP when it deploys (TBD-610) | TBD-723 |
| INF-03 | Production secret validation coverage | Low | Fixed | #1007 | 2026-11-26 | `f5d32fec` | Deploy gate passed: the owner checked the production secrets before the merge (TBD-739) | TBD-724 |
| INF-04 | `APP_ENV` default | Low | Fixed | #1007, #1096 | 2026-11-26 | `6c668014`, `21476d7d` and its follow-up | Unset means production; an unrecognised value refuses to boot | TBD-725 |
| INF-05 | Captcha and first-user bootstrap defaults | Low | Fixed | #1007, #1096, #1095 | 2026-11-26, 2026-12-08 | `588344e3`, `2e0ce55b`, `e28002d6` | | TBD-673 |
| INF-06 | Reusable workflow pinning and secret inheritance | Low | Partial | #1089 | 2026-11-26 | `2301e541` | Known gap: nested org-workflow calls are still at `@v1`; pin them in `fjcloudaiconsulting/.github`, then bump tbd's pin to that release; drop `secrets: inherit` and confirm with one release run | TBD-675 |
| INF-07 | Deploy secret isolation and wrangler pinning | Low | Fixed | #1007, #1089 | 2026-11-26 | `700aa0f3`, `79984cdd` | The first split apex deploy after the merge succeeded on `2155bd52` | TBD-679 |
| INF-08 | Smoke-account identifier in history | Low | Needs owner | | – | | Rotate the smoke account identifier | TBD-681 |
| INF-09 | Health probe exposure | Low | Fixed | #1021 | 2026-10-24 | `f846e6e7` | | TBD-683 |
| INF-10 | Dev compose network exposure | Low | Fixed | #1007 | 2026-11-26 | `0751d31d` | | TBD-686 |
| BE-26 | TOTP step reuse | Info | Partial | #1009 | 2026-10-24 | `82c7c52e` | Follow-up: apply the TOTP replay guard to the MFA checks on token minting | TBD-688, follow-up TBD-716 |
| BE-27 | LIKE escaping and free-text bounds | Info | Partial | #1006 | 2026-10-24 | `331053c0` | Follow-up: escape the tag-suggestion prefix | TBD-691, follow-up TBD-718 |
| BE-28 | Merchant dictionary vote attribution | Info | Fixed | #1041 | 2026-11-01 | `70209de3` | Follow-up: lock ordering between opt-out and import | TBD-692, follow-up TBD-766 |
| BE-29 | User merge foreign-key coverage | Info | Fixed | #1008 | 2026-10-24 | `ad1a989f` | | TBD-694 |
| BE-30 | Typed superadmin-guard errors | Info | Fixed | #1008 | 2026-10-24 | `9885ea52` | | TBD-695 |
| BE-31 | `agent:auto` scope behaviour | Info | Accepted | | – | | By design: reversible writes without confirmation | TBD-698 |
| DB-06 | Step-up token storage and key fingerprint | Info | Partial | #1009, #1043 | 2026-10-24, 2026-11-01 | `95d3bc67`, `78e82e4b` | Follow-up: clear the fingerprints stored before the HMAC | TBD-700, TBD-719, follow-up TBD-767 |
| INF-11 | `seed.py` in production images | Info | Fixed | #1007 | 2026-11-26 | `412d4c33` | | TBD-703 |
| INF-12 | Legacy encrypted secrets in history | Info | Needs owner | | – | | Confirm the secrets in the legacy app spec were rotated | TBD-704 |
| INF-13 | Commit metadata emails | Info | Partial | | – | | Identity chosen and the assessment branches re-authored; older history keeps earlier addresses; delete the stale `chore/graphify-refresh-2026-10-15` branch | TBD-707 |
| INF-14 | `security.txt` | Info | Fixed | #1004 | 2026-10-24 | `0d284c22` | Enable GitHub private vulnerability reporting; renew `Expires` yearly | TBD-710 |
| INF-15 | Dependency advisory audit | Info | Fixed | #1007, #1178 | 2026-11-26, 2026-12-08 | `f4b27914`, `6dc983e7` | 0 open Dependabot alerts confirmed on 2026-12-08 after #1178 (TBD-831) | TBD-712 |
| INF-16 | Settings outside this repo | Info | Needs owner | | – | | Add a minimum release age for uv in the shared Renovate preset | TBD-714 |

## Owner decision queue

Ordered by urgency. Each item is also an **Owner action** above.

1. (TBD-739) **Before releasing #1007:** check that no production secret equals a value
   in `_PUBLIC_SECRET_VALUES` or starts with `dev-only`. The backend Deployment
   uses `strategy: Recreate`, so a match stops the API until that secret is
   rotated.
2. (TBD-745) The production configuration ticket remains To Do. INF-05 is Fixed.
3. (TBD-744) Production data clean-ups: stored CSP rows (FE-03), AI base URLs (DB-02),
   settings keys (BE-19).
4. (TBD-742) BE-10: the CSP drop alert is applied (cloud-infra #281); confirm
   it once the release runs. Retention, rotation dedupe and the refresh limit
   shipped in #1019.
5. (TBD-741) BE-05 and BE-23: payment for paid plans and seat limits, once
   billing is live. Entitlements for lapsed subscriptions shipped in #1020.
6. (TBD-746) INF-06, INF-07, INF-16: CI and Renovate settings.
7. DB-04 (TBD-721): separate migrator and runtime database users.
8. (TBD-747) INF-08, INF-12, INF-13, INF-14: repository and disclosure housekeeping.
9. (TBD-748) Dependencies: PyYAML has no Python 3.15 wheels yet, so it builds from source
   in the image (#929); the TypeScript 7 hold (#1003).
10. After the release: tell MFA users that email codes are now opt-in (BE-03).

Done and removed from this queue on 2026-10-24: the edge and origin checks
(TBD-740), the email-code MFA fallback policy (BE-03), the production CORS list
(TBD-743), and the BE-18, DB-01 and DB-03 decisions.

## Incoming from Jira

Open TBD issues outside this assessment that touch the same work. Neutral
titles only; the detail is in Jira.

| Jira | Topic | Related finding | Suggested action |
|---|---|---|---|
| TBD-653 | Sign-in and MFA attempt limits (earlier audit) | BE-02, BE-26 | Checked 2026-10-25: all three items shipped in #1009; the remaining paths are in #1033. Close when #1033 merges |
| TBD-611 | Login timing (earlier audit) | BE-25 | Confirmed shipped in #1009; closed 2026-10-25 |
| TBD-654 | Auth hardening lows (earlier audit) | BE-25, FE-03, INF-05 | Jira is Done. Items 1 and 3 (backend) shipped in #1009; item 3 (frontend) in #1034; item 4 in #1033. For item 2, PRs 1–3 merged in #1077, #1087 and #1095. PR 4, the purge of never-verified accounts, remains open work. TBD-778, TBD-779 and TBD-780 remain To Do |
| TBD-609 | AI credential base URL handling | DB-02 | Confirmed: #1008 masks the stored URL; #1121 adds tests that keep it masked. Closed 2026-11-08 |
| TBD-655 | Database user separation | DB-04 | Same work as DB-04; the app part is #1030, the user split follows in cloud-infra |
| TBD-477, TBD-401, TBD-475 | CSP report writer, audit retention, audit UI | BE-10 | The writer is bounded by #1008, and CSP rows have a 30-day retention since #1019; check each, then narrow or close |
| TBD-607 | AI adapter error handling | BE-09 | Related hardening in the same code; #1042, stacked on #1035 |
| TBD-661 | Founder-count endpoint and apex connect-src | FE-01 | The apex CSP was already fixed in #1004; docs in #1040; keeping or dropping the endpoint needs an owner decision |
| TBD-656 | Supply-chain and CI settings | INF-06, INF-07 | Same area as owner item 6 |
| TBD-442 | First-user setup | INF-05 | Setup-only registration and the bootstrap token merged in #1095 |
| TBD-610 | MCP server deployment | INF-02 | When it deploys: the same client-IP settings and network policy as staging, and the OAuth discovery paths routed to the backend |
| TBD-658, TBD-659, TBD-639 | Python, Renovate and toolchain upgrades | INF-15 | Same decision as owner item 9 |
| TBD-749 | A KPI test fails between local and UTC midnight | none | Root cause was in the service (local date); fixed in #1029 |

## Handoff log

Newest first. Add your entry at the top; keep entries short and public-safe.

### 2026-12-08: TBD Triager coordination session

- **Did:** Verified today's merges and open PRs in GitHub and confirmed zero open
  Dependabot alerts after #1178. Confirmed #1095 merged as `9d778b17`.
- **Other merges** covered migration CI (#1187), logging test reliability (#1190),
  frontend build types (#1191), the shared SSO disclosure key
  ([#1192](https://github.com/fjcloudaiconsulting/tbd/pull/1192), TBD-835,
  `9b9bcba9`), and the CI route-type check (#1194).
- **Open** [#1196](https://github.com/fjcloudaiconsulting/tbd/pull/1196)
  (TBD-838) makes the budgets layout test deterministic.
- **Changed here:** Updated current state, the PR tables, and the INF-05 and
  INF-15 rows. Reconciled the counts with the findings table and recorded the
  outstanding TBD-654 follow-ups.
- **Next:** Publish the release through release-please
  ([#1188](https://github.com/fjcloudaiconsulting/tbd/pull/1188)), then deploy.

### 2026-11-26: wave A and B merge (Claude Code, with Jira)

- **Did:** merged #1007, #1089 and #1096 in order, each after an
  adversarial review, plus #1164. Released v0.315.0.
- **Changed here:** merge dates for INF-03 to INF-07, INF-10, INF-11,
  INF-15 and DB-05; INF-15 is now Fixed; INF-07's apex deploy check passed.
- **Next:** INF-05's bootstrap token (#1095, after #1087 is live) and
  INF-06's nested pins (TBD-826). Jira handoff: TBD-830.

### 2026-11-23: Dependabot refresh (Claude Code, with Jira)

- **Did:** #1157 (TBD-816) refreshed `frontend/pnpm-lock.yaml` within the
  existing ranges, clearing the open Dependabot alerts, all in dev and
  build tooling. Shipped in v0.313.0.
- **Changed here:** INF-15 no longer needs a `vite` override decision. The
  finding stays Partial until #1007 merges.
- **Next:** nothing new for INF-15 beyond #1007.

### 2026-11-08, overnight round: coding session (Claude Code, with Jira access)

- **Did:** merged #1103, #1109, #1111 to #1115, #1117 to #1119 and #1121 to
  #1125 (independent review on each).
- **Security-relevant:** #1121 (TBD-609) adds tests that lock in the DB-02
  masking; #1125 (TBD-374) refuses superadmin targets by error code; #1122
  (TBD-348) gates broadcast resume.
- **Changed here:** the TBD-609 row.
- **Next:** DB-02 stays Partial until the stored-URL clean-up (TBD-711).

### 2026-11-03, backlog round: coding session (Claude Code, with Jira access)

- **Did:** parallel agent teams on the high-priority backlog, one independent
  review per PR, and a local integration run of the first merge batch.
  Merged #1067 to #1073, #1075, #1077, #1079 and #1080 (which combined three
  agent-parity PRs), then the v0.306.0 release (#1081).
- **Security-relevant:** #1068 (TBD-583), #1070 (TBD-782), #1071 (TBD-783)
  and #1077 (TBD-654 PR 1). Agent-tool tiers are tightened in #1080: every
  money-moving recurring and account change needs a browser confirm.
- **Changed here:** current state and the TBD-654 row.
- **Next:** TBD-654 PR 2 after v0.306.0 is live; owner item 1 for #1007
  (TBD-739).

### 2026-11-01, PR queue and releases: coding session (Claude Code, with Jira access)

- **Did:**
  - Rebased and gated the open PRs, with one independent review each.
  - Fixed two review findings before merge: #1042 now refuses non-string
    model ids, and #1048 keeps the transaction update route in the agent
    parity gaps.
  - Merged, in order: the Renovate bumps, #1035, #1042, #1043, #1041 and
    #1048.
  - Released v0.304.0 and v0.305.0. Production runs v0.305.0.
- **Changed here:**
  - Current state.
  - The "Follow-up PRs" intro.
  - Finding rows BE-09 (adds #1042), BE-28 (now Fixed) and DB-06 (stays
    Partial until TBD-767).
- **Not changed, for the Jira agent:** the rows for the findings closed by
  the 2026-10-25 follow-ups (BE-02, BE-07, BE-08, BE-22, BE-23, BE-26, BE-27,
  DB-04, FE-01, FE-03) still show their 2026-10-24 state. Reconcile each one
  with its Jira issue before moving any of them to Fixed.
- **Next:**
  - TBD-654: build the email-first sign-up in four PRs (the design ruling
    and the delivery order are on TBD-654).
  - Owner item 1 for #1007 (TBD-739).

### 2026-10-25, follow-up PRs: sprint coordinator (Claude Code, with Jira access)

- **Did:** ran parallel agent teams over the sprint and the assessment
  follow-ups. Opened the PRs in "Follow-up PRs", each with CI green; an
  independent review of #1033 and #1035 found nothing blocking, and its fixes
  are in. Recorded each PR in Jira; closed TBD-611; opened TBD-751.
- **Changed here:** Current state, the new "Follow-up PRs" section and the
  "Incoming from Jira" rows for TBD-653, TBD-611, TBD-654, TBD-655, TBD-607,
  TBD-661 and TBD-749. Finding statuses are unchanged until the PRs merge.
- **Next:** the owner reviews and merges the follow-up PRs (mind the `095`
  migration order; #1042 and #1043 after #1035), then the Jira agent closes
  the follow-up issues and moves the Partial findings their PRs complete to
  Fixed.
- **Questions for the owner:** TBD-654 item 2 (register response); TBD-661
  (keep or drop the founder-count endpoint); TBD-692 (existing vote counts,
  vote withdrawal on opt-out, export exclusion); TBD-737 (whether the
  idempotency key becomes required); TBD-719 (backfill old fingerprints or
  let them upgrade on revalidate).

### 2026-10-25, release 0.303.1 and handoff: assessment session (Claude Code, with Jira access)

- **Did:**
  - Merged and released 0.303.1 with the owner: #1024, #1023 and the release PR #1011, then #1025.
  - Moved the backend to Python 3.14 (#1017, closing #929); TBD-658 is Done.
  - Added the #1024 line that release-please missed to the v0.303.1 notes.
  - Released the rate-limited Renovate tbd bumps, which opened cloud-infra #301.
  - Recorded the outcomes in Jira, opened TBD-750 for the deploy, and cleaned up all local worktrees, branches and images from this work.
- **Changed here:** Current state, the PR tables (#1024, #1017, #929) and the State and Merged columns.
- **Next:** TBD-750 (staging, then cloud-infra #301, then its follow-ups). TBD-739 (the secret check before #1007) needs the machine that holds the SOPS age key. TBD-744 (the production data checks) needs cluster access.
- **Questions for the owner:** none new.

### 2026-10-24, live state: Jira agent (Claude Code, with Jira access)

- **Did:** recorded #1019, #1020 and #1021 in Jira and closed BE-03, BE-18,
  DB-01 and DB-03. With the infra session, verified the `cloud-infra` changes
  from outside and with read-only cluster checks: the CORS list, the edge body
  limit, tunnel-only API access, the network policy, the narrowed proxy trust
  list, `APP_ENV` on every backend process, the MCP client-IP header and the
  probe routes. Closed TBD-740, TBD-743, INF-02 and INF-09, and narrowed
  TBD-741, TBD-742 and TBD-745.
- **Changed here:** the rows for BE-03, BE-05, BE-10, BE-13, BE-18, DB-01,
  DB-03, FE-01, INF-01, INF-02, INF-04 and INF-09, the counts, Current state,
  the PR table, the owner queue (renumbered, so item numbers in older entries
  refer to the old order; one new item: the MFA notice) and the "Incoming from
  Jira" rows that point at it.
- **Next:** owner item 1, then the release (#1011) and the image bump. Once
  that is live, set the fix version on the closed issues.
- **Questions for the owner:** the queue, item 1 first.

### 2026-10-24, Jira reconciliation: Jira agent (Claude Code, with Jira access)

- **Did:** created one Jira issue per finding (58), nine follow-ups linked to
  their findings, ten owner-decision tasks (queue items 1, 2, 4 to 9, 11 and
  12; items 3 and 10 are the findings' own issues) and one task for the KPI
  test. Recorded the outcome, PR links and a comment on each, and closed the
  merged findings. Linked the earlier overlapping issues listed in "Incoming
  from Jira".
- **Changed here:** the Jira column, Jira keys in the owner queue, Current
  state, the workflow note for the Jira agent, and the new "Incoming from Jira"
  section. Item 13 of the private queue (merge order) is done and dropped.
- **Next:** the owner works through the queue, item 1 first, and releases
  #1011, then sets the fix version on the closed issues. The coding session
  takes the follow-ups and the "Incoming from Jira" checks.
- **Questions for the owner:** the decision queue; and whether to close the
  earlier overlapping issues once the coding session confirms them.

### 2026-10-24, after the merge run: assessment session

- **Did:** the owner's merge run merged eleven PRs, each with every check
  passing (see Current state). Harvested the test durations on `main` (#1015).
- **Changed here:** refreshed the State and Merged columns, Current state,
  release notes and merge notes.
- **Next:** the Jira agent can start now. Close the Fixed findings whose Merged
  column has a date, with the release from #1011 as the fix version once it ships. Keep the
  #1007 findings in review, and handle Partial and Needs owner as described
  above. The owner merges this PR and #1015.
- **Questions for the owner:** the release (#1011) and the queue items, item 1
  first.

### 2026-10-24: assessment session (Claude Code in the repo checkout, no Jira access)

- **Did:** ran the assessment (58 findings) and opened the six fix PRs, this
  tracker and the dependency PRs. Re-authored the PR commits to the owner's
  chosen identity and updated every commit ID in this file and in the PR
  descriptions. The owner then started the merge run.
- **Changed here:** restructured the file for handoffs: Current state, How to
  pick this up, the Merged and State columns, merge notes and this log. The
  Jira rule for Fixed is now Done on merge, with the release recorded as the
  fix version.
- **Next:** this session refreshes the file when the merge run ends and
  re-harvests the test durations on `main`. The Jira agent creates or finds an
  issue per finding, records the outcome, closes the merged Fixed ones, and
  writes the keys back here.
- **Questions for the owner:** none beyond the decision queue.
