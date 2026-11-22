/**
 * Fill-to-pick prompt above Next Actions.
 *
 * A short fill that matches a recently published pick (same ticker and side,
 * within the suggestion window) is offered for confirmation. Nothing is guessed
 * or recorded here: the owner confirms each link, which is the same
 * owner-recorded link the Outcomes panel writes (POST /api/run/taken).
 */
import { fetchLinkSuggestions, markRecommendationTaken } from './api-run.js';

const ROOT_ID = 'link-prompt';

function label(contract = {}) {
    const strike = Number(contract.strike);
    const type = String(contract.option_type || '').toUpperCase();
    return `${String(contract.ticker || '').toUpperCase()} ${String(contract.expiration || '')} ${type} ${Number.isFinite(strike) ? strike.toFixed(2) : '?'}`;
}

function line(suggestion, onConfirmed) {
    const row = document.createElement('div');
    row.className = 'd-flex flex-wrap align-items-center gap-2 mb-1';
    const text = document.createElement('span');
    text.className = 'small';
    text.textContent = `You sold ${label(suggestion.traded)} — was this the pick ${label(suggestion.recommendation)}?`;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn-outline-primary btn-sm link-prompt-confirm';
    button.textContent = 'Confirm link';
    const status = document.createElement('span');
    status.className = 'small text-danger';
    status.setAttribute('role', 'status');
    button.addEventListener('click', async () => {
        button.disabled = true;
        status.textContent = '';
        try {
            const { recommendation, traded, run_id: runId } = suggestion;
            await markRecommendationTaken({
                run_id: runId,
                ticker: recommendation.ticker,
                option_type: recommendation.option_type,
                expiration: recommendation.expiration,
                strike: recommendation.strike,
                traded,
            });
            await onConfirmed();
        } catch (err) {
            button.disabled = false;
            status.textContent = `Not recorded: ${err && err.message ? err.message : 'request failed'}`;
        }
    });
    row.append(text, button, status);
    return row;
}

/** Render the prompt, or clear it when there is nothing to confirm. */
export async function loadLinkPrompt() {
    const root = document.getElementById(ROOT_ID);
    if (!root) return;
    let suggestions;
    try {
        suggestions = await fetchLinkSuggestions();
    } catch (err) {
        console.error('Link prompt unavailable:', err);
        root.replaceChildren();
        root.hidden = true;
        return;
    }
    if (!suggestions.length) {
        root.replaceChildren();
        root.hidden = true;
        return;
    }
    const heading = document.createElement('p');
    heading.className = 'small fw-semibold mb-1';
    heading.textContent = `Confirm ${suggestions.length} trade ${suggestions.length === 1 ? 'link' : 'links'} so outcomes are attributed`;
    root.replaceChildren(heading, ...suggestions.slice(0, 5).map((s) => line(s, loadLinkPrompt)));
    root.hidden = false;
}
