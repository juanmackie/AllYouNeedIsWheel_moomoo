import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../../frontend/static/js/dashboard/account.js', () => ({
  loadPortfolioData: vi.fn().mockResolvedValue(undefined),
}));

vi.mock('../../frontend/static/js/dashboard/top-recommendations.js', () => ({
  initializeTopRecommendations: vi.fn(),
  loadTopRecommendations: vi.fn().mockResolvedValue(undefined),
  isBackendGenerating: vi.fn().mockReturnValue(false),
}));

// dashboard-init statically imports these and reloads them on a published run
// (see reloadAllPanelsAfterPublish), so they are mocked here to track the
// fan-out deterministically.
vi.mock('../../frontend/static/js/dashboard/watchlist-panel.js', () => ({
  initWatchlistPanel: vi.fn(),
  loadWatchlist: vi.fn().mockResolvedValue(undefined),
}));

vi.mock('../../frontend/static/js/dashboard/run-strip.js', () => ({
  initRunStrip: vi.fn(),
  loadRunStrip: vi.fn().mockResolvedValue(undefined),
  renderRunStrip: vi.fn(),
  renderRunCommunicationError: vi.fn(),
}));

vi.mock('../../frontend/static/js/dashboard/growth-panel.js', () => ({
  renderGrowthPanel: vi.fn().mockResolvedValue(undefined),
}));

vi.mock('../../frontend/static/js/dashboard/outcome-panel.js', () => ({
  renderOutcomePanel: vi.fn().mockResolvedValue(undefined),
}));

vi.mock('../../frontend/static/js/dashboard/pnl-panel.js', () => ({
  renderPnlPanel: vi.fn().mockResolvedValue(undefined),
}));

vi.mock('../../frontend/static/js/dashboard/link-prompt.js', () => ({
  loadLinkPrompt: vi.fn().mockResolvedValue(undefined),
}));

vi.mock('../../frontend/static/js/dashboard/weekly-income.js', () => ({
  renderWeeklyIncome: vi.fn().mockResolvedValue(undefined),
}));

function setupDOM({ openDisclosures = [] } = {}) {
  const details = (id) => `<details id="${id}"${openDisclosures.includes(id) ? ' open' : ''}><summary>${id}</summary></details>`;
  document.body.innerHTML = `
    <main>
      <div class="content-container"></div>
    </main>
    <button id="refresh-filled-orders" type="button">Refresh weekly income</button>
    ${details('growth-area')}
    ${details('outcomes-area')}
    ${details('watchlist-area')}
  `;
}

function runFetch(runId) {
  return vi.fn(async (url) => {
    if (url === '/api/run/revision') {
      return { ok: true, json: async () => ({ revision: `${runId}|succeeded|publish|10`, run_id: runId }) };
    }
    if (url === '/api/run') {
      return {
        ok: true,
        json: async () => ({
          attempt: { state: 'succeeded' },
          snapshot: { tradeable: true, run: { run_id: runId, status: 'ready', market_state: 'open' } },
        }),
      };
    }
    return { ok: true, json: async () => ({}) };
  });
}

async function modules() {
  return {
    init: await import('../../frontend/static/js/dashboard/dashboard-init.js'),
    account: await import('../../frontend/static/js/dashboard/account.js'),
    recs: await import('../../frontend/static/js/dashboard/top-recommendations.js'),
    watchlist: await import('../../frontend/static/js/dashboard/watchlist-panel.js'),
    growth: await import('../../frontend/static/js/dashboard/growth-panel.js'),
    outcomes: await import('../../frontend/static/js/dashboard/outcome-panel.js'),
    pnl: await import('../../frontend/static/js/dashboard/pnl-panel.js'),
    weekly: await import('../../frontend/static/js/dashboard/weekly-income.js'),
    strip: await import('../../frontend/static/js/dashboard/run-strip.js'),
  };
}

describe('dashboard initialization', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers();
    setupDOM();
    global.fetch = vi.fn().mockResolvedValue({ ok: true, json: () => Promise.resolve({}) });
  });

  afterEach(async () => {
    // initializeDashboard starts the shared run-state poll; stop it so the
    // module-level poll state does not leak into the next test.
    const { stopRunStatePoll } = await import('../../frontend/static/js/dashboard/run-notifier.js');
    stopRunStatePoll();
    vi.restoreAllMocks();
    vi.useRealTimers();
    document.body.innerHTML = '';
    delete global.fetch;
  });

  it('loads the visible desk at boot and leaves collapsed panels untouched', async () => {
    const m = await modules();

    await m.init.initializeDashboard();
    await vi.dynamicImportSettled?.();

    expect(m.account.loadPortfolioData).toHaveBeenCalledTimes(1);
    expect(m.recs.initializeTopRecommendations).toHaveBeenCalledTimes(1);
    expect(m.weekly.renderWeeklyIncome).toHaveBeenCalledTimes(1);
    expect(m.pnl.renderPnlPanel).toHaveBeenCalledTimes(1);
    // Collapsed disclosures cost no request until opened.
    expect(m.growth.renderGrowthPanel).not.toHaveBeenCalled();
    expect(m.outcomes.renderOutcomePanel).not.toHaveBeenCalled();
    expect(m.watchlist.loadWatchlist).not.toHaveBeenCalled();

    document.getElementById('refresh-filled-orders').click();
    expect(m.weekly.renderWeeklyIncome).toHaveBeenCalledTimes(2);
  });

  it('loads a collapsed panel once, the first time it is opened', async () => {
    const m = await modules();
    await m.init.initializeDashboard();

    const growth = document.getElementById('growth-area');
    growth.open = true;
    growth.dispatchEvent(new Event('toggle'));
    await Promise.resolve();
    growth.open = false;
    growth.dispatchEvent(new Event('toggle'));
    growth.open = true;
    growth.dispatchEvent(new Event('toggle'));
    await Promise.resolve();

    expect(m.growth.renderGrowthPanel).toHaveBeenCalledTimes(1);
    expect(m.outcomes.renderOutcomePanel).not.toHaveBeenCalled();
  });

  it('loads a disclosure that is already open at boot (deep link)', async () => {
    setupDOM({ openDisclosures: ['outcomes-area'] });
    const m = await modules();

    await m.init.initializeDashboard();

    expect(m.outcomes.renderOutcomePanel).toHaveBeenCalledTimes(1);
    expect(m.growth.renderGrowthPanel).not.toHaveBeenCalled();
  });

  it('starts recommendations and run-state polling before account data resolves', async () => {
    let releaseAccountLoad;
    const accountLoad = new Promise((resolve) => { releaseAccountLoad = resolve; });
    const m = await modules();
    m.account.loadPortfolioData.mockReturnValueOnce(accountLoad);
    global.fetch = runFetch('startup-run');

    const runNotifier = await import('../../frontend/static/js/dashboard/run-notifier.js');
    const startPoll = vi.spyOn(runNotifier, 'startRunStatePoll');

    const initialization = m.init.initializeDashboard();
    await Promise.resolve();

    expect(m.recs.initializeTopRecommendations).toHaveBeenCalledTimes(1);
    expect(m.strip.loadRunStrip).toHaveBeenCalledTimes(1);
    expect(startPoll).toHaveBeenCalledTimes(1);
    for (let i = 0; i < 20; i++) await Promise.resolve();
    expect(m.account.loadPortfolioData).toHaveBeenCalledTimes(1);
    expect(m.recs.loadTopRecommendations).toHaveBeenCalledWith(false);

    releaseAccountLoad();
    await initialization;
    expect(m.account.loadPortfolioData).toHaveBeenCalledTimes(2);
  });

  it('a published run reloads visible panels and only the disclosures that are open', async () => {
    // The poll uses real timers here so the immediate first fetch and the
    // fan-out microtasks settle deterministically.
    vi.useRealTimers();
    setupDOM({ openDisclosures: ['watchlist-area'] });
    const m = await modules();
    global.fetch = runFetch('run-xyz');

    await m.init.initializeDashboard();
    await vi.dynamicImportSettled?.();
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(m.recs.loadTopRecommendations).toHaveBeenCalledTimes(1);
    expect(m.recs.loadTopRecommendations).toHaveBeenCalledWith(false); // no-scan reload
    // Open at boot (1) + reloaded once by the publish fan-out (1):
    expect(m.watchlist.loadWatchlist).toHaveBeenCalledTimes(2);
    // Closed disclosures are not fetched by a publish:
    expect(m.growth.renderGrowthPanel).not.toHaveBeenCalled();
    expect(m.outcomes.renderOutcomePanel).not.toHaveBeenCalled();
    // Visible panel loaded at init and reloaded once by the fan-out:
    expect(m.account.loadPortfolioData).toHaveBeenCalledTimes(2);
    expect(m.strip.renderRunStrip).toHaveBeenCalled();
    // A publish never POSTs a refresh (a viewer refresh must not roll into a
    // broker scan / order path):
    const posted = global.fetch.mock.calls.filter(([u]) => typeof u === 'string' && u.includes('/refresh'));
    expect(posted).toHaveLength(0);
  });

  it('a disclosure closed during a publish reloads when it is next opened', async () => {
    vi.useRealTimers();
    const m = await modules();
    global.fetch = runFetch('run-abc');

    await m.init.initializeDashboard();
    await new Promise((resolve) => setTimeout(resolve, 50));
    // Publish happened while closed: nothing fetched.
    expect(m.growth.renderGrowthPanel).not.toHaveBeenCalled();

    const growth = document.getElementById('growth-area');
    growth.open = true;
    growth.dispatchEvent(new Event('toggle'));
    await Promise.resolve();

    expect(m.growth.renderGrowthPanel).toHaveBeenCalledTimes(1);
  });
});
