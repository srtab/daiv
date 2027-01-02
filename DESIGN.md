---
version: alpha
name: DAIV
description: Dark-only, server-rendered UI for an autonomous coding agent. Violet marks who; teal marks what you can do.
colors:
  ground: "#0D1117"
  surface-1: "#10151D"
  surface-2: "#161C26"
  surface-3: "#1E2733"
  border: "#232B36"
  text: "#E6EDF3"
  text-strong: "#FFFFFF"
  text-muted: "#9AA4B0"
  text-faint: "#878F9C"
  brand: "#8B5CF6"
  brand-bright: "#A78BFA"
  accent: "#2DD4BF"
  accent-bright: "#5FE6D4"
  accent-ink: "#04211D"
  primary: "{colors.accent}"
  focus: "{colors.accent-bright}"
  status-clear: "#3FB950"
  status-found: "#D6A036"
  status-attn: "#38BDF8"
  status-fail: "#F8564E"
  series-1: "#60A5FA"
  series-2: "#F472B6"
  series-3: "#FB923C"
  series-4: "#C4B5FD"
  series-5: "#FDE047"
typography:
  body:
    fontFamily: Geist
    fontSize: 14px
    fontWeight: 400
    lineHeight: 1.5
  body-sm:
    fontFamily: Geist
    fontSize: 13px
    fontWeight: 400
    lineHeight: 1.5
  caption:
    fontFamily: Geist
    fontSize: 11px
    fontWeight: 400
    lineHeight: 1.375
  heading-page:
    fontFamily: Geist
    fontSize: 24px
    fontWeight: 700
    letterSpacing: -0.025em
  heading-section:
    fontFamily: Geist
    fontSize: 15px
    fontWeight: 600
    letterSpacing: -0.025em
  wordmark:
    fontFamily: Geist
    fontSize: 17px
    fontWeight: 700
    letterSpacing: -0.025em
  action:
    fontFamily: Geist
    fontSize: 14px
    fontWeight: 600
    letterSpacing: -0.025em
  data:
    fontFamily: Geist Mono
    fontSize: 12px
    fontWeight: 400
  label-caps:
    fontFamily: Geist Mono
    fontSize: 11px
    fontWeight: 600
    letterSpacing: 0.14em
  stat:
    fontFamily: Geist Mono
    fontSize: 34px
    fontWeight: 600
    lineHeight: 1
rounded:
  md: 0.375rem
  lg: 0.5rem
  xl: 0.75rem
  2xl: 1rem
  full: 9999px
spacing:
  unit: 0.25rem
  xs: 0.375rem
  sm: 0.5rem
  md: 0.75rem
  lg: 1rem
  xl: 1.5rem
  2xl: 2rem
  page-x: 1rem
components:
  page:
    backgroundColor: "{colors.ground}"
    textColor: "{colors.text}"
    typography: "{typography.body}"
  page-heading:
    backgroundColor: "{colors.ground}"
    textColor: "{colors.text-strong}"
    typography: "{typography.heading-page}"
  daiv-notice-author:
    backgroundColor: "{colors.ground}"
    textColor: "{colors.brand-bright}"
  sidebar-nav-item:
    backgroundColor: "{colors.surface-1}"
    textColor: "{colors.text-muted}"
    typography: "{typography.body}"
    rounded: "{rounded.lg}"
  sidebar-nav-item-hover:
    backgroundColor: "{colors.surface-1}"
    textColor: "{colors.text}"
  sidebar-nav-item-active-rail:
    backgroundColor: "{colors.brand}"
    width: 3px
  sidebar-nav-description:
    backgroundColor: "{colors.surface-1}"
    textColor: "{colors.text-faint}"
    typography: "{typography.caption}"
  brand-mark:
    backgroundColor: "{colors.brand}"
    rounded: "{rounded.md}"
    size: 1.5rem
  brand-wordmark:
    backgroundColor: "{colors.surface-1}"
    textColor: "{colors.text-strong}"
    typography: "{typography.wordmark}"
  button-primary:
    backgroundColor: "{colors.primary}"
    textColor: "{colors.accent-ink}"
    typography: "{typography.action}"
    rounded: "{rounded.xl}"
  button-primary-hover:
    backgroundColor: "{colors.accent-bright}"
    textColor: "{colors.accent-ink}"
  link:
    backgroundColor: "{colors.surface-1}"
    textColor: "{colors.accent}"
  link-hover:
    backgroundColor: "{colors.surface-1}"
    textColor: "{colors.accent-bright}"
  card:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text}"
    rounded: "{rounded.2xl}"
    padding: "{spacing.xl}"
  card-row-hover:
    backgroundColor: "{colors.surface-3}"
    textColor: "{colors.text-strong}"
  card-meta:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text-faint}"
    typography: "{typography.data}"
  card-row-hover-meta:
    backgroundColor: "{colors.surface-3}"
    textColor: "{colors.text-faint}"
    typography: "{typography.data}"
  outcome-label-clear:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.status-clear}"
  outcome-label-found:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.status-found}"
  outcome-label-attn:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.status-attn}"
  outcome-label-fail:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.status-fail}"
  outcome-label-fail-hover:
    backgroundColor: "{colors.surface-3}"
    textColor: "{colors.status-fail}"
  menu:
    backgroundColor: "{colors.surface-2}"
    rounded: "{rounded.xl}"
    padding: "{spacing.unit}"
  menu-item:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text-muted}"
    typography: "{typography.body-sm}"
    rounded: "{rounded.lg}"
  menu-item-hover:
    backgroundColor: "{colors.surface-3}"
    textColor: "{colors.text}"
  menu-item-danger:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.status-fail}"
  menu-item-danger-hover:
    backgroundColor: "{colors.surface-3}"
    textColor: "{colors.status-fail}"
  menu-divider:
    backgroundColor: "{colors.border}"
    height: 1px
  confirm-dialog:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text}"
    rounded: "{rounded.2xl}"
    padding: 1.25rem
  confirm-dialog-title:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text-strong}"
    typography: "{typography.heading-section}"
  confirm-dialog-button-danger:
    backgroundColor: "{colors.status-fail}"
    textColor: "{colors.ground}"
    rounded: "{rounded.lg}"
    height: 2rem
  stat-value:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text-strong}"
    typography: "{typography.stat}"
  section-label:
    backgroundColor: "{colors.surface-1}"
    textColor: "{colors.text-muted}"
    typography: "{typography.label-caps}"
  data-row:
    backgroundColor: "{colors.surface-1}"
    textColor: "{colors.text-muted}"
    typography: "{typography.data}"
  status-chip-clear:
    backgroundColor: "{colors.surface-3}"
    textColor: "{colors.status-clear}"
  status-chip-found:
    backgroundColor: "{colors.surface-3}"
    textColor: "{colors.status-found}"
  status-chip-attn:
    backgroundColor: "{colors.surface-3}"
    textColor: "{colors.status-attn}"
  status-chip-fail:
    backgroundColor: "{colors.surface-3}"
    textColor: "{colors.status-fail}"
  status-chip-neutral:
    backgroundColor: "{colors.surface-3}"
    textColor: "{colors.text-muted}"
  service-account-glyph:
    backgroundColor: "{colors.surface-3}"
    textColor: "{colors.text-muted}"
    rounded: "{rounded.full}"
  sa-repo:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text-strong}"
    typography: "{typography.data}"
  sa-repo-note:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text-faint}"
    typography: "{typography.caption}"
  sa-chip:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text}"
    typography: "{typography.body-sm}"
    rounded: "{rounded.full}"
  sa-chip-tag:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text-faint}"
    typography: "{typography.data}"
  sa-chip-tag-warn:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.status-found}"
    typography: "{typography.data}"
  sa-add:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text-muted}"
    typography: "{typography.body-sm}"
    rounded: "{rounded.full}"
  sa-pop-why:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.status-found}"
    typography: "{typography.caption}"
  sa-pop-foot:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text-faint}"
  chart-series-1:
    backgroundColor: "{colors.series-1}"
  chart-series-2:
    backgroundColor: "{colors.series-2}"
  chart-series-3:
    backgroundColor: "{colors.series-3}"
  chart-series-4:
    backgroundColor: "{colors.series-4}"
  chart-series-5:
    backgroundColor: "{colors.series-5}"
---

# Design System Rules

This document defines the design system for DAIV's UI. Follow these rules when creating or modifying any template, component, or style.

## Overview

The UI is dark-only and server-rendered. Two hues carry meaning: violet `brand` marks *who*
(DAIV, its mark, the active nav rail) and teal `accent` marks *what you can do* — it owns
"clickable". Depth comes from a ramp of surfaces and hairline borders, not shadows. Data —
counts, timestamps, repo tags — is set in Geist Mono, prose in Geist.

The front matter above holds the tokens in Google's [design.md](https://github.com/google-labs-code/design.md)
format, so agents and design tools can read them. `input.css`'s `@theme` owns the values:

- The front matter mirrors its `--color-*` set; `tests/unit_tests/test_design_md.py` fails
  when they drift. Change a value in `input.css` first, then here.
- `make lint-design` runs the official linter (version pinned in the `Makefile`) and fails on
  any error or warning, CI included.
- Every text token clears WCAG AA on every surface (`test_surface_contrast.py`). The linter
  also measures each `components` entry's `textColor` on its `backgroundColor`, so a pairing
  outside that set, like text on a solid status fill, gets an entry.

### Stack

| Layer         | Technology                           | Notes                                          |
|---------------|--------------------------------------|-------------------------------------------------|
| Templates     | Django templates (server-rendered)   | No SPA; all pages extend `base.html`            |
| CSS           | **Tailwind CSS v4** (utility-first)  | Source: `daiv/static_src/css/input.css`          |
| Interactivity | **Alpine.js 3.15** + Alpine UI       | Loaded from CDN; kept minimal                   |
| Icons         | SVG via CSS-mask `{% icon %}` tag    | `daiv/core/static/core/img/icons/`              |
| Build         | Tailwind standalone CLI              | `make tailwind-build` / `make tailwind-watch`   |

There is no separate `tailwind.config.js` — all theme configuration lives inside `input.css` using Tailwind v4's `@theme` block.

## Colors

The UI is **dark-mode only** (no light theme). Every page paints with the **semantic
design-token layer** below.

### Semantic Design Tokens (Tailwind v4 `@theme`)

Declared as `--color-*` / `--font-*` / `--shadow-*` in `input.css`'s `@theme`
block, so utilities generate automatically (`bg-ground`, `text-text-muted`,
`border-border`, `text-status-found`, `font-mono`, `shadow-overlay`, …). The table below
documents the roles.

| Token | Role |
|---|---|
| `ground` | base plane (`bg-ground` on `<body>`) |
| `surface-1` | sidebar + mobile top bar |
| `surface-2` | cards + hero |
| `surface-3` | hover / inset chips |
| `border` | 1px hairline separators |
| `text` / `text-strong` / `text-muted` / `text-faint` | text ramp |
| `brand` / `brand-bright` | violet — WHO/brand & mark only, **never a CTA**; the one exception is a merged merge request's state |
| `accent` / `accent-bright` / `accent-ink` | teal — DO/action; owns "clickable" |
| `primary` | front matter only: names `accent`, the action color, because the design.md spec requires a `primary` |
| `focus` | focus ring — reads the accent token, so the teal ramp moves as one |
| `status-clear` / `status-found` / `status-attn` / `status-fail` | green / amber / cyan / red — each AA-legible on `ground` and every surface; a status color never signals "clickable" |
| `series-1` … `series-5` | categorical chart series (Spend's models, token and cost kinds; Activity's session origins; the Usage tab's bars), hues apart from the status ramp, teal and violet; fills and glyphs only, never text |

Weak-tint status backgrounds = the status token at ~14–16% alpha via
`color-mix(in srgb, <token> 14%, transparent)`; such tints carry no text. Status text sits on a
neutral `surface-3` chip instead (`status-chip-*`: status badges, change pills, cache tags).
A box that carries a tone without a fill takes a tinted edge, the tone mixed into the hairline:
`--edge-fail`, `--edge-found`, `--edge-clear`, `--edge-accent` (focus) and `--edge-strong` (hover),
declared once in `input.css`'s `:root` and used as `border-color: var(--edge-*)` or
`border-(--edge-*)`.

### Outside the tokens

Templates, `input.css` and the JS that builds markup use only the tokens above. Raw Tailwind
palette colours (`text-gray-400`, `bg-emerald-950/80`), white or black alpha (`bg-white/[0.02]`,
`border-white/[0.06]`), arbitrary hex and `rgba()` are not part of the system: each reads
differently on every surface and none is checked for contrast (`text-gray-500` is 3.9:1 on
`ground`). The exceptions:

- the token values themselves in `@theme`, and `shadow-overlay`;
- `.avatar--c0` … `.avatar--c9`, a person's identity gradient;
- e-mail templates, which inline their styles for mail clients.

## Typography

The front matter's `typography` scale names these roles (`body`, `data`, `label-caps`, `stat`, …).

| Token              | Value                                                       |
|--------------------|-------------------------------------------------------------|
| Sans family        | `"Geist"`, ui-sans-serif, system-ui, sans-serif (`font-sans`) — prose, headings, section headers, body |
| Mono family        | `"Geist Mono"`, ui-monospace, SFMono-Regular, monospace (`font-mono`) — all *data*: counts, timestamps, repo tags, uppercase eyebrow/label roles |
| Hosting            | **Self-hosted woff2** at `daiv/static/fonts/geist/` (variable weight `100 900`, `font-display: swap`, latin subset covers ã ç õ é). `@font-face` lives in `input.css`. **No font CDN.** |
| Body text          | `text-[14px]` regular, `text-text` or `text-text-muted`    |
| Small / meta text  | `text-[13px]` or `text-[12px]`, often `font-mono`           |
| Headings           | `font-semibold` or `font-bold`, `text-text` or `text-text-strong` |
| Uppercase labels   | `tracking-[0.14em]` to `tracking-[0.2em]`, `font-semibold`, `font-mono` |
| Tabular figures    | `tabular-nums` wherever digits align or change             |
| Mono ligatures     | **Off.** Geist Mono's ligatures swallow the space before `--` (`daiv --transport` renders as `daiv--transport`). `input.css` sets `font-variant-ligatures: none` on the `font-mono` utility (so `@apply font-mono` carries it) and on `code`, `kbd`, `samp`, `pre`. Set mono with `font-mono`, never a raw `font-family: var(--font-mono)`; `font-feature-settings` does not turn this ligature off in Chromium. |

## Layout

- **Content width — `container_width` tier system.** `base_app.html` exposes a
  `{% block container_width %}` whose allowed values are `max-w-3xl` (narrow),
  `max-w-6xl` (default), `max-w-screen-2xl` (wide), or `max-w-none` (fluid). Pick
  the tier per page; don't hard-code arbitrary widths. The pages under Settings › **You** all take
  `max-w-6xl`, so the title stays put between them; cards that would stretch sit in an inner, left-aligned
  `max-w-3xl`.
- **Horizontal padding**: `px-4`, `sm:px-(--app-content-gutter)` (1.5rem) — the shell's own gutter, which the bottom sheets inset by
- **Responsive breakpoints**: mobile-first; `sm:` (640px), `lg:` (1024px), `xl:` (1280px).
  The app shell itself reflows at **768px** (`md:` — sidebar → sheet + slim top
  bar) and **1024px** (`lg:` — icon rail → full sidebar). `--app-sidebar-width` *is*
  that second tier — 4rem, widened at `lg:` in a `:root` switch to the width the user dragged it
  to (17rem to 32rem, see §App Shell), and back to 4rem there when the user collapses it
  (`:root[data-sidebar="rail"]`) — so the
  sidebar's width lives in one place and everything keyed to it (the `--sheet-inset-*`
  switch, which tracks `md:` rather than `sm:`) follows both tiers for free.
- **Focus & keyboard.** A global `:focus-visible` teal ring
  (`outline: 2px solid var(--color-focus); outline-offset: 2px`) applies to every
  interactive element, form fields included; a component that must draw its own ring (a
  radio hidden inside a `.segmented-nav` label) draws it in `var(--color-focus)`.
  `Esc` closes the topmost drawer/popover. No command palette.
- Grid columns: single on mobile, multi-column at `sm:` and `lg:`

### Spacing Scale

Use Tailwind's default spacing scale (the front matter's `spacing`). Common values:

- **Page padding**: `px-4`, `sm:px-(--app-content-gutter)` (1.5rem) — see §Layout
- **Section gaps**: `gap-6`, `mt-8`
- **Card padding**: `p-6`
- **Component gaps**: `gap-4`, `gap-3`, `gap-2`
- **Inline spacing**: `gap-2`, `gap-1.5`

### Responsive Design

Mobile-first approach. Common patterns:

```html
<!-- Single column on mobile, 2 columns on sm, 3 on lg -->
<div class="grid grid-cols-1 gap-6 sm:grid-cols-2 lg:grid-cols-3">

<!-- Stack on mobile, row on sm -->
<div class="flex flex-col gap-4 sm:flex-row sm:items-center">
```

Breakpoints are viewport-relative, but from `md:` up a page sits next to the shell —
a 64px icon rail, then `--app-sidebar-width` (17rem to 32rem from `lg:`, or 4rem when the
user collapses it) — so the
content area a rule switches on is always narrower than the width the rule names.
Where the switch depends on whether two blocks still fit (a title and its actions, a
list row and its controls), wrap on content instead: see §Page Header.

A `position: fixed` surface has the same problem with no layout to lean on: it measures
the viewport, not the column it belongs to. From `md:` up — the width the sidebar
appears at — bottom sheets (pickers and the composer's own) are therefore inset to the
content column instead, so one never opens across the sidebar. The `--sheet-inset-*`
switch in `input.css` is keyed to `--breakpoint-md` for exactly that reason: move the
sidebar's tier and that switch moves with it.

## Elevation & Depth

**Flat elevation.** Depth is built from the `surface-1 → surface-2 → surface-3` ramp plus
hairline `border-border` — **persistent surfaces carry no box-shadow.** The single
sanctioned shadow (`shadow-overlay`, `0 16px 40px -24px rgba(0,0,0,.85)`) is reserved for
transient overlays (menus / popovers / dialogs).

## Shapes

| Element         | Radius          |
|-----------------|-----------------|
| Cards           | `rounded-2xl`   |
| Buttons/inputs  | `rounded-xl`    |
| Small controls  | `rounded-lg`    |
| Badges/pills    | `rounded-full`  |

## Components

All components are Django templates. Reusable partials are **underscore-prefixed** (`_component.html`).

### Buttons

Defined as Tailwind `@layer components` classes in `input.css`:

```html
<!-- Primary: teal accent, accent-ink text. One per view. -->
<button class="btn-accent">Save</button>

<!-- Secondary (surface-2, muted text) -->
<button class="btn-secondary">Cancel</button>

<!-- Secondary as tall as a filter control (42px), for toolbars -->
<a class="btn-surface">Export</a>

<!-- Danger (solid status-fail, ground text) and its outline -->
<button class="btn-danger">Delete</button>
<button class="btn-danger-outline">Revoke</button>

<!-- Compact: add btn-sm to any of them -->
<button class="btn-secondary btn-sm">Test</button>
```

All buttons share `rounded-xl px-5 py-2.5 text-[15px]`, a `--motion-fast` transition and `active:scale-[0.98]`;
`btn-sm` makes them `rounded-lg px-3 py-1.5 text-[13px]`. Every one has a 1px border, transparent on the
filled ones, so buttons side by side are the same height. Smaller pieces: `btn-icon` (an icon
button), `btn-ghost-dashed` (an add-row action) and `.link` for an inline link.

### Cards

A static card is `.panel` (`rounded-2xl border-border bg-surface-2 p-6`); a card that is
itself a link adds `.panel--link`, which fills it `surface-3` on hover:

```html
<div class="panel">…</div>
<a href="…" class="panel panel--link">…</a>
```

Inside a card, rows and inset chips sit on `surface-3`, wells (code, inputs, scroll lists) on
`ground`, and dividers are `border-border`. A card of rows is a `.panel-list`, the same shell
without padding (add `divide-y divide-border` for ruled rows).

### Workspace card

The new-chat page's setup card, also the schedule page's (`core/_workspace_card.html`, filled by
`chat/_workspace_card.html` and `schedules/_workspace_card.html`; classes `.workspace-card*` in `input.css`):
a titled card holding the repository list (`codebase/_repo_picker.html`, `variant="card"`) and, below a
divider, an **Environment** field (`sandbox_envs/_env_picker.html`, `variant="field"`). The new-chat card
opens with a **Mode** field above the list: a `.segmented-nav` of **Chat** and **Hand off** radios, then a
`.workspace-card__help` line saying what the mode does. The mode sets the list's cap, shown in the hint
("up to N repositories"), and whether order means anything: Chat takes up to the site's shared-session
limit, each repository once, with a **Main** tag; Hand off takes up to the site's hand-off limit, 20 by
default, and drops the tag. Switching never trims the list: a mode the list doesn't fit is disabled, its
radio's title says why, and in the other mode the help line, in the `--warn` colour, says what to remove. At the cap, a `.workspace-card__note` under **Add repository**
says so. The send button shows a bolt while Send hands off. It is static markup
in the hero, not inserted by Alpine, so HTMX processes the pickers at load. It carries no shadow, opacity or
transform, so the popovers it hosts are not trapped in a stacking context. On phones a row's branch button
wraps under the repository name.

### Public homepage

`dashboard/homepage.html` is on the tokens, through its own `landing-*` classes in `input.css`.
What is particular to it:

- **Display sizes.** The hero `<h1>` (`.landing-display`, 36px, 60px from `sm:`) and the section
  `<h2>`s (`.landing-heading`, 30px, 36px from `sm:`) sit above `heading-page`. No other page uses them.
- **Static cards.** `.landing-card` and the Why points are not links, so they carry no hover state;
  only the comparison cards, `.landing-card--link`, do.
- **Comparison pages.** `/compare/<slug>/` (`dashboard/comparison.html`) shares the homepage's nav and
  footer partials. Its side-by-side rows (`.landing-compare*`) come from `dashboard/comparisons.py`,
  where every cell names the public docs it was taken from.
- **Flow diagram.** "How it works" is inline SVG (`.landing-flow*`), painted with the color tokens:
  a wide drawing from `lg:` and a tall one below it, since SVG text scales with the drawing. DAIV's
  steps carry the violet `brand` stroke, yours stay neutral. Screen readers get the `sr-only` list
  beside it.
- **FAQ.** `<details>` rows (`.landing-faq*`), no Alpine. The questions and answers live in
  `dashboard/landing.py`, which the `FAQPage` JSON-LD repeats.
- **Actions.** `.landing-button--primary` is the teal `accent`, as `.btn-accent` is in the app.
- **Inline links.** `.landing-inline-link`, the links in FAQ answers and in blog prose (`.landing-prose`)
  share one rule and stay underlined at rest: teal on `text-muted` is under 3:1, so colour alone can't mark
  a link inside a sentence.
- **Landmarks.** Every public page extends `dashboard/landing_base.html`, which holds the nav, the
  `<main id="main-content">` and the footer; pages fill its `landing_head` and `main` blocks. The nav opens
  with a `.skip-link` to `#main-content`, shown only on focus, in the sign-in chip's style,
  and sits in the sticky `<header class="landing-header">`.
- **Search basics.** Every page in the sitemap has one `<title>` and one `<h1>`, a meta description of
  at most 130 characters (search snippets are cut near there), a canonical and `og:url` equal to its
  sitemap URL, `og:title`, `og:description`, `og:image`, `twitter:card` and JSON-LD. Every `<img>` has
  `width`, `height` and `alt`, and no two pages share a title or a description.
  `tests/unit_tests/daiv/test_urls.py` checks them.
- **Demo video.** It is silent, so it has no captions track: an `sr-only` list of what happens, linked
  with `aria-describedby`, stands in for them, as the flow diagram's list does.
- **Logo.** The nav keeps `accounts/img/logo.svg`, as the sign-in pages do: the violet tile with the white D
  (`daiv-mark` icon) that the app shell's `brand-mark` draws, beside the wordmark.

### Guide fold

Reference material beside live data, e.g. Home's Ways to use DAIV (`dashboard/_ways_to_use.html`):
a `<details>` with `.guide` — unfilled, a dashed border — so it never reads as a data card. Its
summary holds the title, a one-line hint while folded, and Show/Hide; a `<summary>` is a button,
so the section's `<h2>` sits outside it, `sr-only`. The open state is per
browser (`localStorage` key `daiv.home.ways`), applied by an inline script right after the element
so a folded guide never paints open.

Until a person starts a run, and while nothing needs them, Home puts the guide above Needs you, with **Right here** as its
first column. The order is the document's, not CSS's, so a screen reader and a phone get it too.

### Empty State

Centered card for "nothing here yet" and "can't show this" states, on every list; classes in
`input.css`:

```html
<div class="empty-state">
    <div class="empty-state__icon">{% icon "bolt" "h-6 w-6 text-text-muted" %}</div>
    <h2 class="empty-state__title">...</h2>
    <p class="empty-state__body">...</p>
    <!-- optional: <a class="btn-accent mt-5 ..."> call to action -->
</div>
```

`empty-state--compact` is the shorter one inside a page section or for "no match"; a failure's
icon takes `empty-state__icon--fail`. Where an empty section isn't what the reader came for, as Needs you on a
first visit to Home, `.empty-line` says it in one 13px `text-muted` line on `surface-2`, with no icon or title. The signed-out pages use the same `__icon`, `__title` and
`__body` without the card.

### Confirm Dialog

A small yes/no question before a destructive action, on the native `<dialog>` opened with
`showModal()`, which gives the focus trap, `Esc` and the inert page for free. Classes are in
`input.css`. A dialog whose action is a plain POST includes `core/_confirm_dialog.html`; one
that runs a script follows the session page's Archive (`sessions/_session_topbar.html`):

```html
<dialog id="…" class="confirm-dialog" aria-labelledby="…-title" aria-describedby="…-body">
    <h2 id="…-title" class="confirm-dialog__title">…</h2>
    <p id="…-body" class="confirm-dialog__body">…</p>
    <form method="dialog" class="confirm-dialog__actions">
        <button type="submit" class="confirm-dialog__button" autofocus>Cancel</button>
        <button type="button" class="confirm-dialog__button confirm-dialog__button--danger">…</button>
    </form>
</dialog>
```

Cancel takes the initial focus, so `Enter` never confirms by accident. The dialog and its backdrop
fade in (see [Motion](#motion)).

A delete includes `core/_delete_dialog.html`, the same dialog asking "Delete *name*?";
`skills/_delete_dialog.html` is an example.

### Page Header

Every page title with actions at its top right is a `.page-header` holding exactly two
children: the title block, which must carry `.page-header__title` (that class is what
holds it open), and the action — a single control, or a `.page-header__actions` cluster
when there is more than one:

```html
<div class="page-header">
    <div class="page-header__title">
        <h1 class="text-2xl font-bold tracking-tight text-text-strong">Skills</h1>
        <p class="page-lede">Description.</p>
    </div>
    <a href="…" class="btn-accent">Upload skill</a>
</div>
```

The title block takes whatever the actions leave and wraps its own text; the actions
drop to a line of their own once it would go below `16rem`. **Never add a breakpoint
for this**: a viewport breakpoint can't see the shell beside it — the sidebar is a
64px rail from `md:` and 17rem to 32rem from `lg:`, so the content area a `sm:`/`lg:` rule
switches on is never the width the rule names. The same wrap — grow the
details, floor them, let the controls fall below — is how list rows with trailing
controls stack (`mcp_connectors/_server_row.html`), and it adapts per row when the
controls are conditional. Below `sm` that row also drops its fixed column widths: the name
takes the first line and the owner, tools and status strip shrinks beside the menu on the
second. A viewport switch is safe there because no sidebar is on screen below `md:`, so the
width `sm` names is the content's, less the gutters.

### Segmented Nav

Links to a page's views, each its own URL: a skill page's tabs, the Insights views and periods, the
Memory page's Repositories and Settings, the Plugins page's Installed and Marketplaces and the
Sandbox environments page's Environments and Settings (all three for admins only), the Users page's
Users and Sign-in, and a list's always-set filter choice of four options or fewer (Mine/Everyone,
Memory's status, the Users role, §Filter bar). A
page's view tabs sit at the header's right end, or in a row of their own under the header (`mt-6`)
when the header has actions. The current link carries `aria-current`, which puts it on `surface-3`
in `text-strong`; a count beside a label goes in `.segmented-nav__count`. The same row serves a
form's choice (§Form Fields) and toggle buttons (`aria-pressed`). Tabs that switch in place without
a URL use `.details-tabs` (§Session sidebar) instead.

```html
<nav aria-label="Skill" class="segmented-nav">
    <a href="…" class="segmented-nav__item segmented-nav__item--icon" aria-current="page">{% icon "document-text" "h-4 w-4" %}Overview</a>
    <a href="…" class="segmented-nav__item segmented-nav__item--icon">{% icon "chart-bar" "h-4 w-4" %}Usage</a>
</nav>
```

### Key facts

What someone needs to know about a thing first, on its page (`dashboard/skill_overview.html`): a `<dl class="key-facts">`
of `<div>`s, each a `<dt>` in 12px `text-faint` over a `<dd>` in 14px `text-strong`, with a rule between them. The facts
share one row; below `md:`, or `lg:` with `.key-facts--lg` for facts with long values (a plugin skill's page), they sit
two by two, and with an odd number the first takes the whole row. A fact that doesn't
apply to the viewer is left out, never shown empty. One that can be changed holds its control and saves at once with a
toast; `.skill-fact__note`, with `--warn` for a model that is gone, says under it what the control can't.

### File viewer

A set of files DAIV didn't write (`core/_file_viewer.html`, fed by `core/file_viewer.py`, with `core/js/file-viewer.js`):
the tree in a 292px column on `surface-1`, and the open file beside it.

- **Tree.** One `<button>` per file with its size, the main file first, then the others at the top, then each folder's
  under its name. The open one carries `aria-current`, on `surface-3`. Below 900px the tree folds into a picker above the
  file, which names it. A set that is one file by nature, such as a command, has no tree. A set can fold its folders
  past a number of files (`max_open_count`): each is then a native `<details>` with a chevron, and the open file's is open.
- **Opening a file** swaps the pane, puts `?file=` in the address and keeps the files already opened. One that can't be
  opened says "Couldn’t open this file." in the pane, never as a page error.
- **Folded parts.** Markdown over 60 lines with two or more second-level headings shows its opening text, then a native
  `<details class="file-part">` per heading with its line count, and **Open all** in the pane's header.
- **Content.** Markdown goes through `core/untrusted_markdown.py` into `.prose-dark`, other text into a `<pre>`, images
  through `<img>` only, and anything else shows its size, as does a file over the set's `max_shown_size`. Never pass it `render_markdown`.

### Rows that open a page

The skills and commands on a plugin's page (`plugins/_plugin_parts.html`): the name is the row's one link, stretched over
the row by `.plugin-part__open`, with a model tag beside it, the 30-day count at the right and a chevron at the end. The
row takes `surface-3` on hover and the focus outline. Coming back shows the row's tab, with the row in view and focused.

### Marketplace entry

One plugin of a marketplace's listing (`plugins/_marketplace_entry.html`; `.marketplace-entry` in a `.panel-list`): the
name in the 14px mono, two lines of description in `text-muted` and a `text-faint` meta line. `.marketplace-entry__why`, in
`status-found`, says why it can't be installed. At the row's end sits one of three things, under the text on phones:

- **Review**, a small secondary button.
- While DAIV fetches the plugin, `.marketplace-entry__busy`: the seconds so far and **Cancel**. The other **Review**
  buttons, the filter bar, the pagination and **Refresh** are off until it ends.
- **Installed** with a `check` icon, a `text-muted` link to the plugin's page.

A refusal is `.marketplace-entry__refusal` under the row's text, in `status-fail`, and takes the focus. When the refused
plugin has no row on the page, a `.notice--fail` above the listing says it instead.

### Filter bar

The bar above a list. Every control is 42px (`h-10.5`), the height of `segmented-nav`, and rows
wrap rather than switch at a breakpoint. A list with three filters or fewer (Artifacts, Memory,
Skills) gives each its own dropdown; a list with more (Sessions) puts them behind one Filter button.

- **Segment or dropdown**: an always-set choice of four options or fewer is a segmented nav;
  anything with more options, or usually unset, is a dropdown or a Filter-menu entry.
- **Controls never use a status colour or the accent** for their own state; menus are
  `.filter-menu` surfaces. An option may lead with its status dot, as the Status values do.
- **Context banner** (`.filter-context`): params another page links in with and no control here
  (the Spend drill-down) read as one sentence with one ×.

**Three filters or fewer** (`core/_filter_dropdown.html`):

- **Row 1**: `.filter-search` first, growing; then a segmented nav for a scope choice.
- **Row 2**: one dropdown per filter, then **Clear all** (`.filter-clear`, shown while any filter
  is set), then — pushed right — sort and view switches (`aria-pressed`).
- **One place per param**: a set param shows only in its control, which reads `Name: value` on
  `surface-3` with an × beside it. Chips (`.filter-chip`) are for deep-link params with no control.

Dropdowns render through `core/_filter_dropdown.html`, against an Alpine component that has
`open` and `_apply()` and spreads `filterDropdown` (`core/js/filter-dropdown.js`). `find_label` puts a
`.filter-menu__search` box over options that grow with the instance, such as people.

**More than three filters** (`sessions/_filter_bar.html`):

- **One toolbar row**: `.filter-toolbar` holds the search, the **Filter** button (`.filter-badge`
  counts the chips; active while any are set), the scope segment and a **Display** button.
  Nothing in it grows as filters are set.
- **Filter menu** (`sessions/_filter_menu.html`, `.filter-menu--drill`): a "Filter by…" box over
  the filters by name; picking one shows its values in place, with a back row. Long value lists
  load from the server when first opened. `F` opens it when focus is not in a field.
- **Chip row** (`.filter-chips`, `sessions/_filter_chip.html`): every applied filter, deep links
  and the archived view included, as `Name value ×`, in a fixed order, then **+ Filter** and
  **Clear all**. A chip a menu can set reopens that filter's values; a param shows only as its chip.
- **Display menu** (`sessions/_display_menu.html`): grouping, sort and the archived view, as
  segments and an `aria-pressed` item. It shapes the list rather than narrowing it, so its button
  is never styled active.

Menus are disclosures, not ARIA menus: a toggle with `aria-expanded` over plain links and buttons
that Tab reaches.

```django
{% translate "Model" as model_label %}{% translate "Any model" as any_model %}
{% include "core/_filter_dropdown.html" with key="spend_model" label=model_label icon="cpu-chip" all_label=any_model options=spend_models current=current_spend.spend_model %}
```

### Insights

- **Stat tile** (`.stat-tile`): a figure in `stat-value`, its label in `text-muted`, and a
  **change pill** (`dashboard/_change_badge.html`, `.change-badge--good|bad|neutral`) whose tone
  says whether the figure moved the better way, not only which way.
- **Cache tag** (`.cache-tag--good|fair|attention|unreported`): a hit rate's tone against the
  85% and 70% thresholds.
- **Split bar** (`.split-bar`, `dashboard/_spend_split.html`): one total split into kinds, each a
  `series-*` fill with its share and meaning beside it.
- **Chart hover card** (`.chart-card`): the overlay a chart column shows on hover or focus; an
  overlay, so it takes `shadow-overlay`.
- **Ranked list** (`.ranked-list`, `dashboard/_ranked_list.html`): the five highest of one kind in a `.panel`, each its
  name and its count in Geist Mono over a 6px `series-1` bar, as wide as its share of the highest one's. The rest is one
  line in `text-faint`: "2 more · 36". A value nobody knows ranks like any other. Lists sit side by side in
  `.ranked-lists` and stack below 1100px.
- **Usage chart** (`.usage-chart`, `dashboard/_usage.html`): one `series-1` bar a day, or per seven days over 90 days, in
  HTML and CSS with no script. Its hover card is a one-line `.chart-card`, which opens inwards near the chart's ends. A
  bar with uses takes the focus and is labelled; an empty day isn't a stop. A visually hidden table holds the same figures.
- **Impact chart** (`.impact-chart`, `dashboard/_impact_chart.html`): stacked columns in HTML and CSS with no script,
  over the shaded current period, with a `brand-bright` line on DAIV's start and a dashed line at each period's average.
  Its figures never take a status colour or a change pill: a fall looks like a rise. A visually hidden table holds the
  same figures.
- **Outcome bar** (`.impact-outcome-bar`, `dashboard/_impact_outcome.html`): what became of DAIV's merge requests, each
  part beside its label and count. Merged as DAIV wrote them is `series-1`, merged after people added commits `series-1`
  at 50%, because both ended in a merge, and closed `series-3`. Those still open have a `series-5` swatch under a rule,
  outside the bar. A part is at least 3px wide, and one at zero isn't drawn. No part takes a status colour.
- **At least** (`.impact-figure__bound`): the words before a figure that can only be too low, in `status-found`. The
  notes under the figure say why.
- **Impact table** (`.impact-table`, `dashboard/_impact_repository_table.html`): a row per repository in a `.panel`, with
  its figures in 14px Geist Mono over `text-faint` counts, and an 8px outcome bar that holds the still open ones too, in
  `series-5`. Its only colours are the bar's and the swatches' fills: "at least" is plain text, and nothing marks a row as
  good or bad. Each heading is a button that sorts one way; the sorted one is `text-strong` with `aria-sort` and a
  `chevron-down`, turned up for ascending order. In a panel narrower than 860px each row is a block with its labels, and
  an **Order** menu replaces the headings. The first 10 rows show, then a `.btn-surface` that shows all.
- **Caveat note** (`.caveat-note`): one line under a figure that limits what it says, a 16px warning triangle in
  `status-found` before `text-muted` text. It is always visible, never in a tip, so a screenshot keeps it.
- **Missing-figure box** (`.missing-figure`): a dashed box where a figure would be, with a title that says what is
  missing and a line that says why, or from when it shows. It is for a figure that can't be shown yet inside a filled
  page; a page with nothing at all uses `.empty-state`.
- **Info tip** (`core/_info_tip.html`): a `?` button that opens a short explanation panel; it
  keeps the global focus ring.
- Chart series and split kinds take `series-*`, never a status colour, so a model's colour never
  reads as good or bad. **Other** is `text-muted` at 40%. Activity's ten session origins share the
  five series by family, one hue each with shades: chat, jobs, webhooks, schedules, delegation
  (`ORIGIN_SEGMENT_CSS` in `dashboard/insights.py`).
- A link is `.link` (accent, accent-bright on hover); a secondary action is `.btn-surface`, as
  tall as a filter control.

### Run strip

A schedule's last runs on the schedule list (`dashboard/_run_strip.html`, `.run-strip*` in `input.css`): 14 bars,
oldest on the left, each one firing of the schedule (one run per repository, sharing a batch). A schedule with fewer
firings is padded on the left with empty slots.

- **Tones.** `.run-strip__bar--<tone>`, keyed by the outcome's tone: `clear`, `found` (found issues or needs
  input), `attn` (needs attention), `fail`, `running` (`status-attn` with `pulse-dot`), `stopped` (a `text-muted`
  outline with no fill, a run someone stopped), `done` (`text-muted`, a run finished before it was classified) and
  `empty` (`text-faint` at 22%). The colour encodes the outcome only. The legend lists `stopped` and `done` only while
  a bar shows them.
- **Hover card.** `.chart-card.run-strip__card`, opened by CSS `:hover` below the bar and centred: the firing's time,
  its outcome with a tone square, then the repository and the run's summary, or the repository count and one line per
  outcome, worst first. Its footer says what a click opens, so clickability never rides on colour. The hovered row is
  raised so its card sits above the rows below; the panel has no `overflow-hidden`.
- **Keyboard.** Bars are links with `tabindex="-1"` and `aria-hidden`; the strip is `role="img"` with a summary
  label. Keyboard users reach the runs through the row's ⋯ menu.
- **Paused.** A paused row dims its bars, never the strip or the row: opacity there would fade the hover cards too.

### Run setup

How a run got ready, first in its transcript block (`sessions/_run_setup.html`, `.run-setup*` and `.setup-step*` in
`input.css`; worded by `setupView` in `transcript-blocks.js`): one `<details>` line over its steps.

- **Line.** "Getting ready…" with the working line's dot and timer, then "Ready in 9s", "Couldn't get ready" or
  "Stopped while getting ready". What the run goes on without follows in `status-found`. The working line stays hidden
  until the run is ready, so there is one timer.
- **Open.** The list is open while the run gets ready and when a step failed, else folded, until the reader selects the
  line: then it stays as they left it. Its height never animates. Without steps there is no chevron.
- **Steps.** Mark, label, detail, time. Each state has its own mark, named for screen readers: hollow dot (to come),
  spinner with a shimmering label (running), check in `status-clear` (done), triangle in `status-found` (done with a
  gap), dash (not needed, stopped), cross and label in `status-fail` (failed). A mark fades in over `--motion-fast`.
- **Announcements.** One polite live region says that the run is getting ready and how that ended, never each step.

### Badges / Pills

A neutral chip is `.meta-pill`; a status is `.status-badge` with its tone, the status colour as
text on a `surface-3` chip:

```html
<span class="meta-pill">Label</span>
<span class="status-badge status-badge-success">Active</span>
```

Tones: `success`, `failed`, `running`, `queued`, `warning`, `waiting`, `pending`. A bare dot is
`.status-dot` with the same tones. A dot that marks something other than a status takes a plain fill:
`bg-accent` for something waiting on the user, `bg-text-muted` for unread updates.

### Avatars

A person's avatar (`accounts/_avatar.html`) is their initials on an `.avatar--c0` … `.avatar--c9`
gradient, `.avatar--sm` (16px) or `.avatar--md` (24px). A service account's is a glyph instead
(`service-account-glyph`, `accounts/_service_account_glyph.html`): `.avatar--service`, the
`cpu-chip` icon in `text-muted` on `surface-3` inside a `border` hairline, at the same sizes.
It is `role="img"` named "<name> (service account)", so the glyph never stands for the account by
its look alone. Every surface that renders `accounts/_avatar.html` shows it with no change of its
own; a page that draws an avatar inline, such as the schedule page's owner, includes the glyph
partial for a service account.

### Repository row

One repository on a service account's list, on the service account page
(`dashboard/service_account_detail.html`; classes in `input.css`): rows of `.sa-repo` in a `.panel-list`
with `divide-y divide-border`. `.sa-repo__head` holds the `repo` icon in `text-faint`, the slug in
`.sa-repo__slug` (`sa-repo`: the `data` style in `text-strong`, truncated with its full slug as the title)
and, at the row's end, a `btn-icon` remove button labelled "Remove <slug>", which opens a confirm dialog.
When DAIV's fresh catalog no longer holds the repository, `.sa-repo__note` (`sa-repo-note`: `caption` in
`text-faint`) sits under the slug with the `exclamation-triangle` icon and says that DAIV can't reach it.
Under the head, `.sa-repo__subs` lines up with the slug: the `.sa-repo__label` "Subscribers", a chip per
subscriber and the add button. A note follows when admins hear the row's runs: the `users` icon when nobody
subscribes, the `exclamation-triangle` icon in `status-found` (`.sa-repo__note-icon--warn`) when no subscriber can.

### Subscriber chips and picker

A subscriber chip (`.sa-chip`, `sa-chip`) is a `rounded-full` chip on `surface-2` inside a `border` hairline: the
person's `.avatar--sm`, their name, an optional `.sa-chip__tag` (`sa-chip-tag`: the tag in mono `data` at 11px,
`text-faint`) and a `.sa-chip__x` button labelled "Remove <person> from <repository>'s subscribers". The warning
variant `.sa-chip--warn` tints the border and the tag `status-found` (`sa-chip-tag-warn`) and keeps the name in `text`,
so the state reads from the tag's words ("can't read now", "inactive"), never from colour alone. `.sa-add`
(`sa-add`) is the chip-sized add button, a dashed `border` in `text-muted`; it reads "Add subscriber" while the row is
empty and is the icon-only `.sa-add--icon` beside chips, labelled "Add subscriber to <repository>" either way.

The subscriber picker is a `.picker-popover` anchored under that button, one per page. Its rows are `.sa-pop__opt`:
the avatar, the name and the email under it. A person who can't subscribe stays in the list, focusable, with
`aria-disabled="true"` and the reason in `.sa-pop__why` (`sa-pop-why`: `caption` in `status-found`) as the row's
`aria-describedby`; the avatar dims and the name turns `text-muted`, never the whole row, so the reason stays legible.
`.sa-pop__foot` (`sa-pop-foot`, 12px in `text-faint`) closes the list with who can appear in it.

### ZIP drop box

A file that the server checks before a form may be sent (`skills/skill_upload.html`, `skills/js/skill-upload.js`). One
place in the form's card holds four states, so nothing below it jumps:

- **Empty**: `.drop-box`, one dashed `<button>` that opens the file chooser, with "Choose a ZIP" in `accent`.
  `.drop-box--over` lights its edge while a file is over it.
- **Checking**: `.drop-box--busy`, the spinner and the file's name, announced by a `role="status"` line.
- **Passed** and **Refused**: `.zip-result`, a `ground` well with the file, its size and **Choose another** in
  `.zip-file`, over the `.zip-verdict`: the skill's tile, name and description, or the reason as an alert. It takes the
  focus when the check ends.

The requirements fold under it (`.zip-needs`) and open when the ZIP itself is at fault, not when a limit on the person
is. Admins choose who the skill is for on two choice cards above it; the check answers for both, so a switch
changes the verdict, the notices and the submit's label at once. The notices are a stack below the card: `notice--found`
for what the upload replaces or keeps from loading, a plain `notice` for what only informs. The submit stays disabled
until a file passes for the chosen one. A failed upload keeps the file. So does a check that couldn't reach DAIV, and
**Upload** then checks it again.

### Notices

An inline message on a page — a failed save, a warning, a hint — is a `.notice` with a tone
(`notice--fail|found|clear|attn`). The box stays neutral; the tone colours the icon and tints the
border, so no text sits on a status colour. A page-level banner (a failed form, a confirm-delete
page, a provider or schedule failure) adds `notice--banner`: a larger box, icon and title.

```html
<div class="notice notice--fail" role="alert">
    {% icon "exclamation-triangle" "notice__icon" %}
    <div><p class="notice__title">…</p><p class="notice__body">…</p></div>
</div>
```

A control at the box's right end sits in `.notice__action`. `notice--quiet` drops the box for the good
state of a row that turns `notice--found` in the bad one, so the row keeps its place (§Switches).

### Form Fields

Inputs, selects, textareas and checkboxes are styled globally in `@layer base` inside
`input.css` — inset `ground` wells with a `border-border` edge and the global focus ring — so they
take no classes. The standard field template is
`configuration/templates/configuration/fields/default.html`:

```html
<div>
    <label class="field-label">Field Label</label>
    <div class="mt-2">{{ field }}</div>
    <p class="field-error">Error message</p>   <!-- if errors -->
    <p class="field-help">Help text</p>        <!-- if help_text -->
</div>
```

A choice of a few short options is a `.segmented-nav` (§Segmented Nav) whose items are `<label>`s
around `sr-only` radios: the checked one fills `surface-3` through `:has(:checked)`, so it needs
no script. A bound field renders it through `core/_segmented_field.html`. When each option needs
a line saying what it does, the choice is a row of choice cards instead (§Choice cards).

```html
<div class="segmented-nav">
    <label class="segmented-nav__item"><input type="radio" name="scope" value="user" class="sr-only" checked> Personal</label>
    <label class="segmented-nav__item"><input type="radio" name="scope" value="global" class="sr-only"> Everyone</label>
</div>
```

### Switches

A setting that is on or off is a `.toggle-switch`. In a form it is a checkbox, which waits for the
form's save like every other field. A switch saves at once only when it stands alone, on a view
with no save bar, and it is then a button that posts to the URL of the state it asks for
(`memory/_switch.html`):

```html
<button type="submit" class="toggle-switch" role="switch" aria-checked="false" aria-label="…">
    <span class="toggle-switch__track"></span>
</button>
```

Text beside it says the state and what it means. A direction that loses something asks first, in a
§Confirm Dialog; the other doesn't. When an environment variable sets the value, the switch is
`disabled` and the text names the variable.

A switch may also sit in a list row, over the row's link, with only the state's word before it and the
item's name as its label (`skills/_switch.html`). It is locked while it saves, and moves once the
server has answered; a toast says the result. A row nobody can switch says its state with
`core/_row_state.html`, and one that is always on shows a `lock-closed` icon and **Always on**.

### Choice cards

A form's choice of two or three options that each need a line of explanation: when an MCP server
or a plugin loads, who it is for. `.choice-cards` stacks the cards, and sets three columns once its card is 448px wide
(`.choice-cards--2` for two). Each `.choice-card` is a `<label>` on `ground` around a visible
radio (`.choice-card__input`, which keeps the global focus ring), a `.choice-card__title` and a
`.choice-card__desc`. The checked card takes an `accent` border on `surface-2` through
`:has(:checked)`, so it needs no script; a disabled one drops the pointer cursor.

```html
<div class="choice-cards choice-cards--2" role="radiogroup" aria-labelledby="who-title">
    <label class="choice-card">
        <input type="radio" name="scope" value="user" class="choice-card__input" checked>
        <span>
            <span class="choice-card__title">Just me</span>
            <span class="choice-card__desc">Loads only in runs you start.</span>
        </span>
    </label>
    <label class="choice-card">…</label>
</div>
```

### Field group

A select and an input that read as one field: an MCP server's transport and URL, a header's mode
and value. `.field-group` draws one `ground` well with the `border-border` edge; the select sits
first on `surface-2`, in mono, with its own chevron and a divider after it, and the input takes
the rest. The group draws the focus state (an `accent` border and ring on `:focus-within`), so the
controls inside drop their own ring. Each control needs a label: the field's visible label names
one, an `aria-label` or `sr-only` label the other.

```html
<label for="id_url" class="field-label">Server URL</label>
<div class="field-group mt-1.5">
    <select name="transport" aria-label="Transport">…</select>
    <input type="url" id="id_url" name="url">
</div>
```

### Drawers

A side drawer (an environment's form, the template gallery) slides a `.drawer-panel` in from the
right over a `.drawer-backdrop`, which fades in step with it (see [Motion](#motion)); it is an overlay, so it
takes `shadow-overlay`. Set its width with a `max-w-*` utility. Inside it: `__head` (holding `__title`, `__lede` and the `__close` button),
then `__body`, the part that scrolls.

While the environment drawer saves, its form is `inert` and dimmed (`.results--loading`) and the drawer
can't be closed. A rejected save scrolls to the first visible error and focuses the control whose
`aria-describedby` names it, so a control written by hand carries what Django puts on its own widgets:
`core/_invalid_attrs.html` on the control, `core/_field_error.html` for the message.

### Toast Messages

Notifications in a `.toast-stack` at the top right: a `.toast` (`core/_toast.html`) on `surface-2`
with `shadow-overlay`, its tone (`toast--error|success|warning|info`, from the Django message's
`level_tag` or `showToast(message, level)` in `core/js/toasts.js`) on a 3px left rail, and a close
button. An error stays until closed. Any other level leaves after 5 seconds on its own clock, held
while hovered or focused, with a bar along its foot showing the time left. Screen readers hear each
toast through base.html's live regions, `#toast-alerts` for an error and `#toast-status` otherwise.

### Pagination

Reusable partial at `core/templates/core/_pagination.html`:

```django
{% include "core/_pagination.html" %}
```

Requires `is_paginated` and `page_obj` in template context (standard Django `ListView`).

### App Shell

`base_app.html` is the chrome every signed-in page inherits: the sidebar and a
scrolling `<main>`. There is no top bar from `md:` up — everything global lives in the
sidebar. Below `md:` the sidebar becomes a sheet, opened from a slim top bar (menu button,
wordmark and a teal New session `+`) that is the only nav entry point on a phone.

- **Tiers.** `< md` sheet + slim top bar; `md–lg` icon rail; `>= lg` full sidebar, which the
  collapse toggle (`sidebar__toggle`, by the brand, `lg:` only; shortcut `[`) folds back to the
  same icon rail — never to zero, since from `md:` up the sidebar is the only home of New session,
  Needs you and the account menu. The choice is per browser (`localStorage` key `daiv.sidebar`):
  an inline script in `base.html`'s `<head>` sets `data-sidebar="rail"` on `<html>` before
  first paint, and the `sidebar` store (`core/js/sidebar.js`) owns it from there. The `[`
  shortcut works only while its button is shown, and stands down while typing, with Ctrl or
  Meta held, or while a dialog, sheet or menu is open — any visible `data-surface`, the hook
  every floating surface carries and the one selector `surface-rise` animates. Every rail icon carries a `title`, its
  name and tooltip once the label is hidden.
- **Width.** The full sidebar's right edge (`.sidebar__resize`, a focusable `role="separator"`)
  resizes it: drag it, nudge it with the arrow keys (Home and End jump to the bounds), double-click
  to reset. At rest it is the plain border; it turns teal under the pointer and through a drag, and
  keyboard focus draws the global focus ring around it. Its `aria-valuenow`, `aria-valuemin` and
  `aria-valuemax` are measured as it renders, and again on focus, through a drag, when the
  sidebar expands and when the window resizes. The store writes `--app-sidebar-chosen` on `<html>`, and `input.css` clamps it
  between `--app-sidebar-min` (17rem, the default) and `--app-sidebar-max` (32rem, less on
  windows that would leave the content under 48rem), so the clamp also follows window resizes.
  The width shown is what `localStorage` keeps (`daiv.sidebar.width`, dropped at the default),
  and the same head script restores it before first paint. Neither the rail nor the sheet resizes.
- **Layout.** Top to bottom: brand and toggle, then the `<nav>`, then the account chip with
  the Settings cog beside it (`.sidebar__footer`; the rail stacks the cog above the chip). In the `<nav>`, fixed rows —
  New session (below), Home (URL name `dashboard`), Notifications, Artifacts — sit above a scroller holding three groups, `dashboard/_sidebar_lists.html` read from
  `nav_sidebar` (`dashboard/sidebar.py`). **Needs you** (below) comes first, and only while something
  waits. **Sessions**: the user's own sessions outside any
  schedule, newest activity first, 8 at a time with "Show more" (up to 80, then it links the
  sessions page), each a session row (below); those Needs you shows are left out, and when none remain it says "No other sessions." The session being
  viewed is appended when off the page. **Scheduled**: up to 10 schedules the user owns
  or subscribes to that are enabled or fired in the last 14 days, each a schedule row (below) over its 3
  newest firings (one row per dispatch, worst status of its sessions, a repository count
  past one) and "All runs". The rows' times and counts (`.nav-row__meta`, a firing's date) are Geist Mono. When the
  lists cannot be read (`SidebarLists.failed`), each says so in place of its empty state, whose
  "No sessions yet" would be untrue. Needs you fails apart from them (`NeedsYouGroup.failed`). The
  queries run once per page, behind the lazy
  `nav_sidebar`. Order and contents are pinned by
  `dashboard/test_sidebar.py` and `dashboard/test_sidebar_lists.py`.
- **Headings.** Each opens its list's page: `dashboard/_nav_heading.html` draws an `<h2>` holding one link
  (`.nav-group-title`, on the `label-caps` utility), the word then a 10px `chevron-right`, with nothing beside it but
  Needs you's number. An `::after` makes the target 24px tall without growing the heading, which the pinned group's
  height counts on. `/` follows the Sessions one to the sessions page's search box (`#search`), or focuses that box
  when it is on screen, by the rules of `[`.
- **Needs you group.** The first 3 items of `NeedsYou`, in its order, under a teal `.nav-badge` that counts them all,
  then "N more" to the notifications page. No group when nothing waits; "Couldn't load what needs you." when it can't be read.
  - *Row* (`dashboard/_nav_needs_you_link.html`): the outcome's icon in its colour (`.nav-row__lead--outcome`), the
    title, then the `.outcome-label` and, in Geist Mono, a session's repository or the reason, with the service
    account's glyph at the right edge. The tooltip adds the time and "As admin". A session's item is a session row
    whose link this replaces, so it keeps that row's ⋯ menu and jobs fold; the others have neither.
  - *Pinned* (`.nav-group--needs-you`): it sticks to the scroller's top from 640px of window height, on `surface-1`
    across the scroller's width, so no row shows through or beside it. An open jobs fold in it lets go of it, and
    `toggleJobs` scrolls that fold's button back into view. Rows under it have a `scroll-margin-top` of its height at 3
    items, so keyboard focus never lands behind it: change that with the row's height.
- **Session row.** `dashboard/_nav_session_row.html` is the one copy of the row, its menu and its
  jobs fold; it takes `row`, `shows_repositories`, `nested` and `item`, the Needs you item that then draws its link.
  - *Title line* (`.nav-row__line`): the pulsing dot while running or the diamond while waiting, the
    title in `text` (`text-strong` when active, as schedule names), and a merge-request icon
    (`.nav-row__mr`) coloured by its MR's state as `.mr-pill` is (open `status-clear`, draft
    `text-muted`, merged `brand-bright`, closed `status-fail`). The state word is kept for screen
    readers (`sr-only`) unless the row says "Failed".
  - *Detail line* (`.nav-row__detail`, 11px, `text-faint`): "Failed" in `status-fail` when the latest
    run failed, never for one that was stopped or never ran; the repository in Geist Mono with `+N`
    for its others; the age at the right edge. Only the start of a path shortens
    (`.nav-row__path-start`), so the last part survives a narrow row. With every listed session and job
    on one repository (`SidebarLists.shows_repositories`) the line is left out, except for "Failed". A failed
    row has no red edge here, which would sit where the active bar does; the sessions page keeps its own.
  - *Tooltip*: the full title, every repository, the date and time.
  - *⋯* (`.nav-session__trigger`, transparent but focusable until hover or focus, always shown on
    touch) opens a `menuButton` menu — open the merge request, copy link, open in new tab, Archive
    (with run access to the repository, as on the session page) — at the end of the title line, which
    makes room while it shows. Archive asks in the one `dashboard/_session_archive_dialog.html` the
    session page shares; the menu opens upward only when it overflows the scroller below and fits
    above (`[data-menu-bounds]`).
  - *Jobs fold*: a `.nav-jobs__toggle` disclosure button, "6 jobs" and the 2 worst states with
    failures in `status-fail`, over the 10 newest jobs as indented session rows (`.nav-row--job`) and
    an "N more" link to the starting session. It sits beside `.nav-session`, not inside, so hovering
    the session doesn't show every job's ⋯. It starts closed, but open while it holds the viewed job.
  - *Ages* are `<time data-age>`, which `core/js/sidebar-ages.js` rewrites once a minute, and when a
    hidden tab is shown, in the wordings of `session_tags.age_formats`. A row with a run going, its own
    or a listed job's, has no `data-age`: the run moves its activity with no refresh of the list, so the
    age stays as the server wrote it until the refresh when the run ends.
- **Schedule row.** A wrapper (`.nav-schedule`) holds two controls side by side, never one in the other: the arrow
  (`.nav-schedule__toggle`, a 28px button that shows the latest runs) over the start of the link, so the link's ground
  and bar span the row. The link opens the schedule's page, or its sessions for a follower who may not open it.
  The right edge says the first that applies (`ScheduleState` in `dashboard/sidebar.py`): "Can't run" in `status-fail`,
  the latest run's state after its dot, "Paused", "Ran Dec 3" for a one-off, else the next run. Only a run's state has
  a dot.
- **One marker.** Where the user is has the `surface-3` ground and the 3px `brand` bar, written once for
  `.sidebar__nav-item--active` and `.nav-row--active`: a page, a session, a job, a schedule or a schedule's run. The
  Sessions and Scheduled headings are marked on their section's pages only while no row is
  (`SidebarLists.marks_a_row`), so one place is marked; the rail, which hides the rows, marks the section's icon. The
  Needs you heading and the account chip are never marked.
- **Settings menu.** The `<nav>` holds two menus side by side in one clipped grid row
  (`.nav-panels`, each a `.nav-panel`): the fixed rows and lists, and `_sidebar_settings.html`
  — Back, **You** — Notification channels, API keys, Passkeys, Preferences — then **Agent setup** — Sandbox
  environments, MCP servers, Skills, Plugins, Memory, set up once, so the
  heading carries a one-line "optional" hint and each item a `.nav-description` (the item takes
  `sidebar__nav-item--described`, and its `title` repeats both for the rail) — then **Admin**
  (`is_admin` only). The cog
  (`.nav-cog`, a disclosure button) slides Settings in and Back or Escape slides it out, with
  no page load; focus moves to Back, then back to the cog, and the hidden menu is `inert`. Back carries
  Needs you's number, whose group it hides.
  Each sidebar copy keeps its own state in a `sidebarMenus` component (`core/js/sidebar.js`),
  started open on a page whose section is in `_SETTINGS_SECTION_URL_NAMES`
  (`dashboard/context_processors.py`), with the lists already behind it for Back. Schedules and Insights are not settings: their pages
  open on the lists, and Insights is reached from Home.
- **Live lists.** The server renders the lists once, in the persistent sidebar, and the `sidebarLists` store copies
  them into the mobile sheet as the page loads. The `nav` store announces `daiv:runs-changed` when a frame moves the
  running snapshot of the user's own sessions (`own_running_runs`, `own_latest_running_start`;
  runs they merely see do not count) or the stream reopens, and `daiv:sidebar-changed` when one
  changes `needs_you_count`; the `sidebarLists` store (`core/js/sidebar-lists.js`) then refetches the
  `sidebar_lists` fragment, passing the page's section and the session or schedule it shows so the mark
  survives, into every
  `[data-testid="sidebar-lists"]`, both copies at once, and keeps the rows shown if the
  response is not the lists. Expand state is the store's, so a swap cannot close a list:
  schedules per browser (`localStorage` `daiv.sidebar.schedules`, over the server's
  open-when-failed default), job folds per tab (`sessionStorage` `daiv.sidebar.jobs`; a fold
  holding the viewed job opens on each page until toggled there). Focus follows `data-row-key`
  and is restored once Alpine has shown the open lists, as a hidden row takes none; the scroll
  position is kept per tab.
- **Sidebar hooks.** The rail's rules are written once, under the `sidebar-rail` custom
  variant in `input.css`: forced between `md` and `lg`, and from `lg` up under
  `:root[data-sidebar="rail"]`, which also sets `--app-sidebar-width` to 4rem so the sheet
  inset follows. Anything the rail must hide carries `sidebar__collapsible` — the lists'
  whole scroller does — and anything only the rail shows carries `sidebar__rail-only`: the
  dot over the Notifications bell, and the Needs you (with its number, only while something waits),
  Sessions (dotted while anything runs) and Scheduled icons that stand in for the lists and their
  headings. A `.nav-badge` in a nav item sits over its icon there. The elements it
  re-centres carry `sidebar__brand` / `sidebar__nav-item` / `sidebar__account`, a group heading keeps its box via `sidebar__group-heading`, and the
  toggle stacks under the mark with its chevron (`sidebar__toggle-icon`) turned outward. A
  new nav item wraps its text in `sidebar__collapsible`, or the label overflows the 4rem
  rail. The mobile sheet includes the same partial *without* `sidebar--rail`, so it keeps
  its labels and lists. A nav item's appearance is the `.sidebar__nav-item` component class,
  not a utility chain, and its active state comes from `{% nav_active %}` — which adds
  `sidebar__nav-item--active`, the class that draws the 3px brand bar. The lists' rows are
  `.nav-row` (with `--active`, `--session`, `--job`, `--schedule`, `--nested`, `--quiet`), never seen by the rail, so they are
  not `sidebar__` hooks.
- **New session.** The first row (`.nav-new-session`, teal label and icon) starts a session (`session_new_chat`) in
  the full sidebar, the rail and the sheet alike, with its shortcut, `n`, in a `<kbd>` at the right edge, which
  only the rail hides. `n` follows the row, or focuses the composer when its page is open, by the rules of `[`,
  and leaves Alt alone too. The mobile top bar's `+`, the Sessions list's button and Home's Ways to use DAIV carry the same name and open
  the same page, whose Workspace card **Mode** picks Chat or Hand off; the old `session_new` and `runs:agent_run_new`
  URLs redirect there, the latter with Hand off preselected (`?mode=handoff`).
- **Page bars and side columns.** A page that needs a bar above its scrolling `<main>` or a column beside it
  overrides `{% block app_body %}` and renders its own single `<main id="main-content">` (the session page's top bar and sidebar do). Keep that `<main>` the only one: chat scrolling and the sticky composer look it up.
- **Skip link.** The first thing Tab reaches is the public pages' `.skip-link`, to the page's `#main-content`.
- **Only the lists scroll.** The `<aside>` and `<nav>` carry no `overflow` — the scroller
  inside the `<nav>` does — so the fixed rows, the cog and the account chip stay pinned and
  the account menu can open past the rail's edge without being clipped.
- **Account menu.** The chip at the bottom of the sidebar (`.sidebar__account`) opens a
  menu holding Help & docs, API documentation, the build line and sign-out; the personal pages are under
  Settings. It opens upward over the full sidebar and the sheet, and beside the rail
  (`sidebar__account-menu`) at the same width, so nothing in it is `sidebar__collapsible`.
- **Notifications.** A nav item with a `bg-text-muted` dot, labelled "Unread updates", while updates are
  unread; the rail shows it over the bell. It carries no number: what needs the user is counted once, on the
  Needs you group, and by `needsYou` in the `nav` store where the group is hidden (the rail's icon, Back). The
  mobile top bar's menu button, which hides both, has one dot: teal while something needs the user, else muted.

### Session sidebar

`sessions/_session_details.html` is the session page's home for repositories, merge requests, CI,
external references, environment and usage; the header (`_session_topbar.html`) keeps only title,
status and the `⋯` menu. On a service account's session the status line adds `.session-topbar__owner`:
the account's glyph and "Started by <account>" in 12px `text-text-muted`.

- **Column or sheet.** From 1100px (`WIDE` in `session-page.js`) it is an always-open column with
  no title and no close button; below that it is a sheet, opened by the header's `.session-summary`
  button (main repository slug, `+N`, `!iid` or MR count, a CI dot). The switch is `(min-width: 1100px)`
  and the same in CSS and JS.
- **Tabs.** Overview and Info, `.details-tabs` / `.details-tab` (`--on` is `bg-surface-3` with
  `text-text-strong`). The tab and each fold persist per browser.
- **Folds.** `.details-fold` with a `__head` button, a `__chevron` that turns 90deg when open, and a
  `__summary` figure in `font-mono`: `text-text-muted` while folded, `text-text-faint` while open.
- **Repository card.** `.repo-card`: `bg-surface-2`, `border-border`, `rounded-xl`; `--quiet`
  (agent ran, nothing to show) drops the fill and shows `__quiet-note`. Head: icon, slug in
  `font-mono`, the `__tag` pill ("Main", only with several repositories) and the `⋯` menu (`.session-menu`,
  the only `shadow-overlay` here). Then the branch (`font-mono`, muted), the merge request line (`!iid` in
  `text-accent` because it links; the title; `.draft-badge` outside the link, so a status colour never marks
  something clickable), and a CI and diff row: `.ci-dot` tinted by `.ci-tone--attn|clear|found|fail` (the
  `status-*` tokens), the diff as `__added` / `__removed` counts in `font-mono`. Errors use `status-fail`.
- **Reference card.** `.ref-card`, the last Overview fold: same fill, border and radius as the repository
  card, one per external reference, from the header's `references` so it stays current. The provider's
  icon (GitLab, GitHub, Sentry, Jira, else `link`; drawn by `TranscriptLabels.iconHTML`) in
  `text-text-muted`, the key in `font-mono` (`#42` for a platform issue), a `__source` line (provider ·
  host, truncating, then a "closes" that never does) in `text-text-faint`. A reference with a URL is a
  link (`.ref-card[href]`): the key in `text-accent`, a hover fill and a trailing open-in-new-tab icon.
  One without has no `href`, so it is not a link.
- **Shared classes.** `.ci-dot`, `.ci-tone--<tone>` and `.draft-badge` are neutral: the header summary
  and the cards both use them. `.leg-tag` is the repository card's `__tag` pill for a leg follow-up, the
  same on the Delegated jobs card, the details panel and the call's table.

### Chat composer

The session page's sticky `.chat-dock` (`chat/_composer.html`) holds the composer, with the progress
drawer tucked behind its top edge. A viewer who can't continue the session gets a read-only bar in the
composer's place: a `.chat-archived` bar, as an archived session's, with the `lock-closed` icon, the
reason in `#session-read-only-reason` (each question option's `aria-describedby` names it) and, while
the viewer may stop the run, a `btn-secondary btn-sm` Stop. Above the bar the drawer closes its own
bottom edge. When a reply runs as the viewer on a service account's session, `.chat-dock__note` says so
above the composer: 12px in `text-faint`.

The Tools trigger, the text, the model and Send share one row. Send, a 30px circle, presses to 0.94: the 0.98 of
a full-size button would move it by half a pixel. Below `sm` the text takes a row of its own above
them, and its placeholder stays on one line.

- **Starter tasks.** `chat/_starter_tasks.html`, above the box on a new session only, from `sessions/starter_tasks.py`:
  **Start with** and the `/` hint in 12px `text-faint`, its `/` drawn as a key, over a `role="group"` of four
  `.starter__task` buttons on `surface-2` with a `text-muted` icon. None is teal, so **Send** stays the dock's only filled
  button. Picking one fills the box, puts the cursor where the person types on and never sends. They show only while the
  box is empty and the page isn't leaving for a session. From `sm` up the hidden row keeps its space (`visibility`), so
  the **Workspace** card stays still; below it, it gives the space up, and the tasks form two columns of 44px buttons.
- **Repository needed.** With text in the box and no repository, the same grid cell says at its right end, over the
  dimmed Send, "Add a repository to send." ("to hand off." in Hand off): 13px `text-muted`, its button `accent-bright`.
  The line is a `role="status"`, in the page from the start and empty until then. Its button opens the card's picker with
  `daiv:open-repo-picker`; closing it moves the focus to the box, or back to the button when none was chosen, unless the
  person already moved to another control.
- **Unsent text.** The box opens with what the person left unsent there (`core/js/unsent-text.js`), kept per
  browser in `localStorage` under `daiv.unsent.<user id>.<thread id, or new>`, until it is sent, emptied or the
  person signs out. No label or notice says so. A message that fails to send leaves the transcript and returns to the
  box, above anything typed since and below those sent before it, and an error toast gives the reason. When the answer
  is lost, the page asks `api:chat_sent_message` whether the message arrived before it offers the text again. A new
  chat's address changes to its session only once the server takes a message. A form that signs someone out carries
  `data-signs-out="<user id>"`; the signed-out page that follows loads the script too, and deletes their texts. Open
  pages learn of it from `daiv.unsent-signed-out.<user id>` and keep nothing more.
- **Tools menu.** `mcp_connectors/_tools_menu.html`, shared with the schedule page: a `.composer-trigger`
  pill at the composer's left edge, the `plug` icon and how many plugins and servers are on in `font-mono`, with
  a dot once that differs from the defaults. It opens `.tools-menu` on the `.composer-sheet` container: a 380px popover from
  1100px, its left edge on the composer box's and no taller than the room above it, and a bottom sheet below,
  with 52px rows and 44px targets. Its head names it, links the **Plugins** and **MCP servers** pages, and says on a
  line of its own what a change affects. Plugins and servers sit by name in two groups, **On by default** and
  **On demand**, each heading counting its own; a switch never moves its row. Each row is a `<label>`: a 28px `surface-3` tile with the
  server's icon, or `cube` in `accent` for a plugin, the name, what it loads in 12px `text-muted`, and a
  `.toggle-switch`. A server that can't load says so in `status-found`, with no switch, and offers **Fix** to
  whoever may manage it.
- **A plugin's servers in the Tools menu.** `mcp_connectors/_tools_menu_plugin_servers.html`: folded under the plugin,
  behind a `chevron-right` before its switch that turns 90° when open. The row is then no `<label>`, since it holds two
  controls: a click anywhere else on it turns the switch. The servers sit in a `role="group"` on a 1px `border` line at
  the left, with no tile, and the menu's counts leave them out. A plugin that is off stays folded, its disclosure
  disabled; if it was open, one line says its servers are off with it. A 6px `status-found` dot marks a plugin whose
  server can't load.
- **Model label.** The model picker (see Existing Reusable Components) as plain text before Send: the name in
  `text-strong`, then the effort in `text-muted`. A started session shows it locked, with a lock in place of the
  caret. Its menu opens above the composer box, the right edges aligned.
- **Context ring's sheet.** Only on a new chat, where no details panel exists: **Session**, with the usage and
  the locked environment.

### Prose / Markdown Content

Use the `.prose-dark` component class for rendered markdown inside dark containers:

```html
<div class="prose-dark">
    {{ rendered_markdown }}
</div>
```

Defined in `input.css` under `@layer components`. Handles headings, lists, links (`accent`, as
every link), code blocks (`ground` wells), blockquotes, tables, and horizontal rules. Long paths and
names break rather than widen the page; code blocks and tables scroll in their own box.

## Do's and Don'ts

### Accessibility

- Use semantic HTML: `<nav>`, `<main>`, `<header>`, `<footer>`, `<section>`
- Add `aria-label` on navigation landmarks
- Focus is global: `input.css` puts a teal `:focus-visible` ring on everything, form
  fields included. Never opt out with `focus:outline-none`
- Ensure color contrast: every text token is AA-legible on `ground` and on every surface,
  hover (`surface-3`) included; any other pairing goes in the front matter's `components`
- Use `x-cloak` to prevent flash of unstyled Alpine content
- Motion follows the reduced-motion preference: see [Reduced motion](#reduced-motion)

## Icon System

Icons are SVGs rendered via a CSS-mask technique for easy theming with `currentColor`.

### Adding a New Icon

1. Place the SVG file in `daiv/core/static/core/img/icons/<name>.svg`
2. Use in templates: `{% load icon_tags %}{% icon "<name>" "<css-classes>" %}`

### Usage Pattern

```django
{% load icon_tags %}

<!-- Standard icon -->
{% icon "key" "h-5 w-5 text-text-muted" %}

<!-- Icon that changes color on parent hover -->
{% icon "bolt" "h-5 w-5 text-text-muted transition-colors group-hover:text-text-strong" %}
```

### Available Icons

See `daiv/core/static/core/img/icons/` — the filename (without `.svg`) is the icon name.

A section has one icon wherever it appears: `plug` for MCP servers, `puzzle-piece` for Skills, `light-bulb`
for Memory. Never type a character (✓, ▲, ▸) where an icon belongs.

### Icon Container Pattern

Icons inside cards often sit in an `.icon-tile` (40px; `icon-tile--sm` is the 28px one beside a
section title):

```html
<div class="icon-tile">{% icon "key" "h-5 w-5" %}</div>
```

## Motion

Motion says what changed and where it went; it never decorates. The tokens sit in `input.css`'s
`:root`, and `tests/unit_tests/test_design_md.py` fails when this table drifts from them:

| Token | Value | Use |
|---|---|---|
| `--motion-fast` | `120ms` | Hover and press feedback, a turning chevron, every exit, a signed-in page's fade |
| `--motion-base` | `180ms` | A surface, a bottom sheet or a dialog opening, and the dim behind it |
| `--motion-slow` | `240ms` | Something arriving, moving or changing state: a live turn, a toast, a drawer and its backdrop, the sidebar folding, rows gliding, a status dot |
| `--motion-tint` | `1600ms` | A mark that fades off what to look at: a sidebar row a refresh changed, a step jumped to |
| `--motion-loop` | `2000ms` | One beat of every loop but a spinner |
| `--motion-spin` | `900ms` | One turn of a spinner |
| `--motion-reveal` | `500ms` | The public pages' entrance |
| `--motion-stagger` | `60ms` | The gap between two elements of that entrance |
| `--ease-enter` | `cubic-bezier(0.2, 0, 0, 1)` | Entering and moving |
| `--ease-exit` | `cubic-bezier(0.3, 0, 1, 1)` | Leaving |
| `--loading-delay` | `150ms` | How long a loading state waits before it shows |

CSS writes `var(--motion-base) var(--ease-enter)`; a template writes
`duration-(--motion-slow) ease-(--ease-enter)`. `transition-colors`, `transition-transform` and
`transition` run over `--motion-fast` with no `duration-*`, because `input.css` makes it Tailwind's
default. `tests/unit_tests/test_css_animations.py` rejects a written-out duration, Tailwind's own
loops (`animate-pulse`, `animate-spin`) and Alpine's `x-transition` modifiers, whose timing isn't ours.

### Rules

- **Exits are shorter than entrances:** `--motion-fast` out, `--motion-base` or `--motion-slow` in.
- **Move away from the origin.** What opens under its trigger drops, what opens above it rises, a
  bottom sheet rises off its edge and a toast drops from the top of the window.
- **Name what transitions.** `transition-colors`, Tailwind's `transition` (its list leaves layout
  out) or an explicit list. Never `transition-all`, which animates width, padding and margin too.
- **Signed-in pages make no entrance.** `base_app.html` fades its content in once with
  `.page-enter` (opacity, `--motion-fast`); sections carry no `animate-fade-up` and no stagger, and
  a chart draws at once.
- **Public pages reveal the first screen.** `animate-fade-up` goes on the sign-in pages and the
  homepage's hero, each element's place in the sequence in `style="--stagger: 2"`. Nothing below the
  hero carries it: it would play on load, before anyone scrolls there.
- **Animate what arrives, not what was there.** A transcript renders still; only a turn added
  after its first render takes `chat-turn--enter` (`transcriptSettled` in `chat-stream.js`). A
  live sidebar refresh tints the rows that are new or changed state (`nav-row--changed`, from
  `data-row-state`) and glides them in a View Transition (`core/js/sidebar-lists.js`) that leaves
  the page root out, so the rest of the page stays live, and that the next refresh waits for. Rows
  under the pinned Needs you group stay out of it too, or they would be drawn over the group.
- **A tint fades evenly.** `--motion-tint` runs `linear`: `--ease-enter` would spend most of the
  tint in its first third.
- **Floating surfaces** carry `data-surface`: they move in over `--motion-base` (`surface-rise`) and
  fade out over `--motion-fast`. `--surface-rise-from` is the travel: `-8px`, a drop, unless the
  surface opens upward and sets a positive one. The exit is CSS: `transition-behavior: allow-discrete`
  holds the box while `x-show`'s `display: none` waits, so never add `x-transition` to one. The
  `<dialog>` fades and scales from 0.97 with `@starting-style`.
- **Backdrops fade with what they sit behind.** `data-fades` is the same CSS exit without the
  travel: bare behind a bottom sheet, `data-fades="slow"` behind a drawer or the mobile sheet.
- **Drawers and the mobile sheet slide** with `x-transition` and four classes: `slide-in`,
  `slide-out`, and `slide-off-right` or `slide-off-left` for where the panel waits. The session
  details panel moves only below 1100px, where it is a bottom sheet.
- **Tooltips and hover cards appear at once,** so moving along a row of bars or icons never lags.
- **Folds turn their chevron** over `--motion-fast`. What they hold appears at once, or drops in from
  its head when it is built on opening (a step's body, a settings group's fields).
- **Centre with `translate`, not `transform`.** A keyframe with no `to` step animates towards the
  element's own `transform`, so `transform: translateX(-50%)` plus `fade-up` slides in diagonally.
  `tests/unit_tests/test_css_animations.py` enforces it, and that entrances fill `backwards`, never
  `both`: a filled transform makes the element a containing block for `position: fixed` children.
- **Loading waits `--loading-delay`.** `.results--loading` dims late and lifts at once; every
  skeleton uses `.skeleton-pulse`, hidden for the delay, then fading in to pulse. A faster
  response shows nothing.
- **A submit shows it is running.** `core/js/form-busy.js` marks a POST form `aria-busy` and its
  button `aria-disabled` on the first submit, drops a repeat, and adds the button's spinner
  (`[data-busy]`; an icon-only `.btn-icon` swaps its icon for it) after `--loading-delay`. A
  native submit that never leaves the page lets go after 10 seconds. An HTMX request from a form
  or button is marked until its request ends, and a repeat non-GET request is dropped meanwhile.
  A form opts out with `data-no-busy`, and a button that posts nothing (`formmethod="dialog"`) is
  never held.
- **Loops mean "still running" or "still loading"** and nothing else: a running step's label shimmers
  (`.shimmer-text`), live dots and skeletons pulse, spinners turn. What waits in the queue is a still,
  hollow ring, in the transcript as in the sidebar.

### Reduced motion

`prefers-reduced-motion: reduce` reduces motion; it doesn't remove it. Opacity and colour changes
stay: WCAG doesn't count them as motion, and a hard cut jars more. One unlayered block in
`input.css` turns `fade-up`, `surface-rise`, the `slide-off-*` panels and the toast's timer bar into
plain fades, limits transitions to colour, opacity and shadow (scales, the Settings slide and the
sidebar's width snap), turns spinners into a pulse instead of a frozen ring, stops the shimmer and
makes CSS scrolling instant.
An element that fades out through `display` (`allow-discrete`) is exempt and keeps its own
transitions, so any motion in them is neutralised directly, as the dialog's scale is;
`tests/unit_tests/test_css_animations.py` checks the exemption covers each one. Scripts check the
query themselves: `chat-stream.js` scrolls instantly and `sidebar-lists.js` skips the View
Transition. New motion built from these keyframes and properties needs nothing more; a new loop
or a scripted motion must handle the preference itself.

## Alpine.js Patterns

Alpine.js is used for lightweight interactivity — **not** as a full application framework.

### Conventions

- Define data inline with `x-data="{ ... }"` for simple state
- Register reusable components via `Alpine.data()` in dedicated JS files
- Use `x-cloak` on elements that should be hidden until Alpine initializes
- Use `x-show` / `x-model` for conditional rendering and two-way binding
- Prefer an HTMX-backed popover over the Alpine UI plugin for pickers — no template still uses `x-combobox`

### Existing Reusable Components

**Repository + branch picker** — include `codebase/_repo_picker.html` (documented parameters in
its own `{% comment %}` block); the Alpine state lives in `sessions/static/sessions/js/prompt-box.js`
as `promptBox(...)`:

```django
{% include "codebase/_repo_picker.html" with variant="card" max_repos=5 unique_repos=True field_name="" required=False on_change_event="daiv:chat-repo-changed" %}
```

`variant="card"` renders one `.workspace-row` per repository (a **Main** tag once there is more than one,
a branch button, **Make main** on every row but the first, a remove button) and an **Add repository**
button; the default variant renders chips. `unique_repos=True` lists each repository once, whatever its
branch, and the first row is the main repository.

Both popovers are HTMX fragments served by `codebase.views` — debounced search on the input, and
the repository list pages in on scroll via an `intersect`-triggered sentinel row. Adding to a
multi-repository field keeps the picker open, with a selection count and a Done control; single
choices and chip replacements close it. While adding, a row toggles its repository on its default
branch, and shows its branches only when one isn't the default. The list holds only repositories
the user can run on. **Language** and **Topic** dropdowns under the search (`.filter-control` /
`.filter-menu`, compact, from `codebase/_repo_picker_filter.html`) narrow it, each option with its
count; a searched or filtered list offers a **Select all** row that adds matches up to the field's
limit and says in the footer how many didn't fit. Successful repository results, search, filters
and scroll position survive reopening on the same page; reopening after a failed request retries
the current search. A failed fragment
request is surfaced by `promptBox`, which listens for both `htmx:sendError` and `htmx:responseError`
(HTMX skips the swap on 4xx/5xx, so without the latter the popover stays blank).

The environment picker (`sandbox_envs/_env_picker.html`) takes `variant="field"` for the select-like trigger
used in the Workspace card; `auto_label_expr` is an Alpine expression whose value names what **Auto**
resolves to (`Auto · <env>`).

**Model picker** — include `automation/_agent_picker.html` (documented parameters in its own
`{% comment %}` block) with an `AgentPicker` from `automation/picker/context.py`; the Alpine state lives in
`automation/static/automation/js/agent-picker.js`. The trigger is a pill, or plain text with `variant="label"`,
and always names what will run, the default included. It opens `.model-menu` on the `.composer-sheet` container:
a 380px popover from 1100px, at most 500px tall, and a bottom sheet below, with 48px rows.

- **Short list first.** The default, **Off** where a setting can go without a model, the picked model when the
  list lacks it, and up to four models the person used last, then **All models** with the count. The full list
  opens with the same first rows and groups by provider under sticky headings, with a row of buttons that jump to
  each. Search looks through every provider at once, whatever the punctuation, and ranks recent models first.
  Typed text becomes a model only through its own last row, never with `Enter` alone.
- **Rows.** The name in 14px `text`, its organisation before it in `text-faint` (hidden on phones), the provider
  at the right in 12px `text-muted`, and a check on the picked one. The highlight is a `surface-3` fill, and
  focus stays in the search field.
- **Effort.** A segmented radio group of named levels under the list. It never closes the menu; picking a model
  does. Outside the chat the default level is named beside the label and left unchecked.
- **States.** `status-found` marks a model no run can use, on the trigger and in a line over the search, and a
  provider whose list failed, with **Try again** in its group. The short list never waits for the catalog.
- **The subtitle says what a change affects**, as in the Tools menu.

**Picker error row** — `window.pickerError` (`core/js/picker-error.js`, loaded in `base.html`) renders
the failure row for every HTMX picker popover, reading its message from the nearest
`data-error-message` so the string stays translatable in the template.

## Text, dates and numbers in scripts

A page reads in its reader's language, scripts included. `base.html` loads the JavaScript catalog
for the page's language as its first script, not deferred, then `core/js/date-formats.js`, so every
inline, Alpine and deferred script can call `gettext`, `ngettext`, `pgettext`, `npgettext`,
`interpolate` and `get_format`, and read the page's language from `PAGE_LANG`.

- **A script marks its own strings.** Wrap every user-visible literal in a `.js` file in the
  `gettext` family. A placeholder is `%(name)s`, filled with `interpolate(text, values, true)`; a
  count uses `ngettext`, with the count in the text, filled with `interpolateCounts(text, counts)`
  (`core/js/date-formats.js`), which writes every number in the page's number format. Templates
  and Python never hand a script a table of labels, and a code, such as a run error's, maps to its
  label in the script.
- **One msgid, one translation.** Every app's `djangojs` catalog joins into one, so the same English
  must translate the same everywhere, in the same shape (`gettext` or `ngettext`). Where it can't,
  give it a context with `pgettext` or `npgettext`.
- **Templates mark what they render.** A template marks only its own markup and Alpine expressions.
  Text for an inline script goes through `{% translate … as name %}` and `|escapejs`.
- **Pass `PAGE_LANG` to every `Intl` and `toLocale*` call**, never the browser's language. Numbers
  use `Intl.NumberFormat(PAGE_LANG)` and relative times `Intl.RelativeTimeFormat(PAGE_LANG)`.
- **Dates use named formats.** In a template, `|date:"DATE_FORMAT"` (or `DATETIME_FORMAT`,
  `SHORT_DATETIME_FORMAT`, `MONTH_DAY_FORMAT`, `TIME_FORMAT`, `YEAR_MONTH_FORMAT`, defined per
  language in `daiv/daiv/formats/`); in Python, `formats.date_format(value, "DATE_FORMAT")`; in a
  script, `namedDateFormat("DATE_FORMAT")`, which builds the matching `Intl.DateTimeFormat`.
  Never write a literal pattern such as `"M j, Y"`.
- **Numbers.** A number shown to a reader goes through `number_format` (or a localized filter); a
  number a script, an attribute or a style reads goes through `|unlocalize`, so `1234` never
  reaches it as `1.234`.

## Template Architecture

### Base Template

All pages extend `core/templates/base.html`, which provides:

- HTML shell with `<head>` (fonts, CSS, Alpine.js, meta tags)
- `<body class="h-full bg-ground font-sans text-text antialiased">`
- Toast message system
- Blocks: `title`, `meta_description`, `meta_robots`, `canonical`, `open_graph`, `head_extra`, `alpine_plugins`, `content`

### Page Template Pattern

A signed-in page extends `base_app.html`, picks its width tier and fills `app_content`; the
shell provides `<main>`, the gutters and the sidebar. Only signed-out pages (sign-in, the public
site) extend `base.html` directly.

```django
{% extends "base_app.html" %}
{% load i18n icon_tags %}

{% block title %}{% translate "Page Title" %} — DAIV{% endblock %}

{% block container_width %}max-w-6xl{% endblock %}

{% block app_content %}
<div class="page-header">
    <div class="page-header__title">
        <h1 class="text-2xl font-bold tracking-tight text-text-strong">{% translate "Page Title" %}</h1>
        <p class="page-lede">{% translate "One line on what this page is for." %}</p>
    </div>
</div>
<section class="panel mt-8">…</section>
{% endblock %}
```

### Partial Naming

- Reusable partials: `_name.html` (underscore prefix)
- Page templates: `name.html` (no prefix)
- Located in each app's `templates/<app>/` directory

## File Paths Reference

| What                    | Path                                          |
|-------------------------|-----------------------------------------------|
| Tailwind source         | `daiv/static_src/css/input.css`               |
| Compiled CSS            | `daiv/static/css/styles.css`                  |
| Base template           | `daiv/core/templates/base.html`               |
| App shell template      | `daiv/dashboard/templates/base_app.html`      |
| Sidebar partial         | `daiv/dashboard/templates/dashboard/_sidebar.html` |
| Self-hosted fonts       | `daiv/static/fonts/geist/`                    |
| Pagination partial      | `daiv/core/templates/core/_pagination.html`   |
| Toast partial           | `daiv/core/templates/core/_toast.html`        |
| Default field template  | `daiv/configuration/templates/configuration/fields/default.html` |
| Icon template           | `daiv/core/templates/core/icons/_icon.html`   |
| Icon SVGs               | `daiv/core/static/core/img/icons/`            |
| Icon template tag       | `daiv/core/templatetags/icon_tags.py`         |
| Repo + branch picker    | `daiv/codebase/templates/codebase/_repo_picker.html` |
| Model picker            | `daiv/automation/templates/automation/_agent_picker.html` |
| Named date formats      | `daiv/daiv/formats/{en,pt}/formats.py`        |
| Script date formats     | `daiv/core/static/core/js/date-formats.js`    |
| Front matter ↔ `@theme` check, motion tokens | `tests/unit_tests/test_design_md.py` |
| Animation guards        | `tests/unit_tests/test_css_animations.py`     |
| Token contrast check    | `tests/unit_tests/test_surface_contrast.py`   |
