import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

import { initializeStrategyLab, renderStrategyLab, runStrategyScan } from '../../frontend/static/js/dashboard/strategy-lab.js';

function setupDOM() {
    document.body.innerHTML = `
        <section id="strategy-lab-section">
            <small id="strategy-lab-meta" class="text-muted d-none"></small>
            <button id="strategy-lab-scan" type="button">Run strategy scan</button>
            <p id="strategy-lab-state">Not scanned yet.</p>
            <div id="strategy-lab-diagnostics" class="alert d-none"></div>
            <div id="strategy-lab-lanes"></div>
        </section>
    `;
}

function condorSignal() {
    return {
        status: 'signal',
        strategy: 'condor',
        ticker: 'SPX',
        source: 'moomoo',
        security_type: 'index',
        settlement: 'cash',
        spot: 7610,
        expiration: '2026-12-02',
        dte: 1,
        legs: [
            { action: 'BUY', right: 'PUT', strike: 7555, price: 0.1 },
            { action: 'SELL', right: 'PUT', strike: 7570, price: 1.6 },
            { action: 'SELL', right: 'CALL', strike: 7660, price: 1.8 },
            { action: 'BUY', right: 'CALL', strike: 7675, price: 0.1125 },
        ],
        width: 15,
        credit_per_contract: 318.75,
        max_loss_per_contract: 1181.25,
        return_on_risk: 0.2698,
        ror_per_day: 0.2698,
        risk_reward: 3.7059,
        breakeven_low: 7566.81,
        breakeven_high: 7663.19,
        chain_context: { put_call_oi_ratio: 1.15, skew_pts: 4.6, atm_iv: 0.284 },
        quote_fetched_at_utc: '2026-12-01T15:00:05+00:00',
    };
}

function payload(overrides = {}) {
    return {
        success: true,
        research_only: true,
        source: 'moomoo',
        generated_at: '2026-12-01T15:00:10+00:00',
        session: { market_open: false },
        universe: { group_name: 'My Watchlist', status: 'ok', count: 4 },
        strategies: [
            {
                key: 'condor',
                scanned: 1,
                signals: [condorSignal()],
                more_count: 0,
                skipped: [{ ticker: 'NVDA', reason_code: 'not_index', reason: 'not a broker-verified index/ETF' }],
                no_signal_reason: '',
            },
            {
                key: 'momentum_gamma',
                scanned: 2,
                signals: [
                    {
                        status: 'signal',
                        strategy: 'momentum_gamma',
                        ticker: 'SPY',
                        direction: 'up',
                        expiration: '2026-12-02',
                        dte: 1,
                        right: 'CALL',
                        strike: 755,
                        ask: 4.3,
                        cost_per_contract: 430,
                        delta: 0.34,
                        gamma_per_dollar: 0.000279,
                        implied_volatility: 0.31,
                        breakeven: 759.3,
                        move_to_breakeven_pct: 0.43,
                        day_change_pct: 1.35,
                        open_interest: 500,
                        volume: 25,
                        quote_fetched_at_utc: '2026-12-01T15:00:05+00:00',
                    },
                ],
                more_count: 2,
                skipped: [{ ticker: 'AAPL', reason_code: 'no_move', reason: 'last move -0.20% is below 1.0%' }],
                no_signal_reason: '',
            },
            {
                key: 'lotto',
                scanned: 1,
                signals: [
                    {
                        status: 'signal',
                        strategy: 'lotto',
                        ticker: 'NVDA',
                        expiration: '2026-12-06',
                        dte: 5,
                        right: 'CALL',
                        strike: 200,
                        ask: 0.14,
                        cost_per_contract: 14,
                        delta: 0.02,
                        breakeven: 200.14,
                        move_to_breakeven_pct: 16.23,
                        drawdown_pct: 26.89,
                        range_position: 0.53,
                        open_interest: 500,
                        volume: 10,
                        quote_fetched_at_utc: '2026-12-01T15:00:05+00:00',
                    },
                ],
                more_count: 0,
                skipped: [],
                no_signal_reason: '',
            },
        ],
        diagnostics: [],
        ...overrides,
    };
}

function respond(body, { ok = true, status = 200 } = {}) {
    return { ok, status, json: async () => body };
}

describe('strategy lab panel', () => {
    beforeEach(() => {
        setupDOM();
        vi.stubGlobal('fetch', vi.fn());
    });

    afterEach(() => {
        document.body.innerHTML = '';
        vi.unstubAllGlobals();
        vi.restoreAllMocks();
    });

    it('does not scan until the owner asks', () => {
        initializeStrategyLab();
        expect(globalThis.fetch).not.toHaveBeenCalled();
        expect(document.getElementById('strategy-lab-state').textContent).toContain('Not scanned yet');
    });

    it('posts the explicit scan and renders all three lanes', async () => {
        globalThis.fetch.mockResolvedValue(respond(payload()));
        initializeStrategyLab();
        document.getElementById('strategy-lab-scan').click();

        await vi.waitFor(() => {
            expect(document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane')).toHaveLength(3);
        });

        expect(globalThis.fetch).toHaveBeenCalledTimes(1);
        const [url, options] = globalThis.fetch.mock.calls[0];
        expect(url).toBe('/api/strategies/scan');
        expect(options.method).toBe('POST');

        const lanes = document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane');
        expect(lanes[0].textContent).toContain('Index/ETF iron condor');
        expect(lanes[0].textContent).toContain('SPX');
        expect(lanes[0].textContent).toContain('$318.75 credit');
        expect(lanes[0].textContent).toContain('$1,181.25 max loss');
        expect(lanes[0].textContent).toContain('SELL 7570P @ 1.6');
        expect(lanes[0].textContent).toContain('28.4%');
        expect(lanes[0].textContent).toContain('+4.6 pts');
        expect(lanes[0].textContent).toContain('1.15');
        expect(lanes[1].textContent).toContain('SPY');
        expect(lanes[1].textContent).toContain('31.0%');
        expect(lanes[1].textContent).toContain('CALL 755');
        expect(lanes[1].textContent).toContain('+2 more');
        expect(lanes[2].textContent).toContain('NVDA');
        expect(lanes[2].textContent).toContain('26.9% off the 52-week high');

        expect(document.getElementById('strategy-lab-state').textContent).toContain('3 research signal(s)');
        expect(document.getElementById('strategy-lab-state').textContent).toContain('nothing was ordered');
        const meta = document.getElementById('strategy-lab-meta');
        expect(meta.classList.contains('d-none')).toBe(false);
        expect(meta.textContent).toContain('My Watchlist');
    });

    it('has no copy or order control in the research section', () => {
        renderStrategyLab(payload());
        expect(document.querySelectorAll('#strategy-lab-section .copy-ticket-btn')).toHaveLength(0);
        expect(document.querySelectorAll('#strategy-lab-section button')).toHaveLength(1);
        expect(document.getElementById('strategy-lab-scan').textContent).toContain('Run strategy scan');
    });

    it('shows a named empty reason plus skipped symbols', () => {
        const empty = payload();
        empty.strategies[0] = {
            key: 'condor',
            scanned: 0,
            signals: [],
            more_count: 0,
            skipped: [{ ticker: 'AAPL', reason_code: 'not_index', reason: 'not a broker-verified index/ETF' }],
            no_signal_reason: 'No broker-verified index or ETF underlying is in the Moomoo watchlist group.',
        };
        renderStrategyLab(empty);
        const lane = document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane')[0];
        expect(lane.textContent).toContain('No broker-verified index or ETF underlying');
        expect(lane.textContent).toContain('1 symbol(s) without a signal');
        expect(lane.textContent).toContain('AAPL — not a broker-verified index/ETF');
    });

    it('renders API-fed text as text, never markup', () => {
        const hostile = payload();
        hostile.strategies[0].skipped[0].reason = '<img src=x onerror=alert(1)>';
        renderStrategyLab(hostile);
        const lane = document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane')[0];
        expect(lane.querySelector('img')).toBeNull();
        expect(lane.textContent).toContain('<img src=x onerror=alert(1)>');
    });

    it('reports a failed scan and re-enables the button', async () => {
        globalThis.fetch.mockResolvedValue(respond({ success: false, error: 'OpenD is not reachable' }, { ok: false, status: 503 }));
        initializeStrategyLab();
        const button = document.getElementById('strategy-lab-scan');

        await runStrategyScan();

        expect(document.getElementById('strategy-lab-state').textContent).toContain('OpenD is not reachable');
        expect(document.getElementById('strategy-lab-state').textContent).toContain('Nothing was changed');
        expect(button.disabled).toBe(false);
        expect(document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane')).toHaveLength(0);
    });

    it('names retained previous results after a failed re-scan', async () => {
        renderStrategyLab(payload());
        globalThis.fetch.mockResolvedValue(respond({ success: false, error: 'Rate limit exceeded' }, { ok: false, status: 429 }));

        await runStrategyScan();

        expect(document.getElementById('strategy-lab-state').textContent).toContain('Showing the previous scan results');
        expect(document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane')).toHaveLength(3);
    });

    it('renders missing chain context and IV as unavailable, never zero', () => {
        const missing = payload();
        missing.strategies[0].signals[0].chain_context = undefined;
        missing.strategies[1].signals[0].implied_volatility = null;
        renderStrategyLab(missing);
        const condor = document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane')[0];
        const momentum = document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane')[1];
        const lotto = document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane')[2];
        expect(condor.textContent).toContain('ATM IV—');
        expect(condor.textContent).toContain('25-delta skew (put minus call)—');
        expect(condor.textContent).toContain('Put/call open interest—');
        expect(momentum.textContent).toContain('Implied volatility—');
        expect(lotto.textContent).toContain('Implied volatility—');
    });

    it('renders unknown open interest as unavailable, never zero', () => {
        const unknown = payload();
        unknown.strategies[1].signals[0].open_interest = null;
        unknown.strategies[1].signals[0].volume = null;
        renderStrategyLab(unknown);
        const lane = document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane')[1];
        expect(lane.textContent).toContain('Open interest / volume— / —');
        expect(lane.textContent).not.toContain('0 / 0');
    });

    it('stamps older quotes with their date', () => {
        const stale = payload();
        const yesterday = new Date(Date.now() - 24 * 60 * 60 * 1000).toISOString();
        stale.strategies[2].signals[0].quote_fetched_at_utc = yesterday;
        renderStrategyLab(stale);
        const lotto = document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane')[2];
        expect(lotto.textContent).toContain(`Moomoo quote ${yesterday.slice(0, 10)} ${yesterday.slice(11, 19)}Z`);
    });

    it('keeps same-day quote stamps compact', () => {
        const fresh = payload();
        const now = new Date().toISOString();
        fresh.strategies[2].signals[0].quote_fetched_at_utc = now;
        renderStrategyLab(fresh);
        const lotto = document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane')[2];
        expect(lotto.textContent).toContain(`Moomoo quote ${now.slice(11, 19)}Z`);
        expect(lotto.textContent).not.toContain(now.slice(0, 10));
    });

    it('surfaces diagnostics without dropping the lanes', () => {
        renderStrategyLab(payload({ diagnostics: ['Moomoo returned no usable price snapshot for the watchlist.'] }));
        const diagnostics = document.getElementById('strategy-lab-diagnostics');
        expect(diagnostics.classList.contains('d-none')).toBe(false);
        expect(diagnostics.textContent).toContain('no usable price snapshot');
        expect(document.querySelectorAll('#strategy-lab-lanes .strategy-lab__lane')).toHaveLength(3);
    });
});
