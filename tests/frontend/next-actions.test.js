import { beforeEach, describe, expect, it, vi } from 'vitest';
import { positionLine, renderNextActions } from '../../frontend/static/js/dashboard/next-actions.js';

const run = {
    run: { run_id: 'run-1', market_state: 'closed', quote_fetched_at: {} },
    next_actions: [
        {
            rank: 1, urgency: 'now', underlying: 'AA', wheel_state: 'SHARES_FREE',
            verdict: 'SELL_REPAIR_CALL', reasons: ['Earnings date unknown'],
            ticket: { kind: 'open', eligibility: { mode: 'staged', reasons: [] }, legs: [
                { side: 'SELL_TO_OPEN', option_type: 'CALL', strike: 45.5, expiration: '20261023', quantity: 1, executable_price: 0.4, limit_target: 0.45 },
            ] },
        },
        { rank: 2, urgency: 'routine', underlying: 'SOFI', verdict: 'WAIT', reasons: ['No qualifying call'] },
        { rank: 3, urgency: 'info', underlying: 'UBER', verdict: 'HOLD', reasons: ['Position is healthy'] },
    ],
};

const flushPromises = () => new Promise((resolve) => setTimeout(resolve, 0));

describe('next actions desk', () => {
    beforeEach(() => {
        document.body.innerHTML = '<div id="next-actions-content"></div>';
    });

    it('renders ranked tickets, source/freshness and signal-only copy status; groups HOLD and WAIT', () => {
        renderNextActions(run);
        const root = document.getElementById('next-actions-content');
        expect(root.textContent).toContain('1. AA');
        expect(root.textContent).toContain('SELL_REPAIR_CALL');
        expect(root.textContent).toContain('Earnings date unknown');
        expect(root.textContent).toContain('Source: Moomoo OpenD');
        expect(root.textContent).toContain('Quote freshness unavailable');
        expect(root.textContent).toContain('Signal only — place manually in Moomoo');
        expect(root.querySelectorAll('.copy-ticket-btn')).toHaveLength(1);
        expect(root.querySelector('.copy-ticket-btn').disabled).toBe(false);
        // An eligible staged ticket has no ineligibility reason to show.
        expect(root.querySelector('.copy-ticket-btn').title).toBe('');
        const noAction = root.querySelector('details');
        expect(noAction.querySelector('summary').textContent).toContain('HOLD / WAIT (2)');
        expect(noAction.textContent).toContain('No qualifying call');
        expect(noAction.textContent).toContain('Position is healthy');
        expect(root.querySelector('.recommendation-card')).toBeNull();
    });

    it('keeps unqualified tickets review-only and renders API text literally', () => {
        const unsafe = structuredClone(run);
        unsafe.next_actions[0].underlying = '<img src=x onerror=alert(1)>';
        unsafe.next_actions[0].ticket.eligibility = { mode: 'review_only', reasons: ['<script>blocked</script>'] };
        renderNextActions(unsafe);
        expect(document.querySelector('#next-actions-content img')).toBeNull();
        expect(document.querySelector('#next-actions-content script')).toBeNull();
        expect(document.querySelector('.next-action-copy-btn').disabled).toBe(true);
        expect(document.querySelector('.copy-status').textContent).toContain('<script>blocked</script>');
    });

    it('renders a clear no-run state and an empty completed-run state', () => {
        renderNextActions(null);
        expect(document.getElementById('next-actions-content').textContent).toContain('Waiting for a completed run');
        renderNextActions({ run: { run_id: 'legacy' } });
        expect(document.getElementById('next-actions-content').textContent).toContain('Next actions unavailable');
        renderNextActions({ run: { run_id: 'empty' }, next_actions: [] });
        expect(document.getElementById('next-actions-content').textContent).toContain('This run has no next actions');
    });

    it.each([
        ['moomoo_avg_cost', 'Assignment P&L vs Moomoo average cost: $5.00'],
        ['premium_adjusted', 'Assignment P&L vs premium-adjusted basis: $5.00'],
        [undefined, 'Assignment P&L vs basis: $5.00'],
    ])('names the assignment P&L basis from basis_source %s', (basisSource, expected) => {
        const snapshot = structuredClone(run);
        snapshot.next_actions[0] = { ...snapshot.next_actions[0], if_called_pnl_vs_basis: 5, basis_source: basisSource };
        renderNextActions(snapshot);
        expect(document.querySelector('#next-actions-content').textContent).toContain(expected);
    });

    it('renders campaign break-even values when the snapshot provides campaign records', () => {
        renderNextActions({
            ...run,
            campaigns: [{
                ticker: 'AA', shares: 100, broker_avg_cost: 70, adjusted_basis: 68.94,
                basis_source: 'premium_adjusted', basis_confidence: 'conservative',
                net_option_premium: 105.84, realized_premium_per_week: 8.6,
                break_even: { market_price: 42.2, gap_per_share: 26.74, gap_total: 2674, weeks_to_no_loss_exit: 311, capital_tied_up: 4220 },
            }],
        });
        const records = document.querySelector('.campaign-records');
        expect(records.textContent).toContain('Campaign record');
        expect(records.textContent).toContain('Premium-adjusted · conservative');
        expect(records.textContent).toContain('$70.00');
        expect(records.textContent).toContain('−$1.06');
        expect(records.textContent).toContain('311 weeks');
        expect(records.textContent).toContain('Assumes a flat share price. Not a forecast.');
    });

    it('answers "what changed" in one line and badges the changed actions', () => {
        const snapshot = structuredClone(run);
        snapshot.next_actions[0].action_id = 'AA:CALL:45.5:20261023';
        snapshot.next_actions[1].action_id = 'SOFI:SHARES_FREE';
        snapshot.changes = {
            first_publication: false,
            previous_published_at: '2026-01-01T00:00:00+00:00',
            new: [],
            changed: [{
                action_id: 'AA:CALL:45.5:20261023',
                underlying: 'AA',
                previous_verdict: 'HOLD',
                labels: ['action changed'],
            }],
            resolved: [],
            unchanged_count: 2,
        };
        renderNextActions(snapshot);
        const summary = document.getElementById('next-actions-changes');
        expect(summary.textContent).toContain('1 changed');
        expect(summary.textContent).toContain('Unchanged: 2');
        expect(summary.textContent).toContain('AA: action changed');
        expect(document.querySelector('[data-change="changed"] .action-change-badge').textContent).toBe('CHANGED');
    });

    it('states an unchanged book in one line instead of asking for a review', () => {
        const snapshot = structuredClone(run);
        snapshot.changes = {
            first_publication: false,
            previous_published_at: '2026-01-01T00:00:00+00:00',
            new: [], changed: [], resolved: [], unchanged_count: 3,
        };
        renderNextActions(snapshot);
        const summary = document.getElementById('next-actions-changes');
        expect(summary.textContent).toContain('No material change');
        expect(summary.textContent).toContain('3 action(s) unchanged');
        expect(summary.textContent).toContain('not resolved');
        expect(summary.textContent).not.toContain('nothing to do');
        expect(document.querySelectorAll('.action-change-badge')).toHaveLength(0);
    });

    it('keeps unchanged actions listed as outstanding instead of nothing to do', () => {
        const snapshot = structuredClone(run);
        snapshot.eligibility = {
            coverage: { truth: 'complete', scanned: 3, total: 3, reasons: [] },
            quote_freshness: { fresh: true, stale_symbols: [] },
            session: { state: 'closed', reasons: [] },
        };
        snapshot.next_actions[0].action_id = 'AA:CALL:45.5:20261023';
        snapshot.next_actions[0].eligibility = { mode: 'staged', reasons: [] };
        snapshot.next_actions[1].action_id = 'SOFI:SHARES_FREE';
        snapshot.next_actions[2].action_id = 'UBER:SHORT_PUT';
        snapshot.changes = {
            first_publication: false,
            comparable: true,
            previous_published_at: '2026-01-01T00:00:00+00:00',
            new: [], changed: [], resolved: [], unchanged_count: 3,
        };
        renderNextActions(snapshot);
        const summary = document.getElementById('next-actions-summary');
        expect(summary.textContent).toContain('1 staged ticket for the next US open: AA (unchanged)');
        expect(summary.textContent).toContain('2 HOLD/WAIT decisions (no ticket): SOFI, UBER');
        const changes = document.getElementById('next-actions-changes');
        expect(changes.textContent).toContain('not resolved');
        expect(changes.textContent).toContain('1 ticket still listed below');
        expect(changes.textContent).not.toContain('nothing to do');
        // No NEW/CHANGED badge, but the unchanged outstanding ticket is marked.
        expect(document.querySelector('[data-change]')).toBeNull();
        expect(document.querySelectorAll('.action-unchanged-badge')).toHaveLength(1);
    });

    it('separates optional cash, blocked tickets and HOLD/WAIT without an all-clear', () => {
        const snapshot = structuredClone(run);
        snapshot.eligibility = {
            coverage: { truth: 'complete', scanned: 2, total: 2, reasons: [] },
            quote_freshness: { fresh: true, stale_symbols: [] },
            session: { state: 'open', reasons: [] },
        };
        snapshot.next_actions = [
            {
                rank: 1, action_id: 'CASH', underlying: 'CASH', wheel_state: 'CASH', verdict: 'DEPLOY_CASH',
                eligibility: { mode: 'staged', reasons: [] },
                ticket: { kind: 'open', legs: [{ side: 'SELL', option_type: 'PUT', ticker: 'AA', strike: 10, expiration: '20261023', quantity: 1, executable_price: 1, limit_target: 1 }] },
            },
            {
                rank: 2, action_id: 'SOFI:CALL:20:20261023', underlying: 'SOFI', wheel_state: 'SHARES_COVERED', verdict: 'SELL_CALL',
                eligibility: { mode: 'review_only', reasons: ['coverage incomplete'] },
                ticket: { kind: 'open', legs: [{ side: 'SELL', option_type: 'CALL', ticker: 'SOFI', strike: 20, expiration: '20261023', quantity: 1, executable_price: 1, limit_target: 1 }] },
            },
            { rank: 3, action_id: 'UBER:SHARES_FREE', underlying: 'UBER', wheel_state: 'SHARES_FREE', verdict: 'WAIT', reasons: ['No qualifying covered call'] },
            { rank: 4, action_id: 'TSLA:SHORT_PUT', underlying: 'TSLA', wheel_state: 'SHORT_PUT', verdict: 'HOLD', position: { quantity: 1, entry_credit: 2, mark: 1 } },
        ];
        renderNextActions(snapshot);
        const root = document.getElementById('next-actions-content');
        const summary = document.getElementById('next-actions-summary');
        expect(summary.textContent).toContain('Optional cash plan · staging only');
        expect(summary.textContent).not.toContain('US open');
        expect(summary.textContent).toContain('1 blocked ticket (review only): SOFI');
        expect(summary.textContent).toContain('2 HOLD/WAIT decisions (no ticket): UBER, TSLA');
        expect(summary.textContent).not.toContain('all clear');
        // Cash stays optional: it is neither a ready nor a blocked ticket line.
        expect(summary.querySelectorAll('[data-summary-kind="live"], [data-summary-kind="staged"]')).toHaveLength(0);
        expect(root.querySelector('details summary').textContent).toContain('HOLD / WAIT (2)');
        expect(root.querySelector('details').textContent).toContain('No qualifying covered call');
    });

    it('explains staging during scheduled hours without assuming the market is closed', () => {
        const snapshot = structuredClone(run);
        snapshot.eligibility = {
            coverage: { truth: 'complete' },
            quote_freshness: { fresh: false },
            session: { state: 'holiday_shortened', reasons: ['Scheduled hours lack fresh broker quotes'] },
        };
        snapshot.next_actions.push({ ...snapshot.next_actions[0], verdict: 'DEPLOY_CASH', wheel_state: 'CASH' });
        renderNextActions(snapshot);
        const summary = document.getElementById('next-actions-summary').textContent;
        expect(summary).toContain('Scheduled hours lack fresh broker quotes');
        expect(summary).toContain('OpenD confirmation');
        expect(summary).toContain('1 staged ticket');
        expect(summary).toContain('Optional cash plan · staging only');
        expect(summary).not.toMatch(/US open|Session unconfirmed/);
    });

    it('counts idle cash and held positions together in both HOLD/WAIT totals', () => {
        const cash = { underlying: 'CASH', wheel_state: 'CASH', verdict: 'WAIT' };
        renderNextActions({ ...run, next_actions: [run.next_actions[2], cash] });
        expect(document.getElementById('next-actions-summary').textContent).toContain('2 HOLD/WAIT decisions (no ticket): UBER, CASH');
        expect(document.querySelector('details summary').textContent).toContain('HOLD / WAIT (2)');
    });

    it('does not endorse a blocked ticket when its published revision is unchanged', () => {
        const blocked = { ...run.next_actions[0], action_id: 'AA', eligibility: { mode: 'review_only' } };
        renderNextActions({ ...run, changes: { comparable: true, unchanged_count: 1 }, next_actions: [blocked] });
        expect(document.querySelector('[data-summary-kind="blocked"]').textContent).toBe('1 blocked ticket (review only): AA');
        expect(document.querySelector('.action-unchanged-badge')).toBeNull();
        expect(document.querySelector('.next-action-copy-btn').disabled).toBe(true);
    });

    it('names missing, partial and stale evidence instead of an all-clear', () => {
        renderNextActions(run);
        let evidence = document.querySelector('[data-evidence-level]');
        expect(evidence.dataset.evidenceLevel).toBe('missing');
        expect(evidence.textContent).toContain('server eligibility is missing');

        const partial = structuredClone(run);
        partial.eligibility = {
            coverage: { truth: 'partial', scanned: 1, total: 2, reasons: ['partial coverage (1/2 symbols; missing: TSLA) — copy blocked'] },
            quote_freshness: { fresh: false, stale_symbols: ['AA', 'TSLA'] },
            session: { state: 'open', reasons: [] },
        };
        renderNextActions(partial);
        evidence = document.querySelector('[data-evidence-level]');
        expect(evidence.dataset.evidenceLevel).toBe('partial');
        expect(evidence.textContent).toContain('partial coverage');
        expect(evidence.textContent).toContain('stale quotes: AA, TSLA');
        expect(evidence.textContent).not.toContain('all clear');

        const stale = structuredClone(run);
        stale.eligibility = {
            coverage: { truth: 'complete', scanned: 2, total: 2, reasons: [] },
            quote_freshness: { fresh: false, stale_symbols: [] },
            session: { state: 'open', reasons: [] },
        };
        renderNextActions(stale);
        evidence = document.querySelector('[data-evidence-level]');
        expect(evidence.dataset.evidenceLevel).toBe('stale');
        expect(evidence.textContent).toContain('quote freshness not confirmed');
    });

    it('says so when nothing can be compared yet', () => {
        const snapshot = structuredClone(run);
        snapshot.changes = { first_publication: true, new: [], changed: [], resolved: [], unchanged_count: 0 };
        renderNextActions(snapshot);
        expect(document.getElementById('next-actions-changes').textContent).toContain('First published run');
    });

    it('shows the ranking objective and honest evidence status', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => ({
            ok: true,
            json: async () => ({
                status: 'available',
                ranking: 'capital_velocity_per_day',
                objective: 'executable return on deployed capital per day',
                verdict: 'inconclusive',
                age_days: 12,
                sample: { oos_cohorts: 4, min_oos_cohorts: 8 },
                outcome: { excess_per_capital_day: -0.002 },
                reasons: ['only 4 out-of-sample resolved cohorts (need at least 8)'],
            }),
        })));
        renderNextActions(run);
        await flushPromises();
        const note = document.getElementById('next-actions-evidence');
        expect(note.textContent).toContain('Ranking evidence: inconclusive');
        expect(note.textContent).toContain('4/8 resolved out-of-sample cohorts');
        expect(note.textContent).toContain('simulated, after cost');
        expect(note.textContent).toContain('Ranking in use: executable return on deployed capital per day');
        vi.unstubAllGlobals();
    });

    it('reports missing evidence instead of a track record', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => ({
            ok: true,
            json: async () => ({
                status: 'no_evidence',
                objective: 'executable return on deployed capital per day',
                reasons: ['no replay report has been generated'],
            }),
        })));
        renderNextActions(run);
        await flushPromises();
        const note = document.getElementById('next-actions-evidence');
        expect(note.textContent).toContain('none yet');
        expect(note.textContent).toContain('no replay report has been generated');
        vi.unstubAllGlobals();
    });

    it('says a comparison is impossible when the previous run predates revision tracking', () => {
        const snapshot = structuredClone(run);
        snapshot.changes = {
            comparable: false,
            reason: 'the previous publication predates change tracking',
            new: [], changed: [], resolved: [], unchanged_count: 0,
        };
        renderNextActions(snapshot);
        const summary = document.getElementById('next-actions-changes');
        expect(summary.textContent).toContain('Cannot compare with the previous run');
        expect(summary.textContent).toContain('predates change tracking');
        expect(summary.textContent).toContain('Review the list below in full');
    });
});

describe('held-leg position line (read from the published run)', () => {
    const held = (position) => ({ underlying: 'AAPL', verdict: 'HOLD', position });

    it('shows credit vs mark with signed percent and dollars', () => {
        const line = positionLine(held({
            quantity: 2, entry_credit: 2.0, mark: 0.35, dte: 12, delta: 0.21, otm_pct: 6, roll_pressure: 18.4,
            days_to_earnings: 3,
        }));
        expect(line).toContain('short ×2');
        expect(line).toContain('12 DTE');
        expect(line).toContain('credit $2.00 → mark $0.35 (+83%, +$330)');
        expect(line).toContain('delta 0.21');
        expect(line).toContain('roll pressure 18');
        expect(line).toContain('earnings in 3d');
        // Marks are as of the last refresh, not live: the line says so.
        expect(line).toContain('as of the published run');
    });

    it('signs a loss as -$600, never $-600, and flags ITM', () => {
        const line = positionLine(held({ quantity: 1, entry_credit: 2.0, mark: 8.0, otm_pct: -4.5 }));
        expect(line).toContain('-$600');
        expect(line).not.toContain('$-600');
        expect(line).toContain('ITM 4.5%');
    });

    it('omits P&L when the mark is unknown rather than reporting a full win', () => {
        const line = positionLine(held({ quantity: 1, entry_credit: 2.0, mark: null }));
        expect(line).toContain('credit $2.00');
        expect(line).not.toContain('100%');
        expect(line).not.toContain('mark');
    });

    it('returns null for actions without a held leg', () => {
        expect(positionLine({ underlying: 'CASH', verdict: 'DEPLOY_CASH' })).toBeNull();
    });
});
