import {chromium} from 'playwright';
const base = process.env.CONTINUARA_E2E_URL, token = process.env.CONTINUARA_E2E_TOKEN;
if (!base || !token) throw new Error('Explicit fixture authority required');
const browser = await chromium.launch({headless:true});
const page = await browser.newPage({viewport:{width:1280,height:900}});
const headers = {Authorization:`Bearer ${token}`}, errors = [];
page.on('pageerror', e => errors.push(String(e)));
let project;
async function write(path, data, method='post') {
  const response = await page.request[method](`${base}${path}`, {headers, data});
  if (!response.ok()) throw new Error(`Fixture ${method} failed: ${response.status()}`);
  return response.json();
}
try {
  project = await write('/api/v1/projects', {slug:`docs-canary-${Date.now()}`, name:'Документация — изолированная проверка'});
  const path = `/api/v1/projects/${project.id}`;
  await page.addInitScript(t => sessionStorage.setItem('cmh_token', t), token);
  await page.goto(`${base}/projects/${project.id}/documentation`, {waitUntil:'networkidle'});
  await page.getByRole('heading', {name:/Документация ·/}).waitFor();
  await page.getByText(/Страниц пока нет/).waitFor();
  const task = await write(`${path}/tasks`, {title:'Проверить новую версию тестового API', next_step:'Проверить результат'});
  const properties = {doc_section:'deployment', doc_topic:'deployment.api.canary', doc_environment:'isolated-canary', doc_state:'verified', doc_source:'repo:docs/canary.md'};
  const deployment = await write(`${path}/documentation`, {kind:'page',title:'Тестовое развёртывание',content:'# Версия один\n\n[[Тестовая эксплуатация]]',work_item:task.key,properties});
  await write(`${path}/documentation`, {kind:'page',title:'Тестовая эксплуатация',content:'# Проверка\n\nИзолированный пример, не инструкция для production. [[Тестовое развёртывание]]',work_item:task.key});
  await page.locator('#living-docs-refresh').click();
  await page.getByRole('button',{name:'Тестовое развёртывание',exact:true}).click();
  await page.getByRole('heading',{name:'Версия один'}).waitFor();
  await page.locator('#living-docs-page [data-wiki-target]').click();
  await page.getByRole('heading',{name:'Проверка',exact:true}).waitFor();
  const updated = await write(`${path}/documentation/${deployment.id}`, {content:'# Версия два\n\nПроверено тестом, без доступа к реальным сервисам. [[Тестовая эксплуатация]]',expected_version:1,properties,work_item:task.key,change_reason:'Подтверждена тестовая версия два'}, 'patch');
  await write(`${path}/tasks/${task.key}/closeout`, {intent:'Проверить API',result:'Тестовая версия два проверена',documentation_review:{status:'updated',reason:'Обновлено описание окружения',pages:[{node_id:deployment.id,expected_version:updated.version}]}});
  await page.reload({waitUntil:'networkidle'});
  await page.getByRole('button',{name:'Тестовое развёртывание',exact:true}).click();
  await page.getByRole('heading',{name:'Версия два'}).waitFor();
  await page.getByText('История изменений',{exact:true}).click();
  await page.locator('#living-docs-history').click();
  await page.locator('#living-docs-revisions summary').filter({hasText:'Версия 1'}).click();
  await page.getByRole('heading',{name:'Версия один'}).waitFor();
  if (!page.url().includes(`/projects/${project.id}/documentation`)) throw new Error('Project route lost');
  await page.screenshot({path:'/artifacts/living-documentation.png',fullPage:true});
  if (errors.length) throw new Error(errors.join('; '));
  console.log('Living documentation UI passed: empty state, verified task-derived update, wiki-link navigation, pinned closeout, reload and previous revision.');
} finally {
  if (project) {
    const response = await page.request.patch(`${base}/api/v1/projects/${project.id}`, {headers,data:{status:'archived'}});
    if (!response.ok()) throw new Error('Documentation fixture archive failed');
  }
  await browser.close();
}
