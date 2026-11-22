/**
 * Portfolio and earnings API module
 * Split from api.js (F041)
 */
import { showAlert } from '../utils/alerts.js';
import { readJsonSafely, isOpenDUnavailable, setConnectionStatusFromPayload, clearUnavailableStatus, isRealAccountUnavailableError } from './api-core.js';

export async function fetchAccountData() {
    try {
        const response = await fetch('/api/portfolio');
        const payload = await readJsonSafely(response);
        if (!response.ok) {
            if (isOpenDUnavailable(payload)) {
                setConnectionStatusFromPayload(payload);
                return null;
            }
            throw new Error(payload?.error || `HTTP error ${response.status}`);
        }
        clearUnavailableStatus();
        return payload;
    } catch (error) {
        console.error('Error fetching account data:', error);
        if (!isRealAccountUnavailableError(error)) {
            showAlert(`Error fetching account data: ${error.message}`, 'danger');
        }
        return null;
    }
}

export async function fetchWeeklyOptionIncome() {
    try {
        const response = await fetch('/api/portfolio/weekly-income');
        const payload = await readJsonSafely(response);
        if (!response.ok) {
            if (isOpenDUnavailable(payload)) {
                setConnectionStatusFromPayload(payload);
                return {
                    positions: [],
                    total_income: 0,
                    positions_count: 0,
                    open_short_positions_count: 0,
                    open_short_contracts_count: 0,
                    open_short_total_income: 0,
                    error: payload?.error || 'OpenD unavailable'
                };
            }
            throw new Error(payload?.error || `HTTP error ${response.status}`);
        }
        clearUnavailableStatus();
        return payload;
    } catch (error) {
        console.error('Error fetching weekly option income:', error);
        if (!isRealAccountUnavailableError(error)) {
            showAlert(`Error fetching weekly income data: ${error.message}`, 'danger');
        }
        return {
            positions: [],
            total_income: 0,
            positions_count: 0,
            open_short_positions_count: 0,
            open_short_contracts_count: 0,
            open_short_total_income: 0,
            error: error.message
        };
    }
}

export async function fetchEarningsStatus() {
    try {
        const response = await fetch('/api/earnings/status');
        return await readJsonSafely(response);
    } catch (error) {
        console.error('Error fetching earnings status:', error);
        return null;
    }
}

export async function refreshAllEarnings() {
    try {
        const response = await fetch('/api/earnings/refresh', { method: 'POST', headers: { 'Content-Type': 'application/json' } });
        return await readJsonSafely(response);
    } catch (error) {
        console.error('Error refreshing all earnings:', error);
        throw error;
    }
}
