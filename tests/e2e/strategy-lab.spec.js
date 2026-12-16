/**
 * Strategy lab journey: explicit scan → three research lanes, no copy surface.
 *
 * Exercises the REAL frontend and the REAL POST /api/strategies/scan route.
 * The fixture server stubs the service at the broker boundary, exactly where
 * the app would read Moomoo chains.
 */
import { test, expect } from '@playwright/test';
import { startFixtureServer } from './server.js';

const PORT = 8108;
test.use({ baseURL: `http://127.0.0.1:${PORT}` });

let server;
test.beforeAll(async () => {
    server = await startFixtureServer(PORT);
});
test.afterAll(async () => {
    await server?.close();
});
test.beforeEach(async () => {
    await server.reset();
});

test('strategy lab renders the three lanes on demand and stays research-only', async ({ page }) => {
    await server.publish('complete_closed');
    await page.goto('/');

    const section = page.locator('#strategy-lab-section');
    await expect(section).toBeVisible();
    await expect(page.locator('#strategy-lab-state')).toContainText('Not scanned yet');
    await expect(page.locator('#strategy-lab-lanes .strategy-lab__lane')).toHaveCount(0);

    await page.locator('#strategy-lab-scan').click();

    await expect(page.locator('#strategy-lab-lanes .strategy-lab__lane')).toHaveCount(3);
    await expect(section).toContainText('Index/ETF iron condor');
    await expect(section).toContainText('SPX');
    await expect(section).toContainText('$318.75 credit');
    await expect(section).toContainText('28.4%');
    await expect(section).toContainText('+4.6 pts');
    await expect(section).toContainText('Momentum gamma');
    await expect(section).toContainText('SPY');
    await expect(section).toContainText('Far-OTM lotto');
    await expect(section).toContainText('NVDA');
    await expect(page.locator('#strategy-lab-state')).toContainText('3 research signal(s)');
    await expect(page.locator('#strategy-lab-state')).toContainText('nothing was ordered');

    // The section is signal-only: no ticket/copy/order control appears.
    await expect(section.locator('.copy-ticket-btn')).toHaveCount(0);
    await expect(section.locator('button')).toHaveCount(1);
    await expect(section.locator('button:has-text("Place Order")')).toHaveCount(0);
});

test('strategy lab stacks on a narrow screen without horizontal overflow', async ({ page }) => {
    await page.setViewportSize({ width: 360, height: 900 });
    await server.publish('complete_closed');
    await page.goto('/');

    await page.locator('#strategy-lab-scan').click();
    await expect(page.locator('#strategy-lab-lanes .strategy-lab__lane')).toHaveCount(3);

    const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(1);
});
