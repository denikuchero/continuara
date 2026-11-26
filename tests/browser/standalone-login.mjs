import { chromium } from 'playwright';

// Run after tests/browser/onboarding.mjs against an isolated Compose instance.
const browser = await chromium.launch({headless: true});
try {
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(process.env.CONTINUARA_E2E_URL, {waitUntil: 'networkidle'});
  await page.locator('[data-open-auth]').first().click();
  await page.locator('#password-login-form [name=username]').fill('first-user');
  await page.locator('#password-login-form [name=password]').fill('correct horse battery staple');
  await page.locator('#password-login-form button').click();
  await page.locator('.cabinet-onboarding [data-connect-mode="discover"]').waitFor();
  if (errors.length) throw new Error(errors.join('; '));
  console.log('Standalone password login passed without SMTP.');
} finally {
  await browser.close();
}
