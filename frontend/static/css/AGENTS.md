<!-- As-built 2026-08-02 consolidation: run model, presets, Moomoo-only actionability, structural read-only. See root AGENTS.md + docs/migration-ledger.md. Updated 2026-12-21: Signal Desk neo-brutalist system. -->

# Frontend CSS DOX

## Purpose

`frontend/static/css/` owns visual styling, responsive layout, theme tokens, and compatibility shims for the browser UI. The current file (`ft.css`) operates in **Signal Desk** mode: neo-brutalist chassis, bone paper and hard ink, one ultramarine accent, zero radius, 2px structural rules, hard offset shadows, no gradients.

## Ownership

- `ft.css` owns the Signal Desk design system: dual-mode tokens (dark default + light print), typography atoms, slab/layout primitives, component shims (tables, badges, alerts, buttons, modals), and responsive behavior.

## Theme Mode Contract (binding)

- **Dark** (`#0B0B0B` chassis, `#F1EFE7` ink) is the default at `:root`.
- `prefers-color-scheme: light` activates the light print mode automatically (`#F2F0E9` / `#0B0B0B`).
- Manual override: `data-theme="dark"` / `data-theme="light"` / `data-theme="auto"` on `<html>` wins over the media query. JS (`main.js`) sets this from `localStorage` (`ui-theme` key) and provides `window.cycleTheme()`.
- Token variables (`--ft-paper`, `--ft-ink`, `--ft-rule-*`, `--ft-accent`, etc.) must resolve in both modes. Component rules must never hard-code a substrate-specific value.
- **Single accent:** ultramarine `--ft-accent` (`#1D2BFF` light, `#7D8CFF` dark) marks active/primary state, rank, focus, and key figures. It is not a general decoration.
- **Single-use terminal green (`--ft-green`):** reserved exclusively for the live OpenD connection indicator (`.ft-masthead__dot`). No other UI element may use this color. Success states use ink or accent, never green.

## Typography Architecture (binding)

- **Data / telemetry tier:** `var(--ft-font-mono)` — JetBrains Mono. Used for tables, badges, metadata, buttons, navigation, metrics labels, and unit IDs.
- **Macro / structural tier:** `var(--ft-font-display)` — IBM Plex Sans 600 (no heavier weights vendored). Deployed with `clamp()`, `text-transform: uppercase`, tight negative tracking (`-0.035em` to `-0.06em`), compressed line-height (`0.8`–`1.0`).
- **Body tier:** `var(--ft-font-body)` — IBM Plex Sans 400/500 for prose, descriptions, and table headers.
- Source Serif 4 is not used in the Signal Desk archetype. Do not reintroduce it unless the archetype changes.

## Layout Contract (binding)

- Zero border-radius everywhere (`--ft-radius: 0`). All corners exactly 90°.
- Structural compartmentalization uses `2px solid var(--ft-ink)` on slabs and cards, `1px solid var(--ft-rule-soft)` on internal dividers.
- Hard offset shadows only (`--ft-shadow-sm`, `--ft-shadow`, `--ft-shadow-lg`): no blur, no spread, no translucency.
- Slab pattern: `.dashboard-area`, `.dashboard-disclosure`, `#top-recommendations-section`, `#strategy-lab-section` share one bordered block treatment. Section headers align index, title, description, and action.
- No gradients, no soft drop shadows, no decorative translucency. Solid fills only. The modal scrim is the sole functional exception.
- No analog textures: no scanlines, no noise, no halftone, no CRT overlays. Clean grid only.
- Interactive targets are at least 44px high; keyboard focus is a 3px accent outline; narrow layouts keep the section navigation in its own scroll container and tables inside their responsive wrappers.

## Component Rules

- **Tables (`.ft-table`):** data rows in mono (`12px`); header row inverted (ink ground, paper text), mono `10px`, uppercase. Symmetric `12px` cell padding. Row rules `1px`; the closing rule is `2px`.
- **Badges / pills (`.ft-pill`, `.badge.*` shims):** mono, uppercase, `10px`, tight tracking, 1px border, paper/transparent ground. State variants use the state hue plus its solid soft token.
- **Buttons (`.ft-btn`, `.btn`):** mono, uppercase, `10px`, 0.1em tracking, 2px ink border, 3px hard shadow, no radius. Hover inverts to ink-on-paper; active presses into the shadow (`translate(3px, 3px)`).
- **Alerts:** 2px ink border, 3px hard shadow, state hue on the border with a solid soft ground. Info alerts use a paper ground and an 8px accent left bar.
- **State colors (`--ft-accent`, `--ft-warn`, `--ft-signal`, `--ft-down`, `--ft-info`):** must remain readable on both substrates. Check contrast against both `#0B0B0B` and `#F2F0E9`.
- Semantic success/warning text may use neutral ink when the state hue fails contrast; the OpenD dot remains the only terminal-green element.
- Color changes on theme toggle happen immediately; transitions may animate transform/opacity only.
- **Bootstrap shims preserved:** `.badge`, `.alert-*`, `.btn`, `.table`, `.d-none`, `.fade`, `.show` must not be removed while templates/JS emit those classes.
- Preserve emitted utility shims such as `.d-flex` and `.flex-wrap`; missing utilities can turn a long watchlist into page-wide horizontal overflow on mobile.

## Safety / Contract Constraints

- Preserve readable signal, source, confidence, warning, and freshness states in both modes.
- Preserve all class names and selectors that frontend tests (`tests/frontend/`) depend on.
- Preserve the OpenD connection banner (`#opend-status-banner`), error boundary (`#global-error-boundary`), and all visibility states.
- Do not hide stale-data, disconnected, or error states with CSS-only rules.

## Verification

- `npm test`: all frontend Vitest files must pass.
- Manual smoke checklist (`tests/README.md`) must cover both dark and light modes, plus 320px and 1440px layouts.
- Confirm terminal green is visible exactly once, on the connection dot, and never elsewhere.
