import { copyEligibility, copyTicket } from './ticket.js';

const SIGNAL_ONLY = 'Signal only — place manually in Moomoo';
// Only HOLD and WAIT are collapsed. Ticketless decisions such as LET_ASSIGN stay visible.
const NO_ACTION_VERDICTS = new Set(['HOLD', 'WAIT']);
const SUMMARY_NAME_LIMIT = 4;
const BASIS_REASONS = {
    missing_underlying_ticker: 'The broker holding has no recognized ticker.',
    fill_pull_not_successful_this_refresh: 'Fill history was not verified during this refresh.',
    broker_history_capability_unmeasured: 'Broker expiry and history limits still need verification.',
    stock_fills_do_not_reconcile_position: 'Recorded share fills do not explain all shares currently held.',
    no_fills_in_ledger: 'No fills are recorded for this holding.',
    fees_unknown_on_counted_fills: 'Some recorded option fees are unknown.',
    open_short_positions_unavailable: 'Current short-option holdings are unavailable.',
    open_short_leg_missing_from_ledger: 'A current short option is missing from recorded fills.',
    unverified_expired_or_assigned_short_legs: 'Some option expiries or assignments remain unverified.',
    broker_average_cost_unavailable: 'Moomoo average cost is unavailable.',
    no_positive_shares_held: 'No positive share holding was confirmed.',
    campaign_not_verified: 'The campaign history remains unverified.',
};

function text(parent, tag, value, className = '') {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.textContent = value == null ? '' : String(value);
    parent.appendChild(node);
    return node;
}

function money(value) {
    const n = Number(value);
    return Number.isFinite(n) ? `$${n.toFixed(2)}` : '—';
}

function basisLabelFor(basisSource) {
    if (basisSource === 'premium_adjusted') return 'premium-adjusted basis';
    if (basisSource === 'moomoo_avg_cost') return 'Moomoo average cost';
    return 'basis';
}

function freshnessFor(snapshot, ticker) {
    const fetched = snapshot?.run?.quote_fetched_at || {};
    const stamp = fetched[ticker] || fetched[String(ticker || '').toUpperCase()];
    const ms = Date.parse(stamp || '');
    if (!Number.isFinite(ms)) return snapshot?.run?.market_state === 'closed'
        ? 'Quote freshness unavailable · market closed'
        : 'Quote freshness unavailable';
    const age = Math.max(0, Math.floor((Date.now() - ms) / 1000));
    return `Moomoo quote fetched ${new Date(ms).toISOString().replace('T', ' ').slice(0, 19)}Z · ${age}s ago`;
}

function normalizeReasons(action) {
    const reasons = Array.isArray(action?.reasons) ? action.reasons : [];
    return reasons.map((reason) => typeof reason === 'string'
        ? reason
        : reason?.text || reason?.reason_text || reason?.reason_code || '').filter(Boolean);
}

function actionHasTicket(action) {
    return Array.isArray(action?.ticket?.legs) && action.ticket.legs.length > 0;
}

function actionEligibility(action) {
    return copyEligibility({ eligibility: action.eligibility || action.ticket?.eligibility });
}

function isOutstanding(action) {
    return !NO_ACTION_VERDICTS.has(String(action.verdict || '').toUpperCase());
}

// Keep the first outstanding decision first, even when it has no ticket.
function renderDecisionSummary(root, snapshot, actions, unchanged) {
    const section = document.createElement('div');
    section.id = 'next-actions-summary';
    const { coverage, quote_freshness: quotes, session } = snapshot.eligibility || {};
    const closed = session?.state === 'closed';
    const groups = new Map();
    for (const action of actions) {
        const cash = action.wheel_state === 'CASH' || action.verdict === 'DEPLOY_CASH';
        const mode = actionHasTicket(action) ? actionEligibility(action).mode : null;
        const kind = !isOutstanding(action) ? 'holding' : cash ? 'cash'
            : mode === 'review_only' ? 'blocked' : mode || 'review';
        if (!groups.has(kind)) groups.set(kind, []);
        groups.get(kind).push(action);
    }
    const list = document.createElement('ul');
    list.setAttribute('aria-label', 'Published decisions');
    for (const [kind, items] of groups) {
        if (kind === 'cash') {
            const cash = items[0];
            const labels = {
                live: 'Optional cash plan · live ticket',
                staged: closed ? 'Optional cash plan · stage for US open' : 'Optional cash plan · staging only',
                review_only: 'Optional cash plan · review only',
            };
            const label = actionHasTicket(cash) ? labels[actionEligibility(cash).mode] : 'No cash ticket in this run';
            text(list, 'li', label + (unchanged(cash) ? ' (unchanged)' : '')).dataset.summaryKind = kind;
            continue;
        }
        const n = items.length;
        const names = items.slice(0, SUMMARY_NAME_LIMIT).map(item =>
            String(item.underlying || '—').toUpperCase() + (kind !== 'holding' && unchanged(item) ? ' (unchanged)' : '')
        ).join(', ') + (n > SUMMARY_NAME_LIMIT ? ` +${n - SUMMARY_NAME_LIMIT} more` : '');
        const plural = n === 1 ? '' : 's';
        const labels = {
            live: `live ticket${plural}`,
            staged: `staged ticket${plural}${closed ? ' for the next US open' : ''}`,
            blocked: `blocked ticket${plural} (review only)`,
            holding: `HOLD/WAIT decision${plural} (no ticket)`,
            review: `decision${plural} to review`,
        };
        const line = `${n} ${labels[kind]}: ${names}`;
        text(list, 'li', line).dataset.summaryKind = kind;
    }
    if (groups.size) section.appendChild(list);

    // Only surface gaps here. The strip already shows coverage and quote age.
    const gaps = [];
    if (!snapshot.eligibility) gaps.push('server eligibility is missing');
    else {
        if (coverage?.truth !== 'complete') gaps.push(coverage?.reasons?.[0] || 'Coverage incomplete or unknown');
        if (session?.state === 'holiday_shortened') {
            gaps.push(session.reasons?.[0] || 'Scheduled hours lack fresh broker quotes');
            gaps.push('Staging requires OpenD confirmation at copy time');
        } else if (!closed && session?.state !== 'open') {
            gaps.push('Session unconfirmed');
        }
        if (quotes?.fresh !== true) gaps.push(quotes?.stale_symbols?.length
            ? 'stale quotes: ' + quotes.stale_symbols.join(', ') : 'quote freshness not confirmed');
    }
    if (snapshot.run.errors?.length) gaps.push('Check run errors');
    if (gaps.length) {
        const warning = text(section, 'p', gaps.join(' · '), 'small mb-0');
        warning.dataset.evidenceLevel = !coverage || !session?.state || session.state === 'unknown' ? 'missing'
            : coverage.truth !== 'complete' ? 'partial' : quotes?.fresh !== true ? 'stale' : 'review';
    }
    root.appendChild(section);
}

function renderCampaigns(root, campaigns, actions) {
    if (!Array.isArray(campaigns) || !campaigns.length) return false;
    const section = document.createElement('section');
    section.className = 'campaign-records mt-4';
    text(section, 'h3', 'Campaign record', 'h3 mb-2');
    const grid = document.createElement('div');
    grid.className = 'd-grid gap-2';
    campaigns.forEach((campaign) => {
        const ticker = String(campaign?.ticker || '—').toUpperCase();
        const card = document.createElement('article');
        card.className = 'campaign-record border p-3';
        const repair = campaign?.break_even?.market_price != null && campaign?.adjusted_basis != null
            && Number(campaign.break_even.market_price) < Number(campaign.adjusted_basis);
        text(card, 'h4', `${ticker} · ${campaign?.shares ?? '—'} shares${repair ? ' · REPAIR' : ''}`, 'h5 mb-2');
        const basisLabel = campaign?.basis_source === 'premium_adjusted' ? 'Premium-adjusted' : 'Moomoo average cost';
        const confidence = campaign?.basis_confidence ? ` · ${campaign.basis_confidence}` : '';
        text(card, 'p', `Basis source: ${basisLabel}${confidence}`, 'small text-muted mb-2');
        if (Array.isArray(campaign?.basis_reasons)) {
            campaign.basis_reasons.forEach((reason) => text(card, 'p', BASIS_REASONS[reason] || reason, 'small text-muted mb-1'));
        }
        const premiumPerShare = campaign?.break_even?.premium_per_share
            ?? (Number(campaign?.shares) > 0 && campaign?.net_option_premium != null
                ? Number(campaign.net_option_premium) / Number(campaign.shares)
                : null);
        const values = [
            ['Moomoo cost', campaign?.broker_avg_cost, '/ share'],
            ['Premium banked', campaign?.basis_source === 'premium_adjusted' ? premiumPerShare : null, '/ share'],
            [campaign?.basis_source === 'premium_adjusted' ? 'Adjusted basis' : 'Basis used', campaign?.adjusted_basis, '/ share'],
            ['Market', campaign?.break_even?.market_price, '/ share'],
            ['Gap to a no-loss exit', campaign?.break_even?.gap_per_share, '/ share'],
            ['Total gap', campaign?.break_even?.gap_total, ' total'],
            ['Your realized call income', campaign?.realized_premium_per_week, '/ week'],
            ['Time at a flat share price', campaign?.break_even?.weeks_to_no_loss_exit, ' weeks'],
            ['Capital tied up', campaign?.break_even?.capital_tied_up, ' total'],
        ];
        const table = document.createElement('dl');
        table.className = 'row small mb-2';
        values.forEach(([label, value, unit]) => {
            if (value == null) return;
            text(table, 'dt', label, 'col-7 col-md-5');
            const rendered = label === 'Time at a flat share price'
                ? `${Number(value).toFixed(0)}${unit}`
                : label === 'Premium banked'
                    ? `${Number(value) >= 0 ? '−' : '+'}${money(Math.abs(Number(value)))}${unit}`
                    : `${money(value)}${unit}`;
            text(table, 'dd', rendered, 'col-5 col-md-7');
        });
        card.appendChild(table);
        const relatedAction = (actions || []).find((action) =>
            String(action?.underlying || '').toUpperCase() === ticker &&
            ['SELL_CALL', 'SELL_REPAIR_CALL', 'WAIT'].includes(String(action?.verdict || '').toUpperCase()),
        );
        if (relatedAction) {
            text(card, 'p', `Quoted call: ${relatedAction.verdict}${normalizeReasons(relatedAction).length ? ` · ${normalizeReasons(relatedAction).join(' · ')}` : ''}`, 'small mb-1');
        } else if (campaign?.break_even?.repair_call_reason) {
            text(card, 'p', `Quoted repair call: ${campaign.break_even.repair_call_reason}`, 'small mb-1');
        }
        if (campaign?.best_csp_opportunity) {
            const best = campaign.best_csp_opportunity;
            const rate = Number(best.return_per_day ?? best.capital_velocity_per_day);
            const rateText = Number.isFinite(rate) ? `${(rate * 100).toFixed(2)}%/day` : '—';
            text(card, 'p', `Best qualifying put: ${best.underlying || best.ticker || ''} · ${rateText}`, 'small mb-1');
        }
        if (campaign?.break_even?.opportunity_cost_per_day != null) {
            text(card, 'p', `Opportunity cost: ${money(campaign.break_even.opportunity_cost_per_day)}/day at the best qualifying put rate`, 'small mb-1');
        }
        text(card, 'p', 'Assumes a flat share price. Not a forecast.', 'small text-muted mb-0');
        grid.appendChild(card);
    });
    section.appendChild(grid);
    root.appendChild(section);
    return true;
}

function earningsLabel(days) {
    if (days === null || days === undefined) return null;
    return days <= 0 ? 'earnings today' : `earnings in ${days}d`;
}

/**
 * One line of live-leg facts for a held contract, read from the published run
 * (entry credit vs mark, delta, DTE, earnings). Unknown values are omitted,
 * never shown as zero.
 */
export function positionLine(action) {
    const p = action?.position;
    if (!p) return null;
    const parts = [`short ×${p.quantity ?? '—'}`];
    if (p.dte != null) parts.push(`${p.dte} DTE`);
    const entry = Number(p.entry_credit);
    const mark = Number(p.mark);
    if (entry > 0 && mark > 0) {
        const pct = ((entry - mark) / entry) * 100;
        const dollars = (entry - mark) * 100 * (Number(p.quantity) || 1);
        const sign = dollars >= 0 ? '+' : '-';
        parts.push(`credit ${money(entry)} → mark ${money(mark)} (${pct >= 0 ? '+' : ''}${pct.toFixed(0)}%, ${sign}$${Math.abs(dollars).toFixed(0)})`);
    } else {
        if (entry > 0) parts.push(`credit ${money(entry)}`);
        if (mark > 0) parts.push(`mark ${money(mark)}`);
    }
    if (Number(p.delta) > 0) parts.push(`delta ${Number(p.delta).toFixed(2)}`);
    if (Number(p.otm_pct) < 0) parts.push(`ITM ${Math.abs(Number(p.otm_pct)).toFixed(1)}%`);
    if (p.roll_pressure != null && Number.isFinite(Number(p.roll_pressure))) {
        parts.push(`roll pressure ${Number(p.roll_pressure).toFixed(0)}`);
    }
    const er = earningsLabel(p.days_to_earnings);
    if (er) parts.push(er);
    parts.push('as of the published run');
    return parts.join(' · ');
}

function makeActionCard(action, snapshot, changeStatus = null, unchanged = false) {
    const ticker = String(action?.underlying || '—').toUpperCase();
    const card = document.createElement('article');
    card.className = 'next-action-card border p-3';
    card.dataset.verdict = String(action?.verdict || '').toUpperCase();
    if (changeStatus) card.dataset.change = changeStatus;
    const head = document.createElement('div');
    head.className = 'd-flex flex-wrap align-items-center gap-2 mb-2';
    text(head, 'strong', `${action?.rank ?? ''}. ${ticker}`, 'me-1');
    text(head, 'span', action?.verdict || 'REVIEW', 'badge bg-secondary');
    if (changeStatus === 'new') text(head, 'span', 'NEW', 'badge bg-primary action-change-badge');
    if (changeStatus === 'changed') text(head, 'span', 'CHANGED', 'badge bg-warning text-dark action-change-badge');
    if (!changeStatus && unchanged && isOutstanding(action)) {
        const badge = text(head, 'span', 'UNCHANGED', 'badge bg-light text-dark border action-unchanged-badge');
        badge.title = 'Same published decision. Copy eligibility is checked separately.';
    }
    if (action?.urgency) text(head, 'span', String(action.urgency).replaceAll('_', ' '), 'badge bg-info text-dark');
    if (action?.wheel_state && action.wheel_state !== ticker) text(head, 'span', String(action.wheel_state).replaceAll('_', ' '), 'small text-muted');
    if (action?.deadline) text(head, 'span', `by ${String(action.deadline).replaceAll('_', ' ')}`, 'small text-muted');
    card.appendChild(head);

    const holding = positionLine(action);
    if (holding) text(card, 'p', holding, 'small mb-2 next-action-position');

    const reasons = normalizeReasons(action);
    if (reasons.length) {
        const list = document.createElement('ul');
        list.className = 'small mb-2';
        reasons.forEach((reason) => text(list, 'li', reason));
        card.appendChild(list);
    }

    const ticket = action?.ticket;
    if (actionHasTicket(action)) {
        ticket.legs.forEach((leg) => {
            const expiry = String(leg.expiration || '').replace(/-/g, '');
            const ticker = String(leg.ticker || action?.underlying || '—').toUpperCase();
            const target = leg.limit_target == null ? '—' : money(leg.limit_target);
            const executable = leg.executable_price == null ? '—' : money(leg.executable_price);
            const qty = leg.quantity == null ? '—' : leg.quantity;
            text(card, 'p', `${String(leg.side || '').toUpperCase()} ${String(leg.option_type || '').toUpperCase()} ${ticker} ${expiry} ${money(leg.strike)} ×${qty} · limit ${target} · executable ${executable}`, 'small mb-1');
            text(card, 'p', `Source: Moomoo OpenD · ${freshnessFor(snapshot, ticker)}`, 'small text-muted mb-2');
        });
        if (ticket.net_credit != null) {
            const creditLabel = ticket.kind === 'roll'
                ? `Net credit: ${money(ticket.net_credit)}/share`
                : String(action.verdict).toUpperCase() === 'DEPLOY_CASH'
                    ? `Projected credit: ${money(ticket.net_credit)} total`
                    : `Net credit: ${money(ticket.net_credit)}`;
            text(card, 'p', creditLabel, 'small mb-2');
        }
        const lossIfCalled = action.loss_if_called ?? ticket.loss_if_called ?? ticket.legs.find((leg) => leg.loss_if_called != null)?.loss_if_called;
        if (lossIfCalled != null) {
            text(card, 'p', `Loss if called: ${money(lossIfCalled)} /contract`, 'small mb-2');
        }
        if (action.if_called_pnl_vs_basis != null) {
            text(card, 'p', `Assignment P&L vs ${basisLabelFor(action.basis_source)}: ${money(action.if_called_pnl_vs_basis)}`, 'small mb-2');
        }

        const eligibility = actionEligibility(action);
        const controls = document.createElement('div');
        controls.className = 'd-flex flex-column align-items-start';
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn btn-outline-primary btn-sm copy-ticket-btn next-action-copy-btn';
        button.disabled = !eligibility.canCopy;
        button.textContent = eligibility.staged ? 'Stage manual ticket' : eligibility.canCopy ? 'Copy manual ticket' : 'Review only';
        button.title = eligibility.reasons.join(' · ');
        controls.appendChild(button);
        const status = text(controls, 'div', eligibility.canCopy
            ? 'Ready for copy-time revalidation. ' + SIGNAL_ONLY
            : `Copy blocked: ${eligibility.reasons.join(' · ')}. ${SIGNAL_ONLY}`, 'copy-status small mt-1 text-muted');
        status.setAttribute('role', 'status');
        status.dataset.signalsOnly = 'true';
        if (eligibility.canCopy) {
            button.addEventListener('click', () => copyTicket(action, button, {
                runId: snapshot?.run?.run_id || '',
                onStale: () => window.location.reload(),
            }));
        }
        card.appendChild(controls);
    } else {
        text(card, 'p', SIGNAL_ONLY, 'small text-muted mb-0');
    }
    return card;
}

function changeStatusMap(changes) {
    const statuses = new Map();
    if (!changes) return statuses;
    (changes.new || []).forEach((item) => {
        if (item?.action_id) statuses.set(item.action_id, 'new');
    });
    (changes.changed || []).forEach((item) => {
        if (item?.action_id) statuses.set(item.action_id, 'changed');
    });
    return statuses;
}

/**
 * One-line answer to "what changed since I last looked?". Reordering alone
 * produces no change (stable action identity + revision from the backend).
 */
function renderChangeSummary(root, changes, actions = []) {
    const block = document.createElement('p');
    block.id = 'next-actions-changes';
    block.className = 'small mb-2 text-muted';
    block.setAttribute('role', 'status');
    if (!changes) {
        block.textContent = '';
        root.appendChild(block);
        return;
    }
    if (changes.first_publication) {
        block.textContent = 'First published run for this account.';
        root.appendChild(block);
        return;
    }
    if (changes.comparable === false) {
        block.textContent = `Cannot compare with the previous run: ${changes.reason || 'its content was not revision-tracked'}. Review the list below in full.`;
        root.appendChild(block);
        return;
    }
    const parts = [];
    if ((changes.new || []).length) parts.push(`${changes.new.length} new`);
    if ((changes.changed || []).length) parts.push(`${changes.changed.length} changed`);
    if ((changes.resolved || []).length) parts.push(`${changes.resolved.length} resolved`);
    const stampMs = Date.parse(changes.previous_published_at || '');
    const stamp = Number.isFinite(stampMs)
        ? new Date(stampMs).toISOString().replace('T', ' ').slice(0, 16) + 'Z'
        : 'the previous run';
    if (!parts.length) {
        const tickets = actions.filter(actionHasTicket).length;
        block.textContent =
            `No material change since ${stamp}. ${changes.unchanged_count || 0} action(s) unchanged, not resolved` +
            (tickets ? `: ${tickets} ticket${tickets === 1 ? '' : 's'} still listed below` : '') +
            '. Check due times before closing.';
        root.appendChild(block);
        return;
    }
    const changedLabels = (changes.changed || [])
        .flatMap((item) => (item.labels || []).map((label) => `${String(item.underlying || '').toUpperCase()}: ${label}`));
    block.textContent =
        `Since ${stamp}: ${parts.join(' · ')}. Unchanged: ${changes.unchanged_count || 0}.` +
        (changedLabels.length ? ` ${changedLabels.join('; ')}.` : '');
    root.appendChild(block);
}

function loadStrategyEvidence() {
    // Read-only, local file behind the route. Rendered once per publication, so
    // no cache and no stale evidence.
    return Promise.resolve()
        .then(() => fetch('/api/run/strategy-evidence', { headers: { 'Cache-Control': 'no-cache' } }))
        .then((resp) => (resp.ok ? resp.json() : null))
        .catch(() => null);
}

function describeEvidence(evidence) {
    if (!evidence) return '';
    if (evidence.status !== 'available') {
        const reason = (evidence.reasons || [])[0] || 'no replay report has been generated';
        return `Ranking evidence: none yet — ${reason}. Ranking in use: ${evidence.objective}.`;
    }
    const sample = evidence.sample || {};
    const outcome = evidence.outcome || {};
    const excess = outcome.excess_per_capital_day;
    const excessText = Number.isFinite(Number(excess))
        ? `${Number(excess) >= 0 ? '+' : ''}${(Number(excess) * 1e4).toFixed(2)} bps per capital-day`
        : 'outcome not measurable';
    const cohorts = Number.isFinite(Number(sample.oos_cohorts))
        ? `${sample.oos_cohorts}/${sample.min_oos_cohorts ?? '?'} resolved out-of-sample cohorts`
        : 'no resolved out-of-sample cohorts';
    return (
        `Ranking evidence: ${evidence.verdict || 'unknown'} · ${cohorts} · ${excessText} ` +
        `(simulated, after cost, ${evidence.age_days != null ? `${evidence.age_days}d old` : 'undated'}). ` +
        `Ranking in use: ${evidence.objective}.`
    );
}

function renderEvidenceNote(root) {
    const block = document.createElement('p');
    block.id = 'next-actions-evidence';
    block.className = 'small mb-2 text-muted';
    root.appendChild(block);
    loadStrategyEvidence()
        .then((evidence) => {
            block.textContent = describeEvidence(evidence);
        })
        .catch(() => {
            block.textContent = '';
        });
}

export function renderNextActions(snapshot) {
    const root = document.getElementById('next-actions-content');
    if (!root) return;
    const actions = Array.isArray(snapshot?.next_actions) ? snapshot.next_actions.filter(Boolean) : [];
    if (!snapshot?.run) {
        root.replaceChildren();
        text(root, 'p', 'Waiting for a completed run.', 'text-muted small mb-0');
        return;
    }
    root.replaceChildren();
    const changes = snapshot?.changes || null;
    const statuses = changeStatusMap(changes);
    const unchanged = item => changes?.comparable === true && !changes.first_publication
        && Boolean(item.action_id) && !statuses.has(item.action_id)
        && actionHasTicket(item) && actionEligibility(item).canCopy;
    const cardFor = item => makeActionCard(item, snapshot, statuses.get(item.action_id), unchanged(item));
    const active = actions.filter(isOutstanding);
    const noAction = actions.filter(item => !isOutstanding(item));
    renderDecisionSummary(root, snapshot, [...active, ...noAction], unchanged);
    renderChangeSummary(root, changes, actions);
    if (active.length) {
        const grid = document.createElement('div');
        grid.className = 'd-grid gap-2 mb-3';
        active.forEach((item) => grid.appendChild(cardFor(item)));
        root.appendChild(grid);
    }
    renderEvidenceNote(root);
    renderCampaigns(root, snapshot?.campaigns, actions);
    if (noAction.length) {
        const disclosure = document.createElement('details');
        disclosure.className = 'border p-3';
        const summary = text(disclosure, 'summary', `HOLD / WAIT (${noAction.length})`, 'fw-semibold');
        text(summary, 'span', ' · no ticket this run', 'text-muted fw-normal');
        summary.tabIndex = 0;
        const list = document.createElement('div');
        list.className = 'd-grid gap-2 mt-3';
        noAction.forEach((item) => list.appendChild(cardFor(item)));
        disclosure.appendChild(list);
        root.appendChild(disclosure);
    }
    if (!actions.length) text(root, 'p', Array.isArray(snapshot.next_actions)
        ? 'This run has no next actions.' : 'Next actions unavailable. Refresh to check holdings.', 'text-muted small mb-0');
}
