/**
 * Compact single-request loading banners for dashboard panels
 * (Top Recommendations). Extracted from the retired options table.
 */
import { escapeHtml as sanitize } from '../utils/formatters.js';

/**
 * Insert a compact loading banner inside a panel's container.
 * The banner sits at the top of the section and does not block other panels.
 * @param {string} containerId - ID of the container element to insert into
 * @param {string} message - Loading message text
 * @returns {string} The banner element id (for later updates)
 */
export function showPanelLoading(containerId, message) {
    const container = document.getElementById(containerId);
    if (!container) return null;

    // Remove any existing panel progress banner
    const existing = container.querySelector('.panel-progress-banner');
    if (existing) existing.remove();

    const bannerId = `${containerId}-progress`;
    const banner = document.createElement('div');
    banner.id = bannerId;
    banner.className = 'panel-progress-banner alert alert-info py-2 px-3 mb-0 d-flex align-items-center gap-inline-3';
    banner.innerHTML = `
        <div class="spinner-border spinner-border-sm text-primary flex-shrink-0" role="status"></div>
        <span class="small fw-semibold flex-grow-1" id="${bannerId}-text">${sanitize(message)}</span>
    `;

    // Insert at the top of the container (before any content/state elements)
    container.insertBefore(banner, container.firstChild);
    return bannerId;
}

/**
 * Finish a panel loading banner: show a brief "done" state then remove.
 * @param {string} bannerId - The banner element id returned by showPanelLoading
 * @param {string} [doneMessage] - Optional completion message (default: 'Complete')
 */
export function finishPanelLoading(bannerId, doneMessage = 'Complete') {
    const banner = document.getElementById(bannerId);
    if (!banner) return;

    banner.className = 'panel-progress-banner alert alert-success py-2 px-3 mb-0 d-flex align-items-center gap-inline-3';
    banner.innerHTML = `
        <i class="bi bi-check-circle-fill text-success flex-shrink-0"></i>
        <span class="small fw-semibold flex-grow-1">${sanitize(doneMessage)}</span>
    `;
    setTimeout(() => {
        banner.remove();
    }, 2000);
}

/**
 * Fail a panel loading banner with an error message. Keeps the banner visible.
 * @param {string} bannerId - The banner element id returned by showPanelLoading
 * @param {string} errorMessage - Error message to display
 */
export function failPanelLoading(bannerId, errorMessage) {
    const banner = document.getElementById(bannerId);
    if (!banner) return;

    banner.className = 'panel-progress-banner alert alert-danger py-2 px-3 mb-0 d-flex align-items-center gap-inline-3';
    banner.innerHTML = `
        <i class="bi bi-exclamation-triangle-fill text-danger flex-shrink-0"></i>
        <span class="small fw-semibold flex-grow-1">${sanitize(errorMessage)}</span>
    `;
}
