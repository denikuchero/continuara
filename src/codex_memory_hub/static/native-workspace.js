/* Owner publication and observation surfaces use the same authorized REST state. */
async function openLivingDocumentation(offset = 0) {
  const mount = document.getElementById('projectdocs-view');
  const boundProject = project;
  const path = `/api/v1/projects/${encodeURIComponent(boundProject)}/documentation`;
  mount.innerHTML = '<p role="status">Загружаем документацию проекта…</p>';
  try {
    const report = await api(`${path}/maintenance?offset=${offset}&limit=30`);
    if (project !== boundProject) return;
    const states = {verified:'Проверено автором', review:'Требует проверки', unknown:'Пока неизвестно'};
    mount.innerHTML = `<h1>Документация · ${esc(currentProject()?.name || boundProject)}</h1><p>Как устроен проект, где работает и как им пользоваться. Агент поддерживает эти страницы по результатам работы — отдельно просить написать документацию не нужно.</p><button id="living-docs-refresh">Обновить просмотр</button><div class="native-cards">${report.sections.map(s => `<article><h2>${esc(s.title)}</h2><p>${s.page_count ? `${s.page_count} стр. · проверено автором: ${s.verified_count}` : 'Ещё не описано. Агент заполнит по доступным проверенным данным.'}</p></article>`).join('')}</div><h2>Страницы проекта</h2><div id="living-docs-list" class="native-cards">${report.items.map(p => `<article><button data-living-page="${esc(p.id)}">${esc(p.title)}</button><p>${esc(p.summary)}</p><small>${esc(states[p.state] || states.review)}${p.environment ? ` · ${esc(p.environment)}` : ''} · версия ${p.version}</small></article>`).join('') || '<p>Страниц пока нет. Начните обычную работу с подключённым агентом: он определит задачи и сохранит подтверждённое описание проекта. Сервер сам не запускает агента и не читает ваш репозиторий.</p>'}</div><p>Всего страниц: ${report.total}. Проверка автором не гарантирует, что внешнее окружение с тех пор не изменилось.</p>${offset ? '<button id="living-docs-prev">Предыдущие страницы</button>' : ''}${report.next_offset !== null ? '<button id="living-docs-next">Следующие страницы</button>' : ''}<section id="living-docs-page" aria-live="polite"></section>`;
    document.getElementById('living-docs-refresh').onclick = () => openLivingDocumentation(offset);
    document.getElementById('living-docs-prev')?.addEventListener('click', () => openLivingDocumentation(Math.max(0, offset - 30)));
    document.getElementById('living-docs-next')?.addEventListener('click', () => openLivingDocumentation(report.next_offset));
    async function showPage(id) {
      try {
        const [page, links] = await Promise.all([api(`${path}/${encodeURIComponent(id)}`), api(`${path}/${encodeURIComponent(id)}/links`)]);
        if (project !== boundProject) return;
        const props = page.properties || {}, target = document.getElementById('living-docs-page');
        target.innerHTML = `<h2>${esc(page.title)}</h2><p>${esc(states[props.doc_state] || states.review)} · версия ${page.version} · изменено ${fmt(page.updated_at)}</p>${props.doc_verified_at ? `<p>Проверено автором: ${fmt(props.doc_verified_at)}</p>` : ''}<p>Источник: ${esc(props.doc_source || 'Не указан')}${props.doc_environment ? ` · окружение: ${esc(props.doc_environment)}` : ''}</p><article class="document-body">${renderMarkdown(page.content)}</article><h3>Связанные страницы</h3>${[...(links.outgoing || []).filter(l => l.resolved), ...(links.backlinks || [])].map(l => `<button data-living-page="${esc(l.node_id)}">${esc(l.title || l.label)}</button>`).join('') || '<p>Связей пока нет.</p>'}${links.unresolved.length ? `<p>Не найдены страницы: ${links.unresolved.map(l => esc(l.label)).join(', ')}</p>` : ''}<details><summary>История изменений</summary><button id="living-docs-history">Загрузить историю</button><div id="living-docs-revisions"></div></details>`;
        target.querySelectorAll('[data-living-page]').forEach(b => b.onclick = () => showPage(b.dataset.livingPage));
        target.querySelectorAll('[data-wiki-target]').forEach(b => b.onclick = event => {
          event.stopPropagation();
          const link = links.outgoing.find(l => l.label.toLocaleLowerCase() === b.dataset.wikiTarget.toLocaleLowerCase());
          if (link?.resolved) showPage(link.node_id); else notify('Связанная страница пока не создана');
        });
        document.getElementById('living-docs-history').onclick = async () => {
          try {
            const revisions = await api(`${path}/${encodeURIComponent(id)}/revisions?limit=20`);
            if (project !== boundProject || !document.getElementById('living-docs-revisions')) return;
            document.getElementById('living-docs-revisions').innerHTML = revisions.map(r => `<details><summary>Версия ${Number(r.revision)} · ${esc(r.change_reason || '')}</summary><article class="document-body">${renderMarkdown(r.snapshot?.content || '')}</article></details>`).join('');
          } catch (error) { notify(error.message); }
        };
        target.scrollIntoView({block:'start'});
      } catch (error) { notify(error.message); }
    }
    mount.querySelectorAll('[data-living-page]').forEach(b => b.onclick = () => showPage(b.dataset.livingPage));
  } catch (error) { mount.innerHTML = `<h1>Документация проекта</h1><p>Не удалось загрузить: ${esc(error.message)}. Обновите страницу для повторной попытки.</p>`; }
}

function decorateNativeProfiles(mount) {
  if (!mount) return;
  mount.querySelectorAll('article').forEach((node,index) => {
    const item = workspaceAgentProfiles[index]; if (!item || node.querySelector('[data-edit-native]')) return;
    const button = document.createElement('button'); button.dataset.editNative = item.id; button.textContent = 'Описать назначение';
    button.onclick = () => editNativeAgent(item.id); node.append(button);
  });
}

async function prepareNativeProfileChoice() {
  let mount = document.getElementById('native-profile-choice');
  if (!mount) { mount = document.createElement('div'); mount.id = 'native-profile-choice'; document.getElementById('agent-startup-status').before(mount); }
  const selected = document.getElementById('native-connect-profile')?.value || '';
  try {
    const profiles = await api(`/api/v1/organizations/${encodeURIComponent(organization)}/agent-profiles`);
    mount.innerHTML = `<label>Какого своего агента подключить?<select id="native-connect-profile"><option value="">Новый агент</option>${profiles.filter(p=>p.owner_id === identity?.user_id && p.status === 'active').map(p=>`<option value="${esc(p.agent_ref)}">${esc(p.name)}${p.role ? ` · ${esc(p.role)}` : ''}</option>`).join('')}</select></label><p>Выберите существующего агента для сохранения его назначения между проектами.</p>`;
    const picker = document.getElementById('native-connect-profile'); picker.value = selected;
    picker.onchange = () => { instantConnectCommand = ''; document.getElementById('copy-instant-connect').disabled = true; };
  } catch(error) { mount.textContent = 'Профили недоступны. Проверьте доступ к пространству.'; }
}

async function openNativeWorkspace(view) {
  const mount = document.getElementById(`${view}-view`);
  if (!project || !mount) return;
  const path = `/api/v1/projects/${encodeURIComponent(project)}`;
  mount.innerHTML = '<p role="status">Загружаем…</p>';
  try {
    if (view === 'observe') {
      const [work, agents] = await Promise.all([api(`${path}/tasks`), api(`${path}/agents`)]);
      mount.innerHTML = `<h1>Работа агентов · ${esc(currentProject()?.name || project)}</h1><p>Здесь видно, что выполняется и что ожидает решения. Последнее обращение агента не означает, что он сейчас работает.</p><button id="native-refresh-work">Обновить состояние</button><div class="native-cards">${agents.map(a => `<article><h2>${esc(a.name)}</h2><p>${esc(a.role || 'Назначение ещё не описано')}</p><small>${a.last_seen_at ? `Обращался ${fmt(a.last_seen_at)}` : 'Ожидает запуска'}</small></article>`).join('')}</div><div class="native-cards">${work.filter(t => !['done','cancelled'].includes(t.status)).map(t => `<article><h2>${esc(t.title)}</h2><p>${esc(t.status)} · ${esc(t.assignee_ref || 'Исполнитель не назначен')}</p><p>${esc(t.progress_summary || 'Прогресс ещё не опубликован')}</p><p>${esc(t.next_step || 'Следующий шаг не указан')}</p></article>`).join('') || '<p>Поручите задачу своему агенту. Здесь появятся её прогресс и следующий шаг.</p>'}</div>`;
      document.getElementById('native-refresh-work').onclick = () => openNativeWorkspace(view);
      if (can('memory:read') && can('tasks:read')) {
        mount.insertAdjacentHTML('beforeend', '<details id="native-continuity"><summary>Проверить продолжение работы</summary><p>Поможет найти прерванный запуск или записи, которые стоит перепроверить. Возраст записи сам по себе не означает ошибку. Проверка ничего не изменяет.</p><button id="native-review">Проверить</button><div id="native-review-result" role="status"></div></details>');
        const reviewButton = document.getElementById('native-review');
        reviewButton.onclick = async () => {
          const output = document.getElementById('native-review-result');
          reviewButton.disabled = true;
          try {
            const report = await api(`${path}/continuity-review`);
            const labels = {missing_progress:'Нет сохранённого прогресса',not_updated_7_days:'Не обновлялось более недели',age_or_newer_linked_outcome:'Страница старая или связанная задача завершена позже'};
            output.innerHTML = `${report.selection.requires_choice ? `<p>Несколько задач подходят для продолжения: ${report.selection.candidates.map(t => `${esc(t.key)} — ${esc(t.title)}`).join('; ')}. Скажите агенту, какую продолжить: рекомендация не является поручением.</p>` : ''}<ul>${report.warnings.map(w => `<li>${esc(w.key || 'Руководство')} — ${esc(w.title)}: ${esc(labels[w.reason] || w.reason)}. Попросите агента сверить с источниками.</li>`).join('')}</ul>${report.runs.map(r => `<article><h3>${esc(r.task)} — ${esc(r.title)}</h3><p>${r.state === 'expired' ? 'Аренда запуска истекла. Попросите агента продолжить эту задачу новым запуском: история сохранится.' : 'Аренда запуска ещё действует. Сначала убедитесь, что прежний агент остановлен.'}</p>${r.state === 'leased' && canManage() ? `<button data-release-run="${esc(r.id)}">Освободить прерванный запуск</button>` : ''}</article>`).join('')}${!report.warnings.length && !report.runs.length ? '<p>В проверенной выборке сигналов нет. Это не подтверждает актуальность всех знаний.</p>' : ''}<p>Проверка ограничена ${report.bounded_scan.open_tasks} открытыми задачами; показано не более 10 записей каждого вида.${report.bounded_scan.possibly_truncated ? ' В проекте есть задачи за пределами выборки.' : ''}</p><p>Доступность файлов проверяет агент на своей машине через resource_access_check. Сервер не открывает ваши файлы.</p>`;
            output.querySelectorAll('[data-release-run]').forEach(button => {
              button.onclick = async () => {
                const run = report.runs.find(r => r.id === button.dataset.releaseRun);
                if (!confirm(`Прежний агент для ${run.task} точно остановлен? Это освободит только аренду запуска, не остановит процесс и не закроет задачу. История останется.`)) return;
                button.disabled = true;
                try {
                  await api(`${path}/runs/${encodeURIComponent(run.id)}/release`, {method:'POST',body:JSON.stringify({task:run.task,expected_heartbeat_at:run.heartbeat_at,confirm_stopped:true,reason:'Owner confirmed the previous harness has stopped in the project control plane.'})});
                  await reviewButton.onclick();
                } catch (error) {
                  output.append(document.createTextNode(` Не удалось освободить запуск: ${error.message}. Обновите проверку перед повторным подтверждением.`));
                  button.disabled = false;
                }
              };
            });
          } catch (error) { output.textContent = `Проверка не выполнена: ${error.message}`; }
          finally { reviewButton.disabled = false; }
        };
      }
      return;
    }
    const [rules, shared, local, outgoing] = await Promise.all([
      api(`${path}/publication-rules`), api(`${path}/knowledge/shared`), api(`${path}/memories/search?q=`), api(`${path}/knowledge/shared?outgoing=true`),
    ]);
    mount.innerHTML = `<h1>Знания · ${esc(currentProject()?.name || project)}</h1><p>Добавляйте полезную информацию и проверенные процедуры. Выбирайте, кто сможет их использовать. Доступ к знанию не даёт разрешения выполнить действие.</p>
      ${can('memory:write') ? `<details id="native-add-information"><summary class="native-primary">Добавить информацию</summary><form id="native-knowledge-form" class="native-form"><h2>Добавить информацию</h2><label>Название<input name="title" required maxlength="240"></label><label>Что нужно знать<textarea name="body" required maxlength="6000" rows="5"></textarea></label><label>Тип<select name="kind"><option value="note">Заметка</option><option value="procedure">Проверенная процедура</option><option value="fact">Факт</option><option value="decision">Решение</option></select></label><details><summary>Дополнительно: связать с известной темой</summary><label>Ключ темы<input name="subject_key" pattern="[a-z0-9][a-z0-9._:/-]*" maxlength="120"></label></details><label>Источник (необязательно)<input name="source_ref" placeholder="repo:docs/runbook.md"></label><label>Кому доступно<select name="rule"><option value="">Только участникам текущего проекта</option>${rules.filter(r => r.enabled).map(r => `<option value="${esc(r.id)}">Текущему проекту и ${esc(r.title)}</option>`).join('')}</select></label><label class="native-confirm"><input name="confirmed" type="checkbox"> Информация проверена; готова к использованию</label><p>Непроверенное останется заметкой для проверки. Для публикации другой аудитории нужна подтверждённая информация. Для процедуры укажите применимость, условия, проверку и откат.</p><button type="submit">Добавить информацию</button><p id="native-save-status" role="status"></p></form></details>` : '<p>Вы можете читать знания. Для добавления информации нужен доступ редактора.</p>'}
      <h2>Опубликовано для этого проекта</h2><div class="native-cards">${shared.map(k => nativeKnowledgeCard(k)).join('') || '<p>Пока нет общих публикаций. Владелец может разрешить обмен с нужным проектом ниже.</p>'}</div>
      <h2>Знания текущего проекта</h2><div class="native-cards">${local.slice(0,30).map(k => nativeKnowledgeCard({...k,source_memory_id:k.id})).join('') || '<p>Добавьте первую заметку или проверенную процедуру.</p>'}</div>
      <h2>Исходящие публикации</h2><div class="native-cards">${outgoing.map(k => nativeKnowledgeCard(k)).join('') || '<p>Информация ещё не публиковалась для других проектов.</p>'}</div>
      ${canManage() ? `<details><summary>Настроить аудиторию обмена</summary><p>Правило разрешает редакторам публиковать подтверждённые знания в выбранный проект. Само правило ничего не публикует. Личное пространство используйте через отдельный закрытый проект.</p><form id="native-rule-form" class="native-form"><label>Проект-получатель<select name="target_project">${projects.filter(p => p.organization_id === currentProject()?.organization_id && p.id !== currentProject()?.id).map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('')}</select></label><label>Название аудитории<input name="title" required placeholder="Команда разработки"></label><button>Разрешить публикацию</button></form>${rules.map(r => `<p>${esc(r.title)} · ${r.enabled ? 'Разрешено' : 'Отозвано'} ${r.enabled ? `<button data-native-revoke="${esc(r.id)}">Отозвать</button>` : ''}</p>`).join('')}</details>` : ''}`;
    document.getElementById('native-knowledge-form')?.addEventListener('submit', async event => {
      event.preventDefault(); const form = event.target, values = new FormData(form), status = document.getElementById('native-save-status');
      const rule = values.get('rule'), confirmed = form.elements.confirmed.checked;
      if (rule && !confirmed) { status.textContent = 'Перед публикацией другой аудитории подтвердите проверку информации.'; return; }
      const button = form.querySelector('button'); button.disabled = true;
      try {
        // Retain the created id if publication fails, so retry never creates another Memory.
        const memory = form.dataset.memoryId ? {id: form.dataset.memoryId} : await api(`${path}/memories`, {method:'POST', body:JSON.stringify({title:values.get('title'),body:values.get('body'),kind:values.get('kind'),subject_key:values.get('subject_key') || `note.${crypto.randomUUID()}`,source_ref:values.get('source_ref') || null,status:confirmed ? 'confirmed' : 'unverified',confidence:confirmed ? 1 : 0.5})});
        form.dataset.memoryId = memory.id;
        form.querySelectorAll('input, textarea, select:not([name="rule"])').forEach(field => field.disabled = true);
        status.textContent = 'Сохранено в текущем проекте. Публикуем для выбранной аудитории…';
        if (rule) await api(`${path}/knowledge/publish`, {method:'POST',body:JSON.stringify({memory_id:memory.id,rule_id:rule,expected_version:0})});
        await openNativeWorkspace('knowledge'); notify('Информация сохранена для выбранной аудитории');
      } catch(error) { status.textContent = `${form.dataset.memoryId ? 'Информация уже сохранена в текущем проекте. Повторите публикацию или обновите страницу. ' : ''}${error.message}`; button.disabled = false; }
    });
    mount.querySelectorAll('[data-native-history]').forEach(button => button.onclick = async () => {
      try {
        const revisions = await api(`${path}/memories/${encodeURIComponent(button.dataset.nativeHistory)}/revisions?limit=20`);
        const dialog = document.getElementById('native-agent-dialog');
        dialog.innerHTML = `<h2>История источника в текущем проекте</h2><p>Последние 20 ревизий. Это история знания, не предоставление доступа получателям публикации.</p><div class="native-cards">${revisions.map(r => `<article><h3>Версия ${Number(r.version)}</h3><p>${esc(r.change_reason || r.action || '')}</p><p class="native-body">${esc(r.body || r.snapshot?.body || '')}</p></article>`).join('')}</div><button id="native-history-close">Закрыть</button>`;
        dialog.showModal(); document.getElementById('native-history-close').onclick = () => dialog.close();
      } catch(error) { notify(error.message); }
    });
    document.getElementById('native-rule-form')?.addEventListener('submit', async event => {
      event.preventDefault(); const values = Object.fromEntries(new FormData(event.target));
      try { await api(`${path}/publication-rules`, {method:'POST',body:JSON.stringify(values)}); await openNativeWorkspace('knowledge'); }
      catch(error) { notify(error.message); }
    });
    mount.querySelectorAll('[data-native-revoke]').forEach(button => button.onclick = async () => {
      const rule = rules.find(r => r.id === button.dataset.nativeRevoke);
      try { await api(`${path}/publication-rules`, {method:'POST',body:JSON.stringify({target_project:rule.target_project_id,title:rule.title,enabled:false})}); await openNativeWorkspace('knowledge'); }
      catch(error) { notify(error.message); }
    });
  } catch(error) { mount.innerHTML = `<h1>Не удалось загрузить раздел</h1><p>${esc(error.message)}</p><button id="native-retry">Повторить</button>`; document.getElementById('native-retry').onclick = () => openNativeWorkspace(view); }
}

function nativeKnowledgeCard(k) {
  const labels = {active:'Актуально',confirmed:'Проверено',unverified:'Требует проверки',stale:'Требует обновления',superseded:'Заменено',revoked:'Публикация отозвана',archived:'В архиве'};
  return `<article><h3>${esc(k.title)}</h3><small>${esc(labels[k.status] || k.status)} · версия ${Number(k.version)} · ${fmt(k.updated_at)}</small><p class="native-body">${esc(k.body)}</p>${k.source_ref ? `<p>Источник: ${esc(k.source_ref)}</p>` : '<p>Источник не указан — уточните основание перед применением.</p>'}${k.source_memory_id ? `<button data-native-history="${esc(k.source_memory_id)}">История источника</button>` : ''}</article>`;
}

async function editNativeAgent(id) {
  const item = workspaceAgentProfiles.find(a => a.id === id); if (!item) return;
  const dialog = document.getElementById('native-agent-dialog');
  dialog.innerHTML = `<form class="native-form"><h2>Назначение агента</h2><label>Имя<input name="name" required maxlength="120" value="${esc(item.name)}"></label><label>Роль<input name="role" maxlength="240" value="${esc(item.role)}" placeholder="DevOps проекта"></label><label>Компетенции через запятую<input name="capabilities" value="${esc((item.capabilities || []).join(', '))}" placeholder="deployment, monitoring"></label><label>Рабочие договорённости<textarea name="working_contract" maxlength="10000">${esc(item.working_contract)}</textarea></label><p>Роль описывает назначение и не выдаёт дополнительных прав.</p><button>Сохранить</button><button type="button" id="native-agent-cancel">Отмена</button></form>`;
  dialog.showModal(); document.getElementById('native-agent-cancel').onclick = () => dialog.close();
  dialog.querySelector('form').onsubmit = async event => {
    event.preventDefault(); const data = Object.fromEntries(new FormData(event.target));
    data.capabilities = data.capabilities.split(',').map(x=>x.trim()).filter(Boolean); data.expected_version = item.version;
    try { await api(`/api/v1/organizations/${encodeURIComponent(organization)}/agent-profiles/${encodeURIComponent(id)}`, {method:'PATCH',body:JSON.stringify(data)}); workspaceAgentProfiles = await api(`/api/v1/organizations/${encodeURIComponent(organization)}/agent-profiles`); dialog.close(); renderAccount(); }
    catch(error) { notify(error.message); }
  };
}
