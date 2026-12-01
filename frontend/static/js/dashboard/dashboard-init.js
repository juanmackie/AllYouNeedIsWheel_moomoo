/**
 * Dashboard initialization.
 *
 * The above-the-fold desk (run strip, next actions, signals, account, income,
 * P&L) loads at boot. Collapsed `<details>` panels load only when first
 * opened, and a publish reloads only the panels that are currently open.
 */
import { loadPortfolioData } from './account.js';
import { initializeTopRecommendations, loadTopRecommendations } from './top-recommendations.js';
import { initWatchlistPanel, loadWatchlist } from './watchlist-panel.js';
import { initRunStrip, loadRunStrip } from './run-strip.js';
import { startRunStatePoll, ensureRunStatePoll, onRunPublished } from './run-notifier.js';
import { renderGrowthPanel } from './growth-panel.js';
import { renderOutcomePanel } from './outcome-panel.js';
import { renderPnlPanel } from './pnl-panel.js';
import { renderWeeklyIncome } from './weekly-income.js';
import { loadLinkPrompt } from './link-prompt.js';
import { initializeSectionNavigation } from './section-navigation.js';
import { initializeStrategyLab } from './strategy-lab.js';

let signalPanelsInitialized = false;
let dashboardStartupInProgress = false;
let runPublishedDuringStartup = false;

// Collapsed disclosures: fetched on first open, refreshed on publish only
// while open. A closed panel is marked stale and reloads when next opened.
const DISCLOSURE_PANELS = [
    { id: 'growth-area', load: () => renderGrowthPanel() },
    { id: 'outcomes-area', load: () => renderOutcomePanel() },
    { id: 'watchlist-area', load: () => loadWatchlist() },
];
const loadedDisclosures = new Set();

function disclosureElement(panel) {
    return document.getElementById(panel.id);
}

function loadDisclosure(panel) {
    loadedDisclosures.add(panel.id);
    return reloadPanel(panel.load);
}

function initializeLazyDisclosures() {
    for (const panel of DISCLOSURE_PANELS) {
        const el = disclosureElement(panel);
        if (!el || el.dataset.lazyBound) continue;
        el.dataset.lazyBound = 'true';
        el.addEventListener('toggle', () => {
            if (el.open && !loadedDisclosures.has(panel.id)) void loadDisclosure(panel);
        });
        if (el.open) void loadDisclosure(panel);
    }
}

/**
 * Initialize primary signals immediately, then load account data.
 */
export async function initializeDashboard() {
    try {
        initializeSectionNavigation();
        if (!document.querySelector('.content-container')) {
            const mainContainer = document.querySelector('main .container') || document.querySelector('main');
            if (mainContainer) {
                const contentContainer = document.createElement('div');
                contentContainer.className = 'content-container';
                mainContainer.prepend(contentContainer);
            }
        }
        dashboardStartupInProgress = true;

        // Start the wheel shortlist and operational state as soon as the DOM
        // is ready. Account diagnostics can load independently.
        initWatchlistPanel();
        initRunStrip();
        initializeTopRecommendations();
        initializeStrategyLab();
        void Promise.resolve(loadRunStrip()).catch((error) => {
            console.error('Initial run strip load failed:', error);
        });
        initializeSignalPanels();
        initializeLazyDisclosures();

        // Register consumers and controls before the immediate shared poll.
        // The poll starts before any broker-backed panel is awaited.
        onRunPublished(handleRunPublished);
        startRunStatePoll();
        const runRefreshBtn = document.getElementById('run-refresh-btn');
        if (runRefreshBtn && !runRefreshBtn.dataset.viewerBound) {
            runRefreshBtn.dataset.viewerBound = 'true';
            runRefreshBtn.addEventListener('click', () => ensureRunStatePoll());
        }

        try {
            await loadPortfolioData();
        } catch (error) { console.error('Account load error:', error); }
    } catch (error) {
        console.error('Dashboard initialization error:', error);
    } finally {
        dashboardStartupInProgress = false;
        if (runPublishedDuringStartup) {
            runPublishedDuringStartup = false;
            void reloadSecondaryPanelsAfterPublish();
        }
    }
}

function handleRunPublished() {
    if (dashboardStartupInProgress) {
        // Keep the primary shortlist current even if a secondary broker read
        // stalls. Defer the remaining fan-out to avoid duplicate account
        // reads while startup requests are still in flight.
        void reloadPanel(() => loadTopRecommendations(false));
        runPublishedDuringStartup = true;
        return;
    }
    void reloadAllPanelsAfterPublish();
}

/**
 * P1b publish fan-out: a newly published immutable run causes an explicit
 * reload of every visible panel via read-only fetches. Each reload runs in its
 * own promise so one panel's failure cannot blank the rest of the screen, and
 * nothing here POSTs /api/run/refresh (a publish never re-triggers a scan).
 */
async function reloadAllPanelsAfterPublish() {
    await Promise.all([
        reloadPanel(() => loadTopRecommendations(false)),
        ...secondaryPanelReloads(),
    ]);
}

async function reloadSecondaryPanelsAfterPublish() {
    await Promise.all(secondaryPanelReloads());
}

function secondaryPanelReloads() {
    const reloads = [
        reloadPanel(() => loadRunStrip()),
        reloadPanel(() => loadPortfolioData()),
        reloadPanel(() => renderPnlPanel()),
        reloadPanel(() => renderWeeklyIncome()),
        reloadPanel(() => loadLinkPrompt()),
    ];
    for (const panel of DISCLOSURE_PANELS) {
        const el = disclosureElement(panel);
        if (el?.open) reloads.push(loadDisclosure(panel));
        else loadedDisclosures.delete(panel.id);
    }
    return reloads;
}

function reloadPanel(reload) {
    return Promise.resolve()
        .then(reload)
        .catch((err) => {
            console.error('Panel reload failed after publish:', err);
        });
}

/**
 * Load the signal panels rendered directly on the dashboard.
 */
function initializeSignalPanels() {
    if (signalPanelsInitialized) return;
    signalPanelsInitialized = true;

    void reloadPanel(() => renderWeeklyIncome());
    const refreshBtn = document.getElementById('refresh-filled-orders');
    if (refreshBtn && !refreshBtn.dataset.bound) {
        refreshBtn.dataset.bound = 'true';
        refreshBtn.addEventListener('click', () => renderWeeklyIncome());
    }
    void reloadPanel(() => renderPnlPanel());
    void reloadPanel(() => loadLinkPrompt());
}

// Bootstrap dashboard on page load. This module is loaded as a deferred module
// script, which runs after parsing but BEFORE DOMContentLoaded — so the listener
// is registered in time for the boot. (In jsdom/vitest the event has already
// fired, so importing this module in tests never auto-boots the dashboard, and
// no `readyState` guard is needed or wanted: guarding on 'loading' would skip
// the boot in a real browser.)
document.addEventListener('DOMContentLoaded', () => {
    initializeDashboard().catch((err) => {
        console.error('Dashboard initialization failed:', err);
    });
});
