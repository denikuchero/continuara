import {chromium} from 'playwright';
import {randomUUID} from 'node:crypto';
const base = process.env.CONTINUARA_E2E_URL;
if (!base) throw new Error('Explicit test target required');
const ready = process.env.CONTINUARA_E2E_BILLING_READY === '1';
const browser = await chromium.launch({headless:true});
const page = await browser.newPage({viewport:{width:1280,height:900}});
const errors = []; page.on('pageerror',e=>errors.push(String(e)));
const name = 'pricing-canary-'+randomUUID().slice(0,12);
let csrf, project;
try {
  const r = await page.request.post(base+'/api/v1/auth/register',{data:{username:name,password:randomUUID()+'Aa!',display_name:'Тест тарифов',organization_name:'Изолированная проверка тарифов'}});
  if (!r.ok()) throw new Error('Fixture registration failed: '+r.status());
  const identity = await r.json(); csrf=identity.csrf_token; project=identity.project_id;
  await page.goto(base+'/app/pricing',{waitUntil:'networkidle'});
  await page.getByRole('heading',{name:'Тарифы Continuara',exact:true}).waitFor();
  await page.getByText('Тестовый запуск тарифов.',{exact:false}).waitFor();
  await page.locator('#pricing-organization').waitFor();
  const buy = page.locator('#pricing-buy'); await buy.waitFor();
  if (ready) {
    await page.route('https://yoomoney.ru/checkout/test-fixture',route=>route.fulfill({contentType:'text/html; charset=utf-8',body:`<p>Изолированная имитация, не ЮKassa</p><a href="${base}/app/pricing">Вернуться в Continuara</a>`}));
    if (!await buy.isEnabled()) throw new Error('Fixture checkout disabled');
    await buy.click(); await page.getByRole('link',{name:'Вернуться в Continuara'}).click();
    await page.getByText('Тестовый Team активен до',{exact:false}).waitFor();
    await page.getByText('Действующий режим: бесплатный, без платных блокировок.',{exact:true}).waitFor();
    await page.reload({waitUntil:'networkidle'});
    if (await page.locator('.pricing-orders li').count() !== 1) throw new Error('Repeated return duplicated order');
  } else {
    if (await buy.isEnabled()) throw new Error('Missing test keys must disable checkout');
    await page.getByText('Тестовая оплата ещё не настроена.',{exact:false}).waitFor();
  }
  await page.getByRole('button',{name:'Вернуться в кабинет',exact:true}).click();
  await page.getByRole('heading',{name:'Пространства и подключения',exact:true}).waitFor();
  await page.getByRole('button',{name:'Тарифы',exact:false}).click();
  await page.getByRole('heading',{name:'Тарифы Continuara',exact:true}).waitFor();
  await page.setViewportSize({width:390,height:844});
  if (await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+2)) throw new Error('Mobile overflow');
  await page.screenshot({path:'/artifacts/pricing-'+(ready?'fixture':'public')+'.png',fullPage:true});
  if (errors.length) throw new Error('Browser errors: '+errors.join(';'));
  console.log('Pricing browser passed: navigation, workspace owner, '+(ready?'isolated mocked checkout/return/idempotency':'missing-key safe state')+', mobile.');
} finally {
  if (project && csrf) {
    const fresh = await page.request.get(base+'/api/v1/auth/csrf');
    const headers={'X-CSRF-Token':fresh.ok() ? (await fresh.json()).csrf_token : csrf};
    const archived = await page.request.patch(base+'/api/v1/projects/'+project,{headers,data:{status:'archived'}});
    const ended = await page.request.post(base+'/api/v1/auth/logout',{headers});
    if (!archived.ok() || !ended.ok()) throw new Error('Fixture cleanup requires attention');
  }
  await browser.close();
}
