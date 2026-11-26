import { chromium } from 'playwright';

const base = process.env.CONTINUARA_E2E_URL;
if (!base) throw new Error('CONTINUARA_E2E_URL is required');
const browser = await chromium.launch({headless:true});
const contexts = [];
const owners = [];
const suffix = Date.now();
async function owner(label) {
  const context = await browser.newContext(); contexts.push(context);
  const response = await context.request.post(`${base}/api/v1/auth/register`, {data:{
    username:`identity-${label.toLowerCase()}-${suffix}`, password:'long fixture password',
    display_name:label, organization_name:`${label} workspace`, project_name:`${label} project`,
  }});
  if (response.status() !== 201) throw new Error(`Fixture registration failed: ${response.status()}`);
  const identity = await response.json();
  const value = {context, identity, headers:{'X-CSRF-Token':identity.csrf_token}};
  owners.push(value);
  return value;
}
try {
  const alice = await owner('Alice'), bob = await owner('Bob');
  const invite = await (await alice.context.request.post(`${base}/api/v1/organizations/${alice.identity.organization_id}/invites`, {headers:alice.headers,data:{role:'member'}})).json();
  const joined = await bob.context.request.post(`${base}/api/v1/invites/accept`, {headers:bob.headers,data:{code:invite.code}});
  if (!joined.ok()) throw new Error('Fixture workspace join failed');
  const grant = await alice.context.request.post(`${base}/api/v1/projects/${alice.identity.project_id}/grants`, {headers:alice.headers,data:{user_id:bob.identity.user_id,role:'project_admin'}});
  if (!grant.ok()) throw new Error('Fixture project grant failed');
  const page = await bob.context.newPage(), errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.addInitScript(({organization,project}) => {
    sessionStorage.setItem('continuara_organization',organization);
    sessionStorage.setItem('cmh_project',project);
  }, {organization:bob.identity.organization_id,project:bob.identity.project_id});
  for (const target of [alice.identity, bob.identity]) {
    await page.goto(`${base}/projects/${target.project_id}/connect`, {waitUntil:'networkidle'});
    await page.locator('#connect-title').getByText(`Подключить Codex к ${target.project_name || (target.user_id === alice.identity.user_id ? 'Alice project' : 'Bob project')}`, {exact:true}).waitFor();
    if (new URL(page.url()).pathname !== `/projects/${target.project_id}/connect`) throw new Error('ID navigation selected another project');
    const issuedRequest = page.waitForRequest(r => r.url().endsWith('/api/v1/auth/device-pairings') && r.method() === 'POST');
    await page.locator('#generate-instant-connect').click();
    const payload = (await issuedRequest).postDataJSON();
    if (payload.project !== target.project_id || payload.auto_discover) throw new Error('Fixed command did not retain exact project ID');
    await page.locator('#instant-connect-command').filter({hasText:"--code 'cvp_"}).waitFor();
  }
  for (const reference of ['default','unavailable-project-id']) {
    await page.goto(`${base}/projects/${reference}/connect`, {waitUntil:'networkidle'});
    if (new URL(page.url()).pathname !== '/app') throw new Error('Ambiguous/unavailable link did not return to cabinet');
    if (await page.evaluate(() => project)) throw new Error('Unresolved link retained a project selection');
  }
  const alicePage = await alice.context.newPage();
  await alicePage.goto(`${base}/projects/default/connect`, {waitUntil:'networkidle'});
  if (new URL(alicePage.url()).pathname !== `/projects/${alice.identity.project_id}/connect`) throw new Error('Unique legacy slug did not canonicalize to ID');
  if (errors.length) throw new Error(errors.join('; '));
  console.log('Project ID browser acceptance passed: duplicate slugs, exact command target, remembered workspace override, safe unresolved links and unique legacy canonicalization.');
} finally {
  for (const {context,identity} of owners) {
    const csrf = await (await context.request.get(`${base}/api/v1/auth/csrf`)).json();
    const headers = {'X-CSRF-Token':csrf.csrf_token};
    const organizations = await (await context.request.get(`${base}/api/v1/organizations`)).json();
    for (const organization of organizations.filter(o => o.owner_id === identity.user_id)) {
      const route = `${base}/api/v1/organizations/${organization.id}/agent-profiles`;
      const profiles = await (await context.request.get(route)).json();
      for (const profile of profiles.filter(p => p.status === 'active')) {
        const response = await context.request.patch(`${route}/${profile.id}`, {headers,data:{status:'archived',expected_version:profile.version}});
        if (!response.ok()) throw new Error('Fixture profile cleanup failed');
      }
    }
    const projects = await (await context.request.get(`${base}/api/v1/projects`)).json();
    for (const project of projects.filter(p => p.owner_id === identity.user_id)) {
      const response = await context.request.patch(`${base}/api/v1/projects/${project.id}`, {headers,data:{status:'archived'}});
      if (!response.ok()) throw new Error('Fixture project cleanup failed');
    }
    const response = await context.request.post(`${base}/api/v1/auth/logout`, {headers});
    if (!response.ok()) throw new Error('Fixture logout failed');
  }
  for (const context of contexts) await context.close();
  await browser.close();
}
