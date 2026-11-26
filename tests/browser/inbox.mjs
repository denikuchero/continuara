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
  const me = await (await page.request.get(`${baseURL}/api/v1/auth/me`, {headers: auth})).json();
  const noteResponse = await page.request.post(`${baseURL}/api/v1/projects/default/tasks`, {headers: auth, data: {title: 'Inbox note to promote', status: 'backlog', priority: 4, labels: ['quick-note']}});
  const note = await noteResponse.json();
  await page.request.post(`${baseURL}/api/v1/projects/default/tasks`, {headers: auth, data: {title: 'Inbox active work', status: 'in_progress', assignee_ref: me.user_id, next_step: 'Continue'}});
  await page.request.post(`${baseURL}/api/v1/projects/default/memories`, {headers: auth, data: {title: 'Inbox review claim', body: 'Needs review', status: 'unverified'}});
  await page.request.post(`${baseURL}/api/v1/projects/default/requests`, {headers: auth, data: {request_type: 'question', to_principal: me.user_id, subject: 'Inbox addressed request', blocking: false}});

  await page.addInitScript(value => sessionStorage.setItem('cmh_token', value), token);
  await page.goto(baseURL, {waitUntil: 'networkidle'});
  const enterProject = page.locator('[data-enter-project]').first();
  if (await enterProject.isVisible()) await enterProject.click();
  await page.locator('[data-view="inbox"]').click();
  await page.getByRole('heading', {name: 'Входящие', exact: true}).waitFor();
  await page.getByText('Inbox addressed request', {exact: true}).waitFor();
  await page.getByText('Inbox active work', {exact: true}).first().waitFor();
  await page.getByText('Inbox review claim', {exact: true}).waitFor();
  await page.getByRole('button', {name: 'Написать участнику'}).click();
  await page.locator('#request-dialog[open]').waitFor();
  if (!(await page.locator('#request-principals option').count())) throw new Error('Request composer has no authorized participant');
  await page.locator('#request-dialog .close').click();
  await page.locator(`[data-note-promote="${note.id}"]`).click();
  await page.getByText('Inbox note to promote', {exact: true}).waitFor({state: 'detached'});
  const promoted = await (await page.request.get(`${baseURL}/api/v1/projects/default/tasks/${note.key}`, {headers: auth})).json();
  if (promoted.status !== 'ready' || promoted.labels.includes('quick-note')) throw new Error('Quick note was not promoted in place');
  if (errors.length) throw new Error(`page errors: ${errors.join('; ')}`);
  console.log('Browser Attention Inbox E2E passed: aggregation, internal composer, journal and in-place note promotion');
} finally {
  await browser.close();
}
