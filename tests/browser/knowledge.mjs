import { chromium } from 'playwright';

const baseURL = process.env.CONTINUARA_E2E_URL;
const token = process.env.CONTINUARA_E2E_TOKEN;
if (!baseURL || !token) throw new Error('CONTINUARA_E2E_URL and CONTINUARA_E2E_TOKEN are required');

const browser = await chromium.launch({headless: true});
const page = await browser.newPage();
const errors = [];
page.on('pageerror', error => errors.push(String(error)));
try {
  const auth = {Authorization: `Bearer ${token}`};
  for (const data of [
    {kind: 'page', title: 'Continuity Plane', aliases: ['GCP'], properties: {type: 'concept'}, content: '# Governed continuity\nProject-owned state.'},
    {kind: 'page', title: 'Browser linked note', content: 'Continue with [[GCP|governed state]].'},
  ]) {
    const response = await page.request.post(`${baseURL}/api/v1/projects/default/documentation`, {headers: auth, data});
    if (!response.ok()) throw new Error(`Page setup failed: ${response.status()} ${await response.text()}`);
  }
  await page.addInitScript(value => sessionStorage.setItem('cmh_token', value), token);
  await page.goto(baseURL, {waitUntil: 'networkidle'});
  const enterProject = page.locator('[data-enter-project]').first();
  if (await enterProject.isVisible()) await enterProject.click();
  await page.locator('[data-view="documentation"]').click();
  await page.locator('#documentation-tree').getByRole('button', {name: /Browser linked note/}).click();
  await page.getByRole('button', {name: 'governed state', exact: true}).click();
  await page.locator('#documentation-content h1').filter({hasText: 'Continuity Plane'}).waitFor();
  await page.getByText('type: concept', {exact: true}).waitFor();
  await page.locator('.document-relations').getByRole('button', {name: /Browser linked note/}).waitFor();
  await page.locator('#new-document-page').click();
  await page.waitForTimeout(500);
  const templateOptions = await page.locator('#document-template option').allTextContents();
  if (!templateOptions.includes('О проекте')) throw new Error(`Templates missing: ${templateOptions.join(', ')}; page errors: ${errors.join('; ')}`);
  await page.locator('#document-template').selectOption('overview');
  if (!(await page.locator('#document-form [name="content"]').inputValue()).includes('# Назначение')) throw new Error('Project overview template was not applied');
  await page.locator('#document-dialog .close').click();
  if (errors.length) throw new Error(`page errors: ${errors.join('; ')}`);
  console.log('Browser Knowledge Workspace E2E passed: navigation, wiki-link, alias, backlink, properties and template');
} finally {
  await browser.close();
}
