import { chromium } from 'playwright';
const base = process.env.CONTINUARA_E2E_URL, token = process.env.CONTINUARA_E2E_TOKEN;
if (!base || !token) throw new Error('Explicit URL and operator credential required');
const browser = await chromium.launch({headless:true});
const page = await browser.newPage();
const auth = {Authorization:`Bearer ${token}`};
const projects = [], errors = [];
page.on('pageerror',error=>errors.push(String(error)));
try {
  const suffix = Date.now().toString(36);
  for (const kind of ['source','target']) {
    const result = await page.request.post(`${base}/api/v1/projects`,{headers:auth,data:{slug:`rc42-ui-${kind}-${suffix}`,name:`RC42 UI ${kind} ${suffix}`}});
    if (!result.ok()) throw new Error(`fixture creation ${result.status()}`);
    projects.push(await result.json());
  }
  await page.addInitScript(value=>sessionStorage.setItem('cmh_token',value),token);
  await page.goto(`${base}/projects/${projects[0].slug}/knowledge`,{waitUntil:'networkidle'});
  await page.getByText('Настроить аудиторию обмена',{exact:true}).click();
  await page.locator('#native-rule-form [name="target_project"]').selectOption(projects[1].id);
  await page.locator('#native-rule-form [name="title"]').fill('RC42 isolated UI audience');
  await page.locator('#native-rule-form button').click();
  await page.locator('#native-knowledge-form [name="rule"] option').filter({hasText:'RC42 isolated UI audience'}).waitFor({state:'attached'});
  await page.locator('#native-add-information > summary').click();
  await page.locator('#native-knowledge-form [name="title"]').fill('RC42 UI publication fixture');
  await page.locator('#native-knowledge-form [name="body"]').fill('Verified publication test only. No deployment authority or real operational instructions.');
  await page.locator('#native-knowledge-form [name="rule"]').selectOption({label:'Текущему проекту и RC42 isolated UI audience'});
  await page.locator('#native-knowledge-form [name="confirmed"]').check();
  await page.locator('#native-knowledge-form button').click();
  await page.getByRole('heading',{name:'RC42 UI publication fixture',exact:true}).first().waitFor();
  await page.getByRole('button',{name:'История источника',exact:true}).first().click();
  await page.getByRole('heading',{name:'История источника в текущем проекте'}).waitFor();
  await page.locator('#native-history-close').click();
  await page.goto(`${base}/projects/${projects[1].slug}/knowledge`,{waitUntil:'networkidle'});
  await page.getByRole('heading',{name:'RC42 UI publication fixture',exact:true}).waitFor();
  const targetPath = `${base}/api/v1/projects/${projects[1].id}`;
  const taskResponse = await page.request.post(`${targetPath}/tasks`,{headers:auth,data:{title:'Personal interrupted UI fixture',status:'ready',next_step:'Resume only this isolated fixture'}});
  if (!taskResponse.ok()) throw new Error('Continuity task fixture failed');
  const task = await taskResponse.json();
  const runResponse = await page.request.post(`${targetPath}/runs`,{headers:auth,data:{task:task.key,harness:'ui-fixture-no-worker-process'}});
  if (!runResponse.ok()) throw new Error('Continuity run fixture failed');
  const run = await runResponse.json();
  await page.getByRole('button',{name:'Работа агентов',exact:false}).click();
  await page.getByRole('heading',{name:/Работа агентов/}).waitFor();
  await page.locator('#native-continuity > summary').click();
  await page.locator('#native-review').click();
  const release = page.locator(`[data-release-run="${run.id}"]`);
  await release.waitFor();
  page.once('dialog', dialog => dialog.dismiss());
  await release.click();
  const before = await page.request.get(`${targetPath}/tasks/${task.key}/workflow`,{headers:auth});
  if ((await before.json()).active_runs.length !== 1) throw new Error('Cancelled confirmation mutated run');
  page.once('dialog', dialog => dialog.accept());
  await release.click();
  await release.waitFor({state:'detached'});
  const after = await page.request.get(`${targetPath}/tasks/${task.key}/workflow`,{headers:auth});
  const workflow = await after.json();
  if (workflow.active_runs.length || workflow.recent_runs[0].release_reason !== 'owner_released' || workflow.work_item.status !== 'in_progress') throw new Error('Owner release lost task state or failed');
  if (errors.length) throw new Error('Browser page errors: '+errors.join('; '));
  console.log('Public native UI passed: audience, publication, source history, target reading, observation, advisory review, cancelled confirmation and owner release with retained task history.');
} finally {
  for (const project of projects) {
    const result = await page.request.patch(`${base}/api/v1/projects/${project.id}`,{headers:auth,data:{status:'archived'}});
    if (!result.ok()) console.error(`Fixture archive failed: ${project.id}, HTTP ${result.status()}`);
  }
  await browser.close();
}
