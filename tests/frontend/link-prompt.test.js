import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../frontend/static/js/dashboard/api-run.js', () => ({
  fetchLinkSuggestions: vi.fn(),
  markRecommendationTaken: vi.fn(),
}));

import { fetchLinkSuggestions, markRecommendationTaken } from '../../frontend/static/js/dashboard/api-run.js';
import { loadLinkPrompt } from '../../frontend/static/js/dashboard/link-prompt.js';

const suggestion = {
  run_id: 'run-1',
  recommendation: { ticker: 'AAPL', option_type: 'PUT', expiration: '20261218', strike: 150 },
  traded: { ticker: 'AAPL', option_type: 'PUT', expiration: '20261218', strike: 145 },
};

describe('link prompt', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    document.body.innerHTML = '<div id="link-prompt" hidden></div>';
  });

  it('stays hidden when nothing needs confirming', async () => {
    fetchLinkSuggestions.mockResolvedValue([]);
    await loadLinkPrompt();
    expect(document.getElementById('link-prompt').hidden).toBe(true);
  });

  it('stays hidden, not misleadingly empty, when suggestions cannot be read', async () => {
    fetchLinkSuggestions.mockRejectedValue(new Error('down'));
    vi.spyOn(console, 'error').mockImplementation(() => {});
    await loadLinkPrompt();
    expect(document.getElementById('link-prompt').hidden).toBe(true);
  });

  it('records only the confirmed link, with the traded contract, then clears the prompt', async () => {
    fetchLinkSuggestions.mockResolvedValueOnce([suggestion]).mockResolvedValueOnce([]);
    markRecommendationTaken.mockResolvedValue({ ok: true });
    await loadLinkPrompt();
    const root = document.getElementById('link-prompt');
    expect(root.hidden).toBe(false);
    expect(root.textContent).toContain('You sold AAPL 20261218 PUT 145.00');
    expect(markRecommendationTaken).not.toHaveBeenCalled(); // nothing is guessed

    root.querySelector('.link-prompt-confirm').click();
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(markRecommendationTaken).toHaveBeenCalledWith({
      run_id: 'run-1', ticker: 'AAPL', option_type: 'PUT', expiration: '20261218', strike: 150,
      traded: suggestion.traded,
    });
    expect(root.hidden).toBe(true);
  });

  it('shows the reason and re-enables the button when recording fails', async () => {
    fetchLinkSuggestions.mockResolvedValue([suggestion]);
    markRecommendationTaken.mockRejectedValue(new Error('Contract is not in that run\'s shortlist'));
    await loadLinkPrompt();
    const button = document.querySelector('.link-prompt-confirm');
    button.click();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(document.getElementById('link-prompt').textContent).toContain('Not recorded');
    expect(button.disabled).toBe(false);
  });
});
