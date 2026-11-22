/**
 * Account module for handling portfolio data
 * Manages account summary and positions display
 */
import { fetchAccountData, fetchEarningsStatus, refreshAllEarnings } from './api-portfolio.js';
import { showAlert } from '../utils/alerts.js';
import { formatCurrency, formatPercent } from '../utils/formatters.js';

// Store account data
let accountData = null;


function getOpenDStatus() {
    return window.appConnectionStatus || null;
}


function updateUnavailableAccountState() {
    accountData = null;
    updateDataStatusIndicator(true);

    const zeroValueIds = [
        'account-value',
        'cash-balance',
        'excess-liquidity',
        'initial-margin'
    ];

    zeroValueIds.forEach((id) => {
        const element = document.getElementById(id);
        if (element) {
            element.textContent = '—';
        }
    });

    const leveragePercentageElement = document.getElementById('leverage-percentage');
    if (leveragePercentageElement) {
        leveragePercentageElement.textContent = '—';
    }

    const leverageBar = document.getElementById('leverage-bar');
    if (leverageBar) {
        leverageBar.style.width = '0%';
        leverageBar.setAttribute('aria-valuenow', '0');
        leverageBar.className = 'progress-bar bg-secondary';
    }
}

/**
 * Update account summary display
 */
function updateAccountSummary() {
    if (!accountData) return;

    // Update the data status indicator
    updateDataStatusIndicator(accountData.is_frozen);

    // Update account value
    const accountValueElement = document.getElementById('account-value');
    if (accountValueElement) {
        accountValueElement.textContent = formatCurrency(accountData.account_value || 0);
    }

    // Update cash balance
    const cashBalanceElement = document.getElementById('cash-balance');
    if (cashBalanceElement) {
        cashBalanceElement.textContent = formatCurrency(accountData.available_cash || accountData.cash_balance || 0);
    }

    // Update new margin metrics

    // Excess Liquidity
    const excessLiquidityElement = document.getElementById('excess-liquidity');
    if (excessLiquidityElement) {
        excessLiquidityElement.textContent = formatCurrency(accountData.excess_liquidity || 0);
    }

    // Initial Margin
    const initialMarginElement = document.getElementById('initial-margin');
    if (initialMarginElement) {
        initialMarginElement.textContent = formatCurrency(accountData.initial_margin || 0);
    }

    // Leverage Percentage
    const leveragePercentageElement = document.getElementById('leverage-percentage');
    if (leveragePercentageElement) {
        leveragePercentageElement.textContent = formatPercent(accountData.leverage_percentage || 0);
    }

    // Update the leverage progress bar
    const leverageBar = document.getElementById('leverage-bar');
    if (leverageBar) {
        const leveragePercentage = accountData.leverage_percentage || 0;

        // Set the width of the progress bar
        leverageBar.style.width = `${Math.min(100, leveragePercentage)}%`;
        leverageBar.setAttribute('aria-valuenow', Math.min(100, leveragePercentage));

        // Update the color based on leverage level
        if (leveragePercentage < 30) {
            leverageBar.className = 'progress-bar bg-success'; // Low leverage - green
        } else if (leveragePercentage < 60) {
            leverageBar.className = 'progress-bar bg-warning'; // Medium leverage - yellow
        } else {
            leverageBar.className = 'progress-bar bg-danger';  // High leverage - red
        }
    }
}

/**
 * Load portfolio data from API
 */
async function loadPortfolioData() {
    try {
        // Fetch account data
        accountData = await fetchAccountData();
        if (accountData) {
            updateAccountSummary();
        } else {
            updateUnavailableAccountState();
        }
    } catch (error) {
        console.error('Error loading portfolio data:', error);
        showAlert('Error loading portfolio data. Please check your connection to moomoo OpenD.', 'danger');
        updateUnavailableAccountState();
    }
}

/**
 * Update the data status indicator
 * @param {boolean} isFrozen - Whether the data is frozen (true) or real-time (false)
 */
function updateDataStatusIndicator(isFrozen) {
    const dataStatusIndicator = document.getElementById('data-status-indicator');
    const dataStatusIconContainer = document.getElementById('data-status-icon');
    const dataUpdateTime = document.getElementById('data-update-time');

    if (!dataStatusIndicator || !dataStatusIconContainer || !dataUpdateTime) return;

    const dataStatusIcon = dataStatusIconContainer.querySelector('i');
    if (!dataStatusIcon) return;

    // Get current time for the update timestamp
    const now = new Date();
    const timeString = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    dataUpdateTime.textContent = `Updated ${timeString}`;

    const opendStatus = getOpenDStatus();
    if (opendStatus && opendStatus.status && opendStatus.status !== 'connected') {
        dataStatusIndicator.setAttribute('title', opendStatus.message || 'OpenD is unavailable');

        if (opendStatus.status === 'login_required') {
            dataStatusIndicator.className = 'badge bg-warning text-dark';
            dataStatusIndicator.textContent = 'LOGIN REQUIRED';
            dataStatusIcon.className = 'bi bi-person-lock';
        } else if (opendStatus.status === 'unavailable') {
            dataStatusIndicator.className = 'badge bg-danger';
            dataStatusIndicator.textContent = 'OPEN OPEND';
            dataStatusIcon.className = 'bi bi-plug';
        } else {
            dataStatusIndicator.className = 'badge bg-secondary';
            dataStatusIndicator.textContent = 'CONNECTING';
            dataStatusIcon.className = 'bi bi-arrow-repeat';
        }
        return;
    }

    if (isFrozen) {
        // Frozen data state
        dataStatusIndicator.className = 'badge bg-warning text-dark';
        dataStatusIndicator.textContent = 'FROZEN DATA';
        dataStatusIndicator.setAttribute('title', 'Using frozen data because market is closed');

        // Change icon to snowflake
        dataStatusIcon.className = 'bi bi-snow';
    } else {
        // Real-time data state
        dataStatusIndicator.className = 'badge bg-success';
        dataStatusIndicator.textContent = 'REAL-TIME';
        dataStatusIndicator.setAttribute('title', 'Using real-time market data');

        // Change icon to lightning
        dataStatusIcon.className = 'bi bi-lightning-fill';
    }
}


document.addEventListener('opend-status-changed', () => {
    if (!accountData) {
        const indicator = document.getElementById('data-status-indicator');
        const icon = document.querySelector('#data-status-icon i');
        if (indicator) {
            indicator.className = 'badge bg-info';
            indicator.textContent = 'LOADING DATA';
        }
        if (icon) icon.className = 'bi bi-arrow-repeat';
    }
});

// Export functions

/**
 * Initialize Earnings UI monitoring and refresh
 */
function initEarningsUI() {
    const refreshBtn = document.getElementById('refresh-earnings-btn');
    if (refreshBtn) {
        refreshBtn.addEventListener('click', async () => {
            try {
                // Show loading state
                refreshBtn.disabled = true;
                const icon = refreshBtn.querySelector('i');
                if (icon) icon.className = 'bi bi-arrow-clockwise btn-spin';
                updateEarningsStatusIndicator('REFRESHING...');

                const result = await refreshAllEarnings();

                if (result && result.success) {
                    showAlert(`Successfully refreshed earnings for ${result.updated_count} symbols.`, 'success');
                } else {
                    showAlert('Failed to refresh earnings.', 'danger');
                }
            } catch (error) {
                showAlert('Error refreshing earnings: ' + error.message, 'danger');
            } finally {
                refreshBtn.disabled = false;
                const icon = refreshBtn.querySelector('i');
                if (icon) icon.className = 'bi bi-arrow-clockwise';
                updateEarningsStatus();
            }
        });
    }

    // Initial status check
    updateEarningsStatus();

    // Periodically update status (every 30 seconds)
    setInterval(updateEarningsStatus, 30000);
}

/**
 * Update the global earnings status indicator
 */
async function updateEarningsStatus() {
    const indicator = document.getElementById('earnings-status-indicator');
    if (!indicator) return;

    const data = await fetchEarningsStatus();
    if (data) {
        const provider = (data.provider && data.provider.alpha_vantage) || null;
        updateEarningsStatusIndicator(data.status.toUpperCase(), { provider });
    } else {
        updateEarningsStatusIndicator('UNKNOWN', { provider: null });
    }
}

/**
 * Update indicator UI. Renders the manual status plus a compact
 * Alpha Vantage provider state (status / quota / requests / cache age).
 * @param {string} statusText
 * @param {Object} extra
 */
function updateEarningsStatusIndicator(statusText, extra = {}) {
    const indicator = document.getElementById('earnings-status-indicator');
    if (!indicator) return;

    indicator.textContent = `EARNINGS: ${statusText}`;
    let badgeClass = 'bg-secondary';
    const provider = extra.provider || null;
    const statusParts = [statusText];

    if (provider) {
        statusParts.push(`AV:${provider.status || 'idle'}`);
        if (provider.requests_today != null && provider.daily_allowance != null) {
            statusParts.push(`${provider.requests_today}/${provider.daily_allowance}req`);
        }
        if (provider.cache_age_hours != null) {
            statusParts.push(`${provider.cache_age_hours}h`);
        }
        if (provider.error) {
            badgeClass = 'bg-danger';
        } else if (provider.status === 'quota') {
            badgeClass = 'bg-warning text-dark';
        }
    }

    if (statusText === 'RUNNING') {
        badgeClass = 'bg-success';
    } else if (statusText === 'REFRESHING...') {
        badgeClass = 'bg-info text-dark';
    }

    indicator.textContent = `EARNINGS: ${statusParts.join(' ')}`;
    indicator.title = provider && provider.error ? provider.error : 'Earnings provider status';
    indicator.className = `badge ${badgeClass}`;
}

export {
    formatCurrency,
    formatPercent,
    updateAccountSummary,
    loadPortfolioData,
    updateDataStatusIndicator
};

// Initialize Earnings UI
document.addEventListener('DOMContentLoaded', () => {
    initEarningsUI();
});
