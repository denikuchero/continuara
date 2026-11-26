/* Human-owned workspace billing. No client-side payment-success authority. */
let pricingGeneration = 0;
async function openPricing() {
  const generation = ++pricingGeneration, mount = document.querySelector('#pricing-content');
  mount.textContent = 'Загружаем тарифы…';
  try {
    const catalog = await api('/api/v1/billing/plans');
    if (generation !== pricingGeneration || currentView !== 'pricing') return;
    const owned = organizations.filter(o => o.role === 'owner');
    const remembered = sessionStorage.getItem('continuara_billing_organization');
    const chosen = owned.find(o => o.id === remembered) || owned.find(o => o.id === organization) || owned[0];
    mount.innerHTML = `<div class="pricing-notice" role="status">${esc(catalog.notice)}</div>
      <div class="pricing-grid">${catalog.plans.map(plan => `<article class="pricing-card"><h2>${esc(plan.name)}</h2><p class="pricing-price">${Number(plan.amount).toLocaleString('ru-RU')} ₽<small>${plan.id === 'free' ? 'навсегда' : '/ календарный месяц'}</small></p><ul><li>Личные проекты — без ограничения количества</li><li>Общие проекты — ${plan.shared_projects ?? 'без ограничения количества'}</li><li>До ${plan.people} человек, включая владельца</li><li>Агенты и устройства — без отдельной платы</li><li>Задачи, знания, документация, MCP и история</li></ul><p>${plan.id === 'free' ? 'Основные сценарии доступны без подписки.' : 'Тест оплаты командного пакета. Автопродления нет.'}</p></article>`).join('')}</div>
      <p>Пять общих проектов считаются у пространства-владельца. Приглашение в чужой проект не расходует личный лимит. Количество проектов не означает безлимитную нагрузку или хранение. Корпоративное внедрение и SLA не входят в этот тест.</p>
      <section class="pricing-checkout"><h2>Тариф вашего пространства</h2>${identity?.auth_type === 'session' && chosen ? `<label for="pricing-organization">Пространство, которым вы владеете</label><select id="pricing-organization">${owned.map(o => `<option value="${esc(o.id)}" ${o.id === chosen.id ? 'selected' : ''}>${esc(o.name)}</option>`).join('')}</select><div id="pricing-status" aria-live="polite"></div>` : '<p>Оплатой управляет владелец пространства через свой личный кабинет. Попросите его открыть этот раздел; агентские ключи не могут покупать подписки.</p>'}</section>
      <p>Подписки на модели оплачиваются отдельно. Тестовый Team не меняет боевые права, квоты или доступ. Самостоятельное размещение открытого ядра остаётся бесплатным.</p>`;
    if (chosen && identity?.auth_type === 'session') {
      const select = document.querySelector('#pricing-organization');
      select.onchange = () => { sessionStorage.setItem('continuara_billing_organization', select.value); loadPricingStatus(select.value, generation); };
      await loadPricingStatus(chosen.id, generation, true);
    }
  } catch (error) { if (generation === pricingGeneration) mount.textContent = error.message; }
}
async function loadPricingStatus(org, generation, reconcile = false) {
  const mount = document.querySelector('#pricing-status');
  const isCurrent = () => generation === pricingGeneration && currentView === 'pricing' && document.querySelector('#pricing-organization')?.value === org;
  mount.textContent = 'Проверяем состояние…';
  try {
    let state = await api(`/api/v1/organizations/${encodeURIComponent(org)}/billing`);
    if (!isCurrent()) return;
    const pending = state.orders.find(o => ['pending','waiting_for_capture'].includes(o.status));
    let warning = '';
    if (reconcile && pending && state.checkout_ready) {
      try {
        await api(`/api/v1/organizations/${encodeURIComponent(org)}/billing/orders/${encodeURIComponent(pending.id)}/refresh`, {method:'POST'});
        state = await api(`/api/v1/organizations/${encodeURIComponent(org)}/billing`);
      } catch (error) { warning = error.message; }
    }
    if (!isCurrent()) return;
    const open = state.orders.find(o => ['creating','pending','waiting_for_capture'].includes(o.status));
    const labels = {creating:'Создание не подтверждено — повтор безопасен',pending:'Ожидает подтверждения в ЮKassa',waiting_for_capture:'Ожидает списания в тестовом магазине',succeeded:'Тестовый платёж подтверждён',canceled:'Тестовый платёж отменён'};
    mount.innerHTML = `<p><strong>Действующий режим: бесплатный, без платных блокировок.</strong></p><p>${state.test_plan === 'team' ? `Тестовый Team активен до ${esc(new Date(state.test_valid_until).toLocaleString('ru-RU'))}. Это не боевая подписка.` : 'Тестовый Team не активирован.'}</p>
      ${!state.checkout_ready ? '<div class="pricing-notice">Тестовая оплата ещё не настроена. Владельцу сервиса нужно добавить shopId и секретный ключ тестового магазина ЮKassa на сервере. Ключи в этой форме не вводятся.</div>' : '<p>Будет создан платёж на 2 990 ₽ в тестовом магазине ЮKassa. Настоящие деньги не списываются. Используйте только тестовые платёжные данные.</p>'}
      ${warning ? `<p role="alert">${esc(warning)}</p>` : ''}<button id="pricing-buy" ${!state.checkout_ready ? 'disabled' : ''}>${open ? 'Продолжить тестовый платёж' : 'Проверить оплату Team · 2 990 ₽'}</button>
      <h3>Последние тестовые платежи</h3>${state.orders.length ? `<ul class="pricing-orders">${state.orders.map(o => `<li><strong>${esc(labels[o.status] || o.status)}</strong><span>${esc(new Date(o.created_at).toLocaleString('ru-RU'))} · ${esc(o.amount)} ₽</span>${['creating','pending','waiting_for_capture'].includes(o.status) ? `<button class="ghost-dark" data-billing-refresh="${esc(o.id)}">Проверить статус</button>` : ''}</li>`).join('')}</ul>` : '<p>Платежей пока нет. После настройки кнопка откроет тестовую страницу ЮKassa.</p>'}`;
    document.querySelector('#pricing-buy').onclick = async event => {
      event.target.disabled = true;
      try {
        const storageKey = `continuara_test_checkout:${org}`;
        const key = open?.id || sessionStorage.getItem(storageKey) || crypto.randomUUID();
        sessionStorage.setItem(storageKey, key);
        const order = await api(`/api/v1/organizations/${encodeURIComponent(org)}/billing/test-checkout`, {method:'POST', headers:{'Idempotency-Key':key}});
        if (!isCurrent()) return;
        if (['succeeded','canceled'].includes(order.status)) sessionStorage.removeItem(storageKey);
        if (order.confirmation_url) {
          const target = new URL(order.confirmation_url);
          if (target.protocol !== 'https:' || !['yoomoney.ru','yookassa.ru'].includes(target.hostname) || target.username || target.password) throw new Error('Небезопасный адрес подтверждения');
          sessionStorage.setItem('continuara_billing_organization', org);
          location.assign(target.href);
        } else await loadPricingStatus(org, generation);
      } catch (error) { notify(error.message); if (isCurrent()) event.target.disabled = false; }
    };
    mount.querySelectorAll('[data-billing-refresh]').forEach(button => { button.onclick = async () => {
      button.disabled = true;
      try { await api(`/api/v1/organizations/${encodeURIComponent(org)}/billing/orders/${encodeURIComponent(button.dataset.billingRefresh)}/refresh`, {method:'POST'}); if (isCurrent()) await loadPricingStatus(org, generation); }
      catch (error) { notify(error.message); if (isCurrent()) button.disabled = false; }
    }; });
  } catch (error) { if (isCurrent()) mount.textContent = error.message; }
}
