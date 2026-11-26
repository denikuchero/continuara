import { chromium } from 'playwright';

const baseURL = process.env.CONTINUARA_E2E_URL;
const token = process.env.CONTINUARA_E2E_TOKEN;
if (!baseURL || !token) throw new Error('CONTINUARA_E2E_URL and CONTINUARA_E2E_TOKEN are required');
const browser = await chromium.launch({headless: true});
const page = await browser.newPage();
const errors = [];
page.on('pageerror', error => errors.push(String(error)));
try {
  await page.addInitScript(value => sessionStorage.setItem('cmh_token', value), token);
  await page.goto(baseURL, {waitUntil: 'networkidle'});
  const enterProject = page.locator('[data-enter-project]').first();
  if (await enterProject.isVisible()) await enterProject.click();
  await page.locator('[data-view="documentation"]').click();
  await page.getByRole('heading', {name: 'Знания проекта'}).waitFor();
  await page.locator('#documentation-tree').waitFor();
  if (errors.length) throw new Error(`page errors: ${errors.join('; ')}`);
  console.log('Production Knowledge Workspace browser smoke passed');
} finally {
  await browser.close();
}
