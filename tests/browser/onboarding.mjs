import { chromium } from 'playwright';

const baseURL = process.env.CONTINUARA_E2E_URL;
if (!baseURL) throw new Error('CONTINUARA_E2E_URL is required');

const browser = await chromium.launch({headless: true});
const page = await browser.newPage();
const errors = [];
page.on('pageerror', error => errors.push(String(error)));

try {
  await page.goto(baseURL, {waitUntil: 'networkidle'});
  await page.locator('[data-open-auth]').first().click();
  await page.locator('#show-registration').click();
  await page.locator('#registration-form [name="email"]').fill('first-user@example.test');
  await page.locator('#registration-form [name="username"]').fill('first-user');
  await page.locator('#registration-form [name="display_name"]').fill('Первый пользователь');
  await page.locator('#registration-form [name="password"]').fill('correct horse battery staple');
  await page.locator('#registration-form [name="organization_name"]').fill('Первая команда');
  await page.locator('#registration-form [name="project_name"]').fill('My project');
  await page.locator('#registration-form button:not([type="button"])').click();

  await page.locator('.cabinet-onboarding [data-connect-mode="discover"]').waitFor();
  await page.locator('.cabinet-onboarding [data-connect-mode="discover"]').click();
  await page.locator('#connect-title').getByText('Подключить рабочую директорию', {exact: true}).waitFor();
  await page.locator('#generate-instant-connect').click();
  await page.locator('#instant-connect-command').filter({hasText: "--code 'cvp_"}).waitFor();
  const command = await page.locator('#instant-connect-command').textContent();
  const code = command?.match(/--code '([^']+)'/)?.[1];
  if (!code) throw new Error('one-command onboarding did not contain a pairing code');

  await page.locator('#verify-instant-connect').click();
  await page.getByText('Эта команда ещё не подключилась', {exact: true}).waitFor();

  const exchange = await page.request.post(`${baseURL}/api/v1/auth/device-pairings/exchange`, {
    data: {code, repository_name: 'onboarding-project', repository_remote: 'https://example.test/onboarding-project.git'},
  });
  if (!exchange.ok()) throw new Error(`pairing exchange failed: ${exchange.status()} ${await exchange.text()}`);

  await page.locator('#verify-instant-connect').click();
  await page.locator('#connect-verification-result').getByText('Codex подключён', {exact: true}).waitFor();
  await page.getByText(/Проект: onboarding-project/).waitFor();
  await page.getByRole('button', {name: 'Открыть проект'}).click();
  await page.waitForTimeout(500);
  const connectedProject = (await exchange.json()).project_id;
  if (new URL(page.url()).pathname !== `/projects/${connectedProject}/connect`) throw new Error(`project opened at unexpected URL: ${page.url()}`);
  await page.locator('#sidebar-project-name').getByText('onboarding-project', {exact: true}).waitFor();
  await page.getByRole('button', {name: /Подключить Codex/}).first().waitFor();
  for (const removed of ['Карточки', 'Документация', 'Контекст']) {
    if (await page.locator('.tabs').getByText(removed, {exact: true}).count()) throw new Error(`${removed} still appears in primary navigation`);
  }
  await page.locator('[data-view="workspace"]').click();
  await page.getByRole('heading', {name: 'Люди, ключи и подключения', exact: true}).waitFor();
  await page.getByRole('heading', {name: 'Подключённые устройства', exact: true}).waitFor();
  await page.getByRole('heading', {name: 'Ключи проекта', exact: true}).waitFor();
  if (errors.length) throw new Error(`page errors: ${errors.join('; ')}`);
  console.log('Browser onboarding E2E passed: exact Codex connection and focused access management');
} finally {
  await browser.close();
}
