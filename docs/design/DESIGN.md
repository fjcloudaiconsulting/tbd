---
name: The Better Decision
description: Personal finance planning app — line-item budget, forecast, and actuals for individuals and households.
colors:
  bg: "#070d18"
  surface: "#0B1F3A"
  surface-raised: "#122a4a"
  surface-overlay: "#163157"
  border: "#1a3560"
  border-subtle: "#122a4a"
  border-strong: "#5a7099"
  text-primary: "#E6EAF0"
  text-secondary: "#9ba8bd"
  text-muted: "#8f9db2"
  accent: "#D4A64A"
  focus: "#D4A64A"   # focus indicator; aliases accent, re-pointed on navy chrome
  accent-hover: "#B88A2E"
  accent-dim: "#D4A64A1F"
  accent-text: "#0B1F3A"
  danger: "#f98080"
  danger-hover: "#f15252"
  danger-dim: "#F980801F"
  danger-text: "#0B1F3A"
  success: "#4ade80"
  success-dim: "#4ADE801F"
  info: "#6aafd8"
  info-dim: "#6AAFD81F"
  warning: "#f59e0b"
  warning-hover: "#d97706"
  warning-dim: "#F59E0B29"
  warning-text: "#0B1F3A"
  scrim: "#070D188C"
  modal-scrim: "#00000066"
  modal-scrim-strong: "#00000080"
  chart-1: "#f9699b"
  chart-2: "#6bc41d"
  chart-3: "#d78dfb"
  chart-4: "#14cfad"
  chart-5: "#fccb08"
  chart-6: "#02afdc"
  chart-7: "#fb9060"
  chart-8: "#6b87f7"
  sidebar-bg: "#06101e"
  sidebar-text: "#7a8da6"
  sidebar-text-bright: "#E6EAF0"
  sidebar-muted: "#788ba4"
  sidebar-hover: "#D4A64A0F"
  sidebar-active-bg: "#D4A64A1F"
  sidebar-active-text: "#D4A64A"
  sidebar-border: "#D4A64A14"
typography:
  display:
    fontFamily: "Fraunces, Georgia, serif"
    fontSize: "1.5rem"
    fontWeight: 500
    lineHeight: 1.15
    letterSpacing: "normal"
  body:
    fontFamily: "Outfit, system-ui, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: 1.5
    letterSpacing: "normal"
  label:
    fontFamily: "Outfit, system-ui, sans-serif"
    fontSize: "0.75rem"
    fontWeight: 600
    lineHeight: 1
    letterSpacing: "0.08em"
rounded:
  sm: "2px"
  md: "8px"
  lg: "12px"
  full: "9999px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "16px"
  lg: "24px"
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.accent-text}"
    typography: "{typography.body}"
    rounded: "{rounded.md}"
    padding: "8px 16px"
  button-primary-hover:
    backgroundColor: "{colors.accent-hover}"
    textColor: "{colors.accent-text}"
    typography: "{typography.body}"
    rounded: "{rounded.md}"
    padding: "8px 16px"
  button-secondary:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.text-primary}"
    typography: "{typography.body}"
    rounded: "{rounded.md}"
    padding: "8px 16px"
  button-danger-solid:
    backgroundColor: "{colors.danger}"
    textColor: "{colors.danger-text}"
    typography: "{typography.body}"
    rounded: "{rounded.md}"
    padding: "8px 16px"
  button-warning:
    backgroundColor: "{colors.warning}"
    textColor: "{colors.warning-text}"
    typography: "{typography.body}"
    rounded: "{rounded.md}"
    padding: "8px 16px"
  card:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.text-primary}"
    rounded: "{rounded.lg}"
    padding: "16px 24px"
  input:
    backgroundColor: "{colors.surface-raised}"
    textColor: "{colors.text-primary}"
    typography: "{typography.body}"
    rounded: "{rounded.md}"
    padding: "8px 12px"
  label:
    textColor: "{colors.text-muted}"
    typography: "{typography.label}"
  badge-success:
    backgroundColor: "{colors.success-dim}"
    textColor: "{colors.success}"
    padding: "2px 8px"
  badge-warning:
    backgroundColor: "{colors.warning-dim}"
    textColor: "{colors.warning}"
    padding: "2px 8px"
  badge-error:
    backgroundColor: "{colors.danger-dim}"
    textColor: "{colors.danger}"
    padding: "2px 8px"
  badge-info:
    backgroundColor: "{colors.info-dim}"
    textColor: "{colors.info}"
    padding: "2px 8px"
  badge-neutral:
    backgroundColor: "{colors.surface-raised}"
    textColor: "{colors.text-secondary}"
    padding: "2px 8px"
---

# Design System: The Better Decision

## 1. Overview

**Creative North Star: "The Household Ledger"**

A premium financial ledger reimagined for the screen. The system descends from the user's monthly Google Sheet — line-item budgets, per-account separation, executed-vs-forecast totals — but rejects every spreadsheet visual cue (gridlines, uniform rows, no hierarchy). The aesthetic is editorial: a serif display face, a calm dark-navy field, and a single brass accent that earns its place. It is meant to feel like a kept book, not a control panel.

Two registers must coexist without friction: a solo user planning ahead at 11pm on a Tuesday, and a couple reviewing the month over a Saturday coffee. Neither should feel patronized by friendly illustration, nor cornered by corporate stiffness. Numbers, dates, and statuses are the heroes; chrome serves them.

What this system explicitly rejects: the bank-app idiom (heavy navy-and-white corporate chrome, paternalistic copy, big circular avatar greetings, "Dear Customer" tone) and the spreadsheet skin (gridlines as hierarchy, identical rows, no weight contrast, no grouping). The Better Decision is a planning tool that happens to handle money, not a transactional account viewer.

**Key Characteristics:**

- Editorial-confident, not corporate-formal
- Tonal depth, not shadow-heavy
- Single accent, used rarely
- Numbers-first typography
- Calm at rest, expressive on state
- Light default, dark theme available and equally considered

## 2. Colors

A muted financial palette with one warm accent. Deep navies do the work of containment and hierarchy; brass appears only where the eye should land. Every color is a CSS custom property: the `--theme-*` layer holds the raw values per theme, and `@theme` exposes them as `--color-*` so Tailwind utilities (`bg-surface`, `text-text-primary`) resolve through the live theme.

**Values live in `frontend/app/globals.css`; this document owns roles and rules.** The frontmatter hexes mirror the dark tier (`:root`) and are fenced against it by `frontend/tests/convention/design-md-tokens.test.ts`, which fails rather than regenerates. The light tier's values exist only in `globals.css`. Prose below names tokens and never quotes a hex, because a quoted value drifts silently: this document once recorded a `text-muted` the runtime had abandoned for failing WCAG 1.4.3, and two independent readers measured the same wrong contrast from it.

### Primary

- **Brass Tally** (`accent`): The single warm accent. Reserved for primary CTAs, the active item in a list or sidebar, and the focus ring. In a typical screen it should appear in *one* place, two at most. The hover state shifts to **Aged Brass** (`accent-hover`) and the dim state to its 12%-alpha tint (`accent-dim`) for subtle emphasis like selection backgrounds. On dark, brass ink (`accent-text`) is Ledger Navy; on light it flips to white for AA contrast on the brass fill.

### Neutral (Dark Theme)

- **Night Navy** (`bg`): The deepest layer; the page background and the sidebar context.
- **Ledger Navy** (`surface`): Surface color for cards, panels, and modals. The brand's anchor color.
- **Raised Navy** (`surface-raised`): One step up from `Ledger Navy`; for inputs, hovered rows, and stand-out content within a surface.
- **Overlay Navy** (`surface-overlay`): Two steps up; for elements floating above a surface (dropdowns, tooltips, popovers).
- **Hairline** (`border`): Borders and dividers. Always 1px. Never a colored stripe.
- **Hairline Subtle** (`border-subtle`): Same role, lower contrast. For internal divisions inside an already-bordered surface.
- **Paper White** (`text-primary`): Primary text. Optical contrast against `Ledger Navy`.
- **Mist** (`text-secondary`): Secondary text — captions, helper copy, table headers.
- **Fog** (`text-muted`): Muted text — placeholders, disabled labels, decorative metadata.

### Neutral (Light Theme, Default)

The light theme inverts the surface roles but keeps the *sidebar always navy* — a deliberate choice. The product chrome stays calm regardless of theme, while the data canvas adapts.

- **Page** (`bg`): Light theme page background.
- **Surface White** (`surface`): Cards and panels.
- **Surface Cool** (`surface-raised`): Raised surfaces and hovered rows.
- **Surface Pearl** (`surface-overlay`): Overlays.
- **Hairline Light** (`border`) / **Hairline Subtle Light** (`border-subtle`): Borders.
- Text ramp: **Ledger Navy** (`text-primary`) → **Slate** (`text-secondary`) → **Stone** (`text-muted`).
- The light tier re-derives `accent` (and `accent-hover`) darker for AA contrast on white; the values are in `globals.css`.

### Status

Every status color carries a `-dim` low-alpha sibling for backgrounds (banners, badges) and, where actionable, a `-hover` and a `-text` companion for solid buttons.

- **Overdue Coral** (`danger`): Errors, overdrafts, pending-past-due. Solid destructive buttons use it as a fill with `danger-hover` and `danger-text` (Ledger Navy dark / white light).
- **Settled Green** (`success`): Successful operations, settled status, positive forecasts.
- **Reference Blue** (`info`): Informational tone, neutral notices, link emphasis when context is non-action.
- **Warning Amber** (`warning`): Caution states that are not yet errors — partial-success notices, "review needed" banners, the warning button. Hover `warning-hover`, fill text `warning-text` (Ledger Navy dark / white light), tint `warning-dim` (16% dark / 10% light). This is a *full theme token*; it replaced the old raw-`amber-500` exception that *The No Off-Token Rule* used to carve out.

### Data Visualization

The categorical chart palette is an 8-hue scale (`chart-1..8`) with light and dark variants defined in `globals.css`, so a theme switch cascades through every chart automatically. Its hues are evenly spaced around the wheel and **deliberately disjoint from the status and accent tokens** (TBD-429): a spending category painted in the over-budget red, the settled green, the warning amber or the brass accent would read as a status it does not have (*status-is-data*). Green and red keep their meaning for money direction and state; categories get their own set. *The One Brass Rule* governs chrome (primary CTAs, the active sidebar/list item, the focus ring) and the palette has no brass slot, so it needs no carve-out. Status states in charts use the `chartColor.*` semantic tokens (`chartColor.over` = `danger`), never a positional chart-N index.

- **chart-1** = Raspberry, **chart-2** = Leaf, **chart-3** = Orchid, **chart-4** = Teal, **chart-5** = Mustard, **chart-6** = Cerulean, **chart-7** = Terracotta, **chart-8** = Indigo. The slot order maximises the separation of adjacent slots: charts with few series use slots 1..N, and the stacked-bar fold uses 1..7 plus "Other".
- **The palette invariant**, in both themes: every slot is >= 3:1 against `surface`; every pair, including "Other" (`border-strong`), is >= 5 CIEDE2000 apart under normal vision and simulated protan, deutan and tritan dichromacy under both the Viénot 1999 and Brettel 1997 models; every slot is >= 12 CIEDE2000 from `success`, `danger`, `warning` and `accent`; a slot's light and dark variants stay within 20° of OKLCH hue. `frontend/tests/lib/chart-palette-invariant.test.ts` measures the tokens in `globals.css` and enforces it, so a palette edit that breaks any of these fails the suite.

### Overlay Chrome

- **Scrim** (`scrim`, Night Navy at 55% on dark / Ledger Navy at 20% on light): The semi-opaque backdrop painted under the product tour overlay and the admin and activity overlays. Use `bg-scrim`; it theme-switches so the page stays legible beneath.
- **Modal Scrim** (`modal-scrim`, pure black at 40%; `modal-scrim-strong`, pure black at 50%): The backdrop of the data-entry and forecast modals (budgets, import reconcile, forecast suggest and refine, rate-limit overrides). Same pure black in *both* themes, so a modal dims the page identically whether the user is in dark or light; unlike `scrim`, it does not theme-switch. Use `bg-modal-scrim` or `bg-modal-scrim-strong`. The two strengths coexist on purpose and are not to be unified.

### Named Rules

**The One Brass Rule.** The accent appears at most twice on any screen, and ideally once. Its rarity is the point. If you find yourself reaching for `bg-accent` on a third surface in the same view, the answer is restraint, not a fourth.

**The Sidebar-Always-Navy Rule.** The product chrome (sidebar) stays the brand's deepest navy in both themes. Light theme adapts the data canvas, not the navigation frame. This carries the brand identity across themes without requiring a separate "brand mode."

**The No Off-Token Rule.** Status, accent, danger, success, info, warning, surface, border — every color used in the app must come from the theme tokens in `globals.css`. Raw Tailwind palette colors (`amber-500`, `slate-700`, `gray-*`) and the raw `bg-white` / `bg-black` utilities are forbidden. The former `btnWarning`/`amber-500` violation was retired when the `warning` token family landed; the one surviving exception is the QR quiet-zone frame below. `frontend/scripts/check-design-tokens.sh` enforces this at CI time.

**The Brand-Surface Lock Rule.** A small set of surfaces — the landing hero, the OG/social image, the email header, the OS app icon — must hold one navy/brass identity in *every* theme and every rendering context (server-side image generator, email client, OS chrome). These deliberately bypass the theme tokens, because theme is not a meaningful concept in a screenshot or an email. Their literals live in `frontend/lib/brand.ts` (`BRAND_INK`, `BRAND_BRASS`, …), allow-listed in the token check. Brand surfaces never theme-switch; app surfaces always do. Do not add hex literals anywhere else — bring them to `brand.ts`.

**The QR Quiet-Zone Exception.** The one `bg-white` in the app is the frame behind the MFA setup QR code (`app/settings/security/page.tsx`): a scannable code needs a white quiet zone in either theme, so the frame cannot follow `surface`. It is the only site the token check lets through, via an inline `tokens-allow: bg-white` marker on that one line. The marker exempts that class on that line and nothing else: another `bg-white` or `bg-black` anywhere else in the file, another raw white/black class on the same line, or any other rule on that line still fails the check. Do not reuse the marker for a new surface; bring the surface to a theme token instead.

## 3. Typography

**Display Font:** Fraunces (with Georgia, serif fallback). A flared, opsz-aware editorial serif. Used sparingly — page titles, hero copy, the occasional emphatic number.

**Body Font:** Outfit (with system-ui, sans-serif fallback). A modern geometric sans with comfortable open apertures at body size. The default for everything that isn't Display.

**Character:** The pairing reads as a thoughtful financial publication: an editorial serif handles names and headlines; a clean sans handles numbers, statuses, and labels. Together they earn the "ledger" frame without going antique.

### Hierarchy

- **Display 2xl** (`Fraunces 500`, `1.5rem` / `font-display text-2xl`): Page titles. Used once per route. Carries the editorial signal.
- **Display lg–xl** (`Fraunces 500`, `1.125rem`–`1.25rem`): Section headers when a page has narrative weight (landing, settings overview).
- **Body Default** (`Outfit 400`, `0.875rem` / `text-sm`): The workhorse. Tables, forms, controls, descriptions. **220+ occurrences** in the codebase make this the system's true voice.
- **Body Compact** (`Outfit 400`, `0.75rem` / `text-xs`): Helpers, metadata, table sub-rows, badge text. Common (168+ occurrences).
- **Label** (`Outfit 600`, `0.75rem` uppercase, `letter-spacing 0.08em`): Form field labels and card titles. The uppercase + tracking treatment is the system's "this is a category, not content" signal.

### Named Rules

**The Display-Is-A-Deposit Rule.** Fraunces is reserved for page titles and one or two emphasis moments per route. It is a deposit you can spend once or twice; spending it three times over-counts and looks decorative. If a heading isn't earning the serif, it should be a Body or Label class.

**The Number Voice Rule.** Currency, dates, and decimal amounts always use Body (Outfit) — never Display. Numbers in a serif read as branding; in a clean sans they read as data. This is a planning tool; the data wins.

**The Body-Is-Sm Rule.** The default body size is `text-sm` (14px), not `text-base`. Tables and dense data benefit from the tighter scale; long-form content is rare in this product. Don't bump everything up to `text-base` reflexively.

## 4. Elevation

The system is **flat by default with tonal depth**. Hierarchy comes from layering surface variants (`bg` → `surface` → `surface-raised` → `surface-overlay`), not from `box-shadow`. The light theme mirrors this with white → cool → pearl gradations.

Shadows exist in the system but are reserved for **state**: a dropdown opening, a modal lifting, a tooltip detaching from its trigger, the product-tour card floating over the page. A card at rest has zero shadow. In total, the codebase uses a small, fixed set of shadow utilities — and that number should not grow.

### Shadow Vocabulary (state only)

- **Dropdown / Popover** (`shadow-lg`): Floating menus that detach from a surface. Default for `<Menu>` and `<Combobox>` portals.
- **Modal** (`shadow-xl` or `shadow-2xl`): Modal dialogs only. Always paired with a backdrop overlay (`bg-scrim`, or `bg-modal-scrim` / `bg-modal-scrim-strong` for the always-black modal backdrops).
- **Toast / Notification** (`shadow-sm`): Lightweight floating notifications.
- **Tour Card** (`shadow-card`, a named theme token backed by `--theme-card-shadow`; values in `globals.css`): The floating product-tour card. The only shadow that theme-switches, because it must stay legible over both a dark and a light page.

### Named Rules

**The Tonal Depth Rule.** Depth comes from `surface` / `surface-raised` / `surface-overlay`. Reach for a darker or lighter surface variant before reaching for a shadow. If the relationship between two elements can be expressed by their surface tone, that's the answer.

**The State-Only Shadow Rule.** Shadows mark transient state (a popover opened, a modal lifted, a tour card floating, a row being dragged). They do not mark permanent hierarchy. A card with `shadow-md` at rest is wrong; the same card with no shadow at rest and `shadow-lg` while being dragged is correct.

## 5. Components

The component primitives live in `frontend/lib/styles.ts` as exported Tailwind utility strings (`btnPrimary`, `btnSecondary`, `card`, `input`, `label`, `badge*`, `stickyBar`, …). They're imported and composed at the use site rather than wrapped as React components, which keeps each call site visible and explicit.

### Buttons

- **Shape:** `rounded-md` (8px radius). Full-width on mobile, content-width on desktop.
- **Primary** (`btnPrimary`): Brass Tally (`accent`) background, `accent-text` text, `text-sm font-medium`, padding `8px 16px`. Hover shifts to Aged Brass (`accent-hover`). Disabled = 50% opacity. Carries a baked-in `min-h-[44px]` touch-target floor; callers that want it collapsed on larger viewports add `sm:min-h-0`. The primary action on any view; one per primary region.
- **Secondary** (`btnSecondary`): `surface` background, `border-strong` border, Paper White (`text-primary`) text, same shape and padding as primary. Hover lightens the background to Raised Navy (`surface-raised`). The cancel/escape pair to a primary.
- **Danger (solid)** (`btnDangerSolid`): Overdue Coral (`danger`) fill, `danger-text` label, hover to `danger-hover`, disabled 50% opacity. The committed destructive action inside a confirm dialog ("Delete account"). Distinct from `btnDanger`, which is the quiet inline-text destructive affordance.
- **Warning** (`btnWarning`): Warning Amber (`warning`) fill, `warning-text` label, hover to `warning-hover`. Now fully token-driven (it previously used raw `amber-500`); no longer an exception to *The No Off-Token Rule*.
- **Link / Ghost** (`btnLink`, `btnDanger`): Text-only treatments at `text-xs` (`btnLink` → brass on hover, `btnDanger` → coral on hover), used for inline actions in dense layouts (table rows, footer affordances).
- **Hit-target rule:** `btnPrimary` bakes in `min-h-[44px]`. Apply the same floor to any other button that is the primary affordance and whose parent is touch-likely.

### Cards

- **Shape:** `rounded-lg` (12px radius). Larger radius than buttons; cards are containers, buttons are actions.
- **Background:** `surface` (Ledger Navy on dark, white on light).
- **Border:** `border` (Hairline on dark, Hairline Light on light). 1px, always full perimeter. Never a colored side-stripe.
- **Header:** `cardHeader` — `border-b` plus internal padding `px-6 py-4`.
- **Title:** `cardTitle` — uppercase, `text-xs`, `tracking-wider`, Fog (`text-muted`). The system's signal that "this is a metadata label, the content below is the value."
- **Shadow:** None at rest. See *The State-Only Shadow Rule.*

### Inputs

- **Shape:** `rounded-md` (8px), full-width.
- **Background:** Raised Navy (`surface-raised`) — one step lighter than the card it sits in. Inputs feel slightly inset.
- **Border:** Hairline at rest. On focus, the border shifts to Brass Tally (`accent`) and a 30%-alpha brass ring appears (`focus-visible:ring-2 focus-visible:ring-accent/30`). The accent doubles as the focus indicator.
- **Placeholder:** Fog (`text-text-muted`).
- **Label:** Always paired. Uppercase `Outfit 600`, `text-xs`, `tracking-[0.08em]`, color Fog. Sits 6px above the input (`mb-1.5`).

### Badges & Status Banners

Badges are the inline status chips; banners are the full-width block messages. Both pair a tint background with the matching status text color, and both must carry a label or icon — never color alone. Each status ink clears 4.5:1 on its own tint composited over `surface`, `surface-raised` and `bg`, in both themes; `frontend/tests/lib/status-contrast-invariant.test.ts` derives those pairs from `lib/styles.ts` and fails otherwise. A new status tint goes through a primitive: a static ad-hoc `bg-<status>/N` at 30% or less is banned by the same test.

- **Badges** (`badgeBase` + variant): `inline-flex`, `gap-1`, `rounded` (4px), padding `2px 8px`, `text-xs font-medium`. Variants are a tint-plus-text pair: `badgeSuccess` (Settled Green on green-dim), `badgeWarning` (Warning Amber on amber-dim), `badgeError` (Overdue Coral on coral-dim), `badgeInfo` (Reference Blue on blue-dim), `badgeNeutral` (Mist on Raised Navy). Used for row-level status (Pago/Aberto, settled/pending, planned/actual).
- **Error banner** (`error`): Background = Overdue Coral low-alpha tint (`bg-danger-dim`; 12% dark, 6% light), text = Overdue Coral, `rounded-md`, padding `px-4 py-3`, `text-sm`.
- **Success banner** (`success`): Background = Settled Green low-alpha tint (`bg-success-dim`; 12% dark, 6% light), text = Settled Green, otherwise identical shape to Error.
- **Info / Trial banner:** Reference Blue or Brass Tally on a dim tint, depending on tone (advisory vs urgent).

### Sticky Action Bar

- **`stickyBar`:** `sticky top-0 z-20`, full-bleed via negative margins (`-mx-4 sm:-mx-8`), Raised Navy background, `border-b` Hairline, padding `px-4 sm:px-8`. The pinned header/toolbar that holds page-level actions and batch-selection controls while a long table scrolls beneath it. Sits at the `sticky` rung of the z-scale, below dropdowns and modals.

### Navigation (Sidebar)

- **Background:** Sidebar Navy (`sidebar-bg`, themed but navy in both tiers) — the deepest navy in the system, even in light theme. The chrome carries the brand.
- **Item rest:** Sidebar Text (`sidebar-text`), no background. Disabled/secondary glyphs use Sidebar Muted (`sidebar-muted`).
- **Item hover:** Sidebar Hover (`sidebar-hover`, Brass Tally 6%-alpha background), text shifts to Sidebar Text Bright (`sidebar-text-bright`).
- **Item active:** Sidebar Active Background (`sidebar-active-bg`, Brass Tally 12%-alpha), text = Brass Tally (`sidebar-active-text`). The accent indicates the user's current location.
- **Divider / frame:** Sidebar Border (`sidebar-border`, Brass Tally 8%-alpha) for the few hairlines inside the navy chrome.
- **Icon style:** Heroicons outline, 18×18, stroke-width 1.5. Inherits `currentColor` from the active state, so the active item's icon goes brass alongside its label.

### Switch

- **Component:** `components/ui/Switch.tsx`, the only `role="switch"` in the app (`tests/convention/switch-primitive.test.ts` fails on a hand-rolled copy). For a binary setting that applies as soon as it changes, or a draft toggle saved by a page-level button.
- **Shape:** a 24px track (`h-6 w-11`) inside a 44px button (`h-11 w-11`), so the touch target meets the floor without a larger visual.
- **Colour:** track `success` on, `border-strong` off; knob `surface`; no shadow at rest. Every pair is at least 3.30:1 in both themes (WCAG 1.4.11). ⚠ Measured on `surface` **only**: `border-strong` is 2.89:1 on `surface-raised` (dark) and 2.96:1 on `bg` (light). Do not place a Switch on either.
- **State in text:** "Enabled" / "Disabled" beside the control (below it in a narrow column), hidden from assistive technology because `aria-checked` already announces it.
- **Name:** the object ("Budgets", "Automatically close billing period"), never the action and never state-dependent. A name that flips ("Disable Budgets") reads as a different control and states the value twice.
- **Locked vs saving:** a locked setting is `disabled`. A save in flight is `pending` (`aria-disabled`): the switch keeps keyboard focus and ignores clicks. A card that tracks several independent saves at once (one per field or per tool) keeps its in-flight set in state, so one save finishing never clears another's pending state, and adds a synchronous ref guard in its handler; a card with a single save needs neither unless it applies an optimistic value and rolls back to a captured `prev`.
- **Locks discovered late:** `disabled` is for a lock known before render. A lock learned only from a write response (Planning tools' "set by your administrator") leaves the switch enabled, so a retry re-sends, and is announced through `describedBy`.
- **Focus:** none of its own; it inherits the global baseline.

### Page Title

- `pageTitle` — `font-display text-2xl text-text-primary mb-8`. The single editorial moment per page. One per route; never two.

### Named Rules

**The Composed-Utility Rule.** Component primitives are exported strings in `lib/styles.ts`. New primitives go there; ad-hoc Tailwind classes that duplicate an existing primitive are wrong. If you find yourself writing `rounded-md bg-accent px-4 py-2 text-sm font-medium text-accent-text`, you are reinventing `btnPrimary`. The line between the two: a primitive whose invariants are ARIA role/state/name is a component (`components/ui/Switch.tsx`); a primitive that is only visual stays a `styles.ts` string.

**The Pressable-Surfaces Rule.** The visible focus state is supplied **globally**: the `:focus-visible` baseline in `app/globals.css` (`@layer base`) paints a 2px Brass Tally outline at a 2px offset on every focusable element. A bare `<button>`, `<a>`, `<input>` or `<select>` is compliant **as written** — do not add a focus class to a new call site. Default browser focus rings are forbidden and are now structurally impossible.

Removing that indicator (`outline-none`, `outline-hidden`) is allowed only where something else supplies a Brass Tally replacement of at least equal contrast. The sanctioned deviations are `focusInset` in `lib/styles.ts`, for a wrapper whose outset outline would be clipped by an `overflow-hidden` ancestor, and a `focus-within:` ring on a composite control whose real focus target is an inner input. A bare `outline-none` is a build failure (`tests/convention/focus-baseline.test.ts`).

⚠ The app chrome carries `data-chrome="navy"`, which re-points `--color-focus` to the always-bright brass. The chrome is navy in both themes, so the light theme's darkened accent would put a focused active nav item at 2.70:1 against its own tint — below WCAG 1.4.11's 3:1. This is compliance, not preference.

**The Notice Register.** A widget states a fact its chart cannot draw through one shared notice surface, never a per-feature treatment. **Notice severity is a property of the *(condition, widget)* pair, never of the condition alone.** A notice is **loud** when a number the widget renders was computed from an incomplete set — the reader would act on a figure that is wrong, not merely partial. It is **quiet** when every rendered value is itself correct and only the set is short. The same condition takes both tones: row truncation is quiet on a KPI, line, area or sparkline, and on a **single-dimension** bar or stacked bar, where each mark is its own complete group; it is loud on a pie or a table, where a displayed "total" sums only what came back, and on a **two-dimension** bar or stacked bar, where a returned row is a (primary, secondary) pair so every bar height is itself a partial sum. **The pair, not the widget type:** one component can take both tones depending on how it was configured. **A condition that affects every widget identically is a page notice, never a widget notice.** Scope decides placement; the pair decides tone. Tone is never colour alone — the glyph shape and the sentence both change with it, and the sentence changes again with whether the widget can withhold the bad number (a pie hides its total; a bar cannot hide its bars). **The sentence must also name which end was dropped, and that end is REPORTED, never inferred.** "Truncated" is not one fact: a ranking drops its lowest-ranked tail, a reversed ranking drops the highest, a chronological order drops the oldest or the newest depending on its direction. Telling a reader the newest data was cut when the oldest was is worse than saying nothing. **When the server reports no end, the notice names none** — ordering by a name is alphabetical and has no reader-facing end, so the honest sentence is unqualified. A default that picks an end to look confident is the defect this rule exists to prevent. **A drop the client makes is its own notice, never worded as truncation.** A two-dimension bar draws only its first N primaries although the server returned them all, so the notice says how many are not drawn. Here the client did the cut, so it names the end first-hand, and still names none for an order by name. It is quiet while every drawn value is complete, and loud once a drawn value sums across the cut. When the server truncated as well, both notices show and the client's one is qualified, because it ranked only what came back.

## 6. Do's and Don'ts

### Do

- **Do** use theme tokens (`bg-surface`, `text-text-primary`, `border-border`, `bg-warning`, etc.) for every color in the app; raw Tailwind palette utilities (`bg-amber-500`, `text-slate-700`) are forbidden and CI-enforced by `check-design-tokens.sh`.
- **Do** lead with Body (Outfit) for any UI element that displays a number, date, or status. Numbers wear sans, not serif.
- **Do** reserve Brass Tally for primary CTAs, focus states, and the active sidebar item. One brass moment per region; two at most.
- **Do** prefer surface-tone changes over shadows for elevation at rest. Reach for `bg-surface-raised` before `shadow-md`.
- **Do** import primitives from `lib/styles.ts` (`btnPrimary`, `btnSecondary`, `btnDangerSolid`, `card`, `input`, `label`, `badge*`, `stickyBar`). New primitives are added to that file, not reinvented inline.
- **Do** build chart series from `chart-1…chart-8` so palettes follow theme switches; reserve the danger/coral semantic token (`chartColor.over`) for the over-budget state — not a positional chart-N index.
- **Do** include `min-h-[44px]` on any pressable affordance whose parent is touch-likely (forms, dialogs, primary CTAs in mobile views). `btnPrimary` already bakes this in.
- **Do** keep the sidebar navy in both themes. The product chrome carries the brand; only the data canvas adapts.
- **Do** route brand-surface literals (landing hero, OG image, email, app icon) through `lib/brand.ts`; those surfaces must not theme-switch.
- **Do** pair color-coded status with a label, icon, or shape — never color alone. Required for the WCAG 2.2 AA commitment in docs/product/PRODUCT.md.

### Don't

- **Don't** look like a bank app. No heavy navy-and-white corporate chrome on the data surfaces, no paternalistic "Dear Customer" copy, no big circular avatar greeting on the dashboard. The Better Decision is a planning tool that happens to handle money. (Carries forward from docs/product/PRODUCT.md anti-references.)
- **Don't** look like a spreadsheet skin. Hierarchy comes from typography, color, spacing, and grouping — not gridlines and uniform rows. If a screen reads like Google Sheets in a wrapper, redesign before shipping. (Carries forward from docs/product/PRODUCT.md anti-references.)
- **Don't** use `border-left` or `border-right` greater than 1px as a colored accent stripe on cards, alerts, or list items. Use full borders, background tints, or leading numbers/icons.
- **Don't** wrap text in a gradient (`background-clip: text` with a gradient). Use a single solid color. Emphasis through weight or scale.
- **Don't** put `box-shadow` on a card at rest. Shadows are state, not decoration.
- **Don't** use Fraunces for numbers, currency, or status text. Fraunces is for titles and selective emphasis only.
- **Don't** introduce a new accent. The system has one. If a screen seems to call for a second, the answer is contrast through neutrals, not a second hue. (Warning Amber, coral, green, and blue are *status* tokens, not decorative accents.)
- **Don't** use raw Tailwind palette colors (`amber-500`, `slate-700`, `gray-200`) or the raw `bg-white` / `bg-black` utilities. The old `btnWarning` carve-out is closed; the one surviving exception is the QR quiet-zone frame (The QR Quiet-Zone Exception).
- **Don't** theme-switch a brand surface. Brand surfaces stay locked navy/brass; chart series are data, and their palette (disjoint from status and accent) is documented in the Data Visualization section.
- **Don't** rely on color alone to convey state. Pair every color with text, icon, or shape — required for AA compliance.
- **Don't** put a shadow on the sidebar to "separate" it from the content. The dark navy already does that work.
