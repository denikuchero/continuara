import { chromium } from 'playwright';

const baseURL = process.env.CONTINUARA_E2E_URL;
const output = process.env.CONTINUARA_SCREENSHOT || '/output/continuara-home.png';
const token = process.env.CONTINUARA_E2E_TOKEN;
const view = process.env.CONTINUARA_VIEW;
if (!baseURL) throw new Error('CONTINUARA_E2E_URL is required');

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1440, height: 1050 }, deviceScaleFactor: 1 });
if (token) await page.addInitScript(value => sessionStorage.setItem('cmh_token', value), token);
await page.goto(baseURL, { waitUntil: 'networkidle' });
if (view) {
  await page.locator(`[data-view="${view}"]`).click();
  await page.waitForTimeout(400);
}
await page.screenshot({ path: output, fullPage: true });
await browser.close();
console.log(`Visual review screenshot: ${output}`);
