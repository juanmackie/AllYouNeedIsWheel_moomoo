/**
 * Strategy lab — three research lanes from the r/optionstrading guide.
 *
 * Data source: POST /api/strategies/scan (explicit, bounded, read-only
 * Moomoo scan). Nothing here is a copyable wheel ticket, so this module has no
 * clipboard, ticket, or broker-write path. API-fed text is inserted through
 * textContent; markup is built with DOM nodes.
 */
import { fetchWithTimeout, readJsonSafely } from './api-core.js';

const SECTION_ID = 'strategy-lab-section';
const STATE_ID = 'strategy-lab-state';
const LANES_ID = 'strategy-lab-lanes';
const META_ID = 'strategy-lab-meta';
const DIAGNOSTICS_ID = 'strategy-lab-diagnostics';
const BUTTON_ID = 'strategy-lab-scan';
const ENDPOINT = '/api/strategies/scan';
const REQUEST_TIMEOUT_MS = 120000;
const SKIP_DISPLAY_LIMIT = 12;

const LANE_COPY = {
    condor: {
        eyebrow: 'Lane 1 · defined risk',
        title: 'Index/ETF iron condor',
        rule: '0-3 DTE. Short strikes near 0.20 delta, one symmetric wing width. Ranked by return on maximum loss per day. Same-day expiries drop out once the session has closed.',
    },
    momentum_gamma: {
        eyebrow: 'Lane 2 · direction',
        title: 'Momentum gamma',
        rule: '0-2 DTE. A 1% move picks the side; OTM 0.20-0.50 delta. Continuation only (the guide\'s dip-rebound entry is not modelled). Ranked by gamma per premium dollar. Same-day expiries drop out after the close.',
    },
    lotto: {
        eyebrow: 'Lane 3 · asymmetry',
        title: 'Far-OTM lotto',
        rule: '3-10 DTE. Cheapest OTM call at 0.02-0.10 delta on a stretched underlying. Ranked by drawdown from the 52-week high.',
    },
};

function num(value) {
    if (value == null || value === '') return NaN;
    return Number(value);
}

function money(value) {
    const n = num(value);
    if (!Number.isFinite(n)) return '—';
    return new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(n);
}

function pct(value, digits = 2) {
    const n = num(value);
    if (!Number.isFinite(n)) return '—';
    return `${n.toFixed(digits)}%`;
}

function fixed(value, digits) {
    const n = num(value);
    if (!Number.isFinite(n)) return '—';
    return n.toFixed(digits);
}

function ivPct(value, digits = 1) {
    const n = num(value);
    if (!Number.isFinite(n)) return '—';
    return `${(n * 100).toFixed(digits)}%`;
}

function skewPts(value) {
    const n = num(value);
    if (!Number.isFinite(n)) return '—';
    return `${n >= 0 ? '+' : ''}${n.toFixed(1)} pts`;
}

function quoteTime(value) {
    if (!value) return '';
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) return '';
    const iso = parsed.toISOString();
    const time = `${iso.slice(11, 19)}Z`;
    // Same-day stamps stay compact; older ones carry their date so a stale
    // scan cannot look current.
    return iso.slice(0, 10) === new Date().toISOString().slice(0, 10) ? time : `${iso.slice(0, 10)} ${time}`;
}

function el(tag, className = '', text = null) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
}

function metricRow(label, value) {
    const row = el('div', 'strategy-lab__metric-row');
    row.append(el('span', 'text-muted', label), el('span', 'fw-semibold', value));
    return row;
}

function detailsBlock(rows) {
    const details = el('details', 'strategy-lab__metrics small mt-1');
    details.append(el('summary', 'text-secondary', 'All metrics'));
    const body = el('div', 'mt-1');
    for (const [label, value] of rows) body.append(metricRow(label, value));
    details.append(body);
    return details;
}

function cardHeader(signal, kindLabel) {
    const header = el('div', 'strategy-lab__card-header');
    const identity = el('div', 'd-flex align-items-center gap-2 flex-wrap');
    identity.append(el('strong', 'strategy-lab__ticker', signal.ticker));
    if (kindLabel) identity.append(el('span', 'badge bg-secondary', kindLabel));
    const expiry = el('span', 'small text-muted', `${signal.expiration || '—'} · ${signal.dte} DTE`);
    header.append(identity, expiry);
    return header;
}

function sourceLine(signal) {
    const stamp = quoteTime(signal.quote_fetched_at_utc);
    return el('p', 'strategy-lab__source small text-muted mb-0', stamp ? `Moomoo quote ${stamp}` : 'Moomoo quote');
}

function legText(leg) {
    const right = leg.right === 'PUT' ? 'P' : 'C';
    return `${leg.action} ${leg.strike}${right} @ ${leg.price}`;
}

function condorCard(signal) {
    const card = el('article', 'strategy-lab__card');
    const context = signal.chain_context || {};
    card.append(cardHeader(signal, signal.security_type === 'index' ? 'Index' : 'ETF'));
    card.append(
        el(
            'p',
            'strategy-lab__headline',
            `${money(signal.credit_per_contract)} credit · ${money(signal.max_loss_per_contract)} max loss`,
        ),
    );
    const legs = el('p', 'strategy-lab__legs mb-1');
    legs.textContent = (signal.legs || []).map(legText).join(' · ');
    card.append(legs);
    card.append(
        detailsBlock([
            ['Return on max loss / day', pct(num(signal.ror_per_day) * 100)],
            ['Risk / credit', `${fixed(signal.risk_reward, 2)}×`],
            ['Wing width', String(signal.width ?? '—')],
            ['Breakevens', `${signal.breakeven_low ?? '—'} / ${signal.breakeven_high ?? '—'}`],
            ['Settlement', signal.settlement === 'cash' ? 'Cash-settled' : 'Physically settled (assignment risk)'],
            ['ATM IV', ivPct(context.atm_iv)],
            ['25-delta skew (put minus call)', skewPts(context.skew_pts)],
            ['Put/call open interest', fixed(context.put_call_oi_ratio, 2)],
        ]),
    );
    card.append(sourceLine(signal));
    return card;
}

function momentumCard(signal) {
    const card = el('article', 'strategy-lab__card');
    const direction = signal.direction === 'down' ? 'PUT' : 'CALL';
    card.append(cardHeader(signal, direction));
    card.append(
        el(
            'p',
            'strategy-lab__headline',
            `${direction} ${signal.strike} @ ${money(signal.ask)} · ${money(signal.cost_per_contract)}/contract`,
        ),
    );
    card.append(
        el(
            'p',
            'strategy-lab__legs mb-1',
            `${signal.ticker} session move ${pct(signal.day_change_pct)}`,
        ),
    );
    card.append(
        detailsBlock([
            ['Delta', fixed(signal.delta, 3)],
            ['Gamma per premium dollar', fixed(signal.gamma_per_dollar, 4)],
            ['Implied volatility', ivPct(signal.implied_volatility)],
            ['Breakeven', `${signal.breakeven} (${pct(signal.move_to_breakeven_pct)} away)`],
            ['Open interest / volume', `${signal.open_interest ?? '—'} / ${signal.volume ?? '—'}`],
        ]),
    );
    card.append(sourceLine(signal));
    return card;
}

function lottoCard(signal) {
    const card = el('article', 'strategy-lab__card');
    card.append(cardHeader(signal, 'CALL'));
    card.append(
        el(
            'p',
            'strategy-lab__headline',
            `${signal.strike} @ ${money(signal.ask)} · ${money(signal.cost_per_contract)}/contract`,
        ),
    );
    card.append(
        el(
            'p',
            'strategy-lab__legs mb-1',
            `${pct(signal.drawdown_pct, 1)} off the 52-week high`,
        ),
    );
    card.append(
        detailsBlock([
            ['Delta', fixed(signal.delta, 3)],
            ['Implied volatility', ivPct(signal.implied_volatility)],
            ['Breakeven', `${signal.breakeven} (${pct(signal.move_to_breakeven_pct)} away)`],
            ['52-week range position', pct(num(signal.range_position) * 100, 1)],
            ['Open interest / volume', `${signal.open_interest ?? '—'} / ${signal.volume ?? '—'}`],
        ]),
    );
    card.append(sourceLine(signal));
    return card;
}

function cardFor(signal) {
    if (signal.strategy === 'condor') return condorCard(signal);
    if (signal.strategy === 'lotto') return lottoCard(signal);
    return momentumCard(signal);
}

function skippedBlock(skipped) {
    const details = el('details', 'strategy-lab__skipped small text-muted mt-2');
    details.append(el('summary', 'text-secondary', `${skipped.length} symbol(s) without a signal`));
    const list = el('ul', 'list-unstyled mb-0 mt-1');
    for (const item of skipped.slice(0, SKIP_DISPLAY_LIMIT)) {
        list.append(el('li', '', `${item.ticker || '—'} — ${item.reason || 'no reason recorded'}`));
    }
    if (skipped.length > SKIP_DISPLAY_LIMIT) {
        list.append(el('li', '', `… and ${skipped.length - SKIP_DISPLAY_LIMIT} more`));
    }
    details.append(list);
    return details;
}

function laneColumn(lane) {
    const copy = LANE_COPY[lane.key] || { eyebrow: 'Lane', title: lane.key, rule: '' };
    const column = el('div', 'strategy-lab__lane-column');
    const box = el('div', 'strategy-lab__lane h-100');
    const head = el('div', 'strategy-lab__lane-header');
    head.append(el('span', 'app-section__eyebrow', copy.eyebrow));
    head.append(el('h3', 'fs-6 mb-1', copy.title));
    head.append(el('p', 'small text-muted mb-0', copy.rule));
    box.append(head);

    if (!lane.signals || lane.signals.length === 0) {
        box.append(el('p', 'small text-muted mt-2 mb-0', lane.no_signal_reason || 'No signal in this scan.'));
    } else {
        for (const signal of lane.signals) box.append(cardFor(signal));
    }
    if (num(lane.more_count) > 0) {
        box.append(el('p', 'small text-muted mt-1 mb-0', `+${lane.more_count} more below the top ${lane.signals.length}.`));
    }
    if (Array.isArray(lane.skipped) && lane.skipped.length > 0) box.append(skippedBlock(lane.skipped));
    column.append(box);
    return column;
}

function renderDiagnostics(diagnostics) {
    const elDiagnostics = document.getElementById(DIAGNOSTICS_ID);
    if (!elDiagnostics) return;
    const messages = Array.isArray(diagnostics) ? diagnostics.filter(Boolean) : [];
    elDiagnostics.replaceChildren();
    if (messages.length === 0) {
        elDiagnostics.classList.add('d-none');
        return;
    }
    for (const message of messages) elDiagnostics.append(el('div', '', String(message)));
    elDiagnostics.classList.remove('d-none');
}

function setState(text) {
    const state = document.getElementById(STATE_ID);
    if (state) state.textContent = text;
}

/** Render one scan payload. Exported for Vitest. */
export function renderStrategyLab(payload) {
    const lanesEl = document.getElementById(LANES_ID);
    if (!lanesEl) return;
    const strategies = Array.isArray(payload?.strategies) ? payload.strategies : [];
    lanesEl.replaceChildren(...strategies.map(laneColumn));

    const total = strategies.reduce((count, lane) => count + ((lane.signals || []).length || 0), 0);
    const universe = payload?.universe || {};
    setState(
        `${total} research signal(s) from ${universe.count ?? 0} watchlist symbol(s). ` +
            'Not a wheel copy ticket; nothing was ordered.',
    );

    const meta = document.getElementById(META_ID);
    if (meta) {
        const stamp = quoteTime(payload?.generated_at);
        const group = universe.group_name || 'watchlist';
        meta.textContent = `Scanned ${stamp || 'just now'} · ${group} · ${payload?.session?.market_open ? 'live session' : 'last session'}`;
        meta.classList.remove('d-none');
    }
    renderDiagnostics(payload?.diagnostics);
}

function setBusy(busy) {
    const button = document.getElementById(BUTTON_ID);
    if (!button) return;
    button.disabled = busy;
    button.setAttribute('aria-busy', busy ? 'true' : 'false');
}

/** Run the explicit Moomoo scan and render its lanes. */
export async function runStrategyScan() {
    const button = document.getElementById(BUTTON_ID);
    if (button?.disabled) return;
    setBusy(true);
    setState('Scanning Moomoo chains (bounded to 5 symbols per strategy)…');
    try {
        const response = await fetchWithTimeout(ENDPOINT, { method: 'POST' }, REQUEST_TIMEOUT_MS);
        const payload = await readJsonSafely(response);
        if (!response.ok || !payload || payload.success === false) {
            throw new Error(payload?.error || `HTTP error ${response.status}`);
        }
        renderStrategyLab(payload);
    } catch (error) {
        const retained = document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane').length > 0;
        const suffix = retained ? 'Showing the previous scan results.' : 'Nothing was changed.';
        setState(`Strategy scan failed: ${error.message}. ${suffix}`);
        console.error('Strategy lab scan failed:', error);
    } finally {
        setBusy(false);
    }
}

/** Bind the on-demand scan button once. Never scans on page load. */
export function initializeStrategyLab() {
    if (!document.getElementById(SECTION_ID)) return;
    const button = document.getElementById(BUTTON_ID);
    if (!button || button.dataset.bound) return;
    button.dataset.bound = 'true';
    button.addEventListener('click', () => void runStrategyScan());
}
