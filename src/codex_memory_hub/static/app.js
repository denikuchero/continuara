const $ = selector => document.querySelector(selector);
const $$ = selector => document.querySelectorAll(selector);
const basePath = document.querySelector('meta[name="cmh-base-path"]')?.content || '';

let token = sessionStorage.getItem('cmh_token') || '';
let csrfToken = sessionStorage.getItem('continuara_csrf') || '';
let identity = null, organizations = [], organization = '', projects = [], project = '';
let tasks = [], memories = [], resources = [], tokens = [], devices = [], people = [], organizationPeople = [], workspacePeople = [], workspaceAgentProfiles = [], teams = [], grants = [], projectInvites = [], audit = [];
let lessonProposals = [], requests = [], selectedActivities = [], selectedWorkflow = null, selectedTaskId = '';
let selectedTaskRevisions = [], projectRevisions = [], projectMilestones = [];
let flowData = null, planProposals = [];
let attention = null;
let documentationItems = [], selectedDocumentId = '', selectedDocument = null, documentationLoaded = false;
const collapsedDocumentFolders = new Set();
let selectedRevisionDiff = null;
let activityNextCursor = null, taskRevisionNextCursor = null, projectRevisionNextCursor = null;
let requestThreads = {};
let trashItems = [], trashLoaded = false;
let workPreset = 'all';
let boardQuery = '', boardLabel = '', boardSort = 'position';
const bulkWorkIds = new Set();
let activityLimit = 30;
let workspaceLoaded = false;
let account = null;
let workspaceOverview = [];
let projectQuality = null;
let operationsStatus = null;
let contextPacket = null;
let releaseManifest = null;
let registrationStatus = {};
let toastTimer;
let instantConnectCommand = '';
let instantConnectAttempt = null;
let connectMode = 'discover';
let selectedConnectHarness = sessionStorage.getItem('continuara_connect_harness') || 'codex';
let currentView = 'home', currentWorkSection = 'board', currentAccountSection = 'profile', currentWorkspaceSlug = '';

const oauthParams = new URLSearchParams(location.hash.startsWith('#') ? location.hash.slice(1) : '');
if (['github', 'oidc'].includes(oauthParams.get('oauth')) && oauthParams.get('csrf')) {
  csrfToken = oauthParams.get('csrf');
  sessionStorage.setItem('continuara_csrf', csrfToken);
  history.replaceState(null, '', `${location.pathname}${location.search}`);
}

function captureProjectInvite() {
  const match = routePathname().match(/^\/invite\/([^/]+)$/);
  if (!match) return;
  const inviteId = decodeURIComponent(match[1]), fragment = location.hash.slice(1), prefix = `cpi_${inviteId}_`;
  if (fragment.startsWith(prefix) && fragment.length > prefix.length) {
    sessionStorage.setItem('continuara_pending_invite_id', inviteId);
    sessionStorage.setItem(`continuara_invite_secret_${inviteId}`, fragment.slice(prefix.length));
    history.replaceState(null, '', `${location.pathname}${location.search}`);
  }
}
captureProjectInvite();

async function api(path, options = {}) {
  const headers = {'Content-Type': 'application/json', ...(options.headers || {})};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (!['GET', 'HEAD', 'OPTIONS'].includes((options.method || 'GET').toUpperCase()) && csrfToken && !token) headers['X-CSRF-Token'] = csrfToken;
  const response = await fetch(`${basePath}${path}`, {...options, headers});
  if (!response.ok) {
    let message = `HTTP ${response.status}`;
    try { const body = await response.json(); message = typeof body.detail === 'string' ? body.detail : (body.reason || message); } catch {}
    throw new Error(message);
  }
  return response.status === 204 ? null : response.json();
}

const isAdmin = () => identity?.auth_type !== 'session' && Boolean(identity?.scopes?.includes('admin'));
const canManage = () => identity?.auth_type === 'session' || isAdmin();
const canManageProject = () => isAdmin() || Boolean(currentProject()?.can_manage);
const can = scope => isAdmin() || Boolean(identity?.scopes?.includes(scope));
const currentProject = () => projects.find(item => item.id === project);
function resolveProjectReference(reference) {
  if (!reference) return null;
  const exact = projects.find(item => item.id === reference);
  if (exact) return exact;
  const matches = projects.filter(item => item.slug === reference);
  return matches.length === 1 ? matches[0] : null;
}
const projectsInOrganization = () => projects.filter(item => item.organization_id === organization);
function esc(value) { const node = document.createElement('div'); node.textContent = String(value ?? ''); return node.innerHTML; }
function fmt(value) { if (!value) return '—'; try { return new Intl.DateTimeFormat('ru', {dateStyle: 'medium', timeStyle: 'short'}).format(new Date(value)); } catch { return value; } }
function notify(message) { const toast = $('#toast'); toast.textContent = message; toast.classList.add('show'); clearTimeout(toastTimer); toastTimer = setTimeout(() => toast.classList.remove('show'), 2800); }
function resetDocumentation() { documentationItems = []; selectedDocumentId = ''; selectedDocument = null; documentationLoaded = false; }
function showError(error, target = '#login-error') { const node = $(target); if (node) node.textContent = error?.message || String(error); }

function renderMarkdown(source) {
  const inline = value => esc(value).replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|([^\]]+))?\]\]/g, (_, target, label) => `<button class="wiki-link" data-wiki-target="${esc(target.trim())}">${esc((label || target).trim())}</button>`).replace(/\[([^\]]+)\]\(([^)]+)\)/g, '$1');
  let html = '', list = false, code = false, buffer = [];
  const flushCode = () => { if (code) { html += `<pre><code>${esc(buffer.join('\n'))}</code></pre>`; buffer = []; code = false; } };
  for (const line of String(source || '').split('\n')) {
    if (line.startsWith('```')) { if (code) flushCode(); else code = true; continue; }
    if (code) { buffer.push(line); continue; }
    const heading = line.match(/^(#{1,4})\s+(.+)$/);
    if (heading) { if (list) { html += '</ul>'; list = false; } const level = heading[1].length; html += `<h${level}>${inline(heading[2])}</h${level}>`; continue; }
    if (/^-\s+/.test(line)) { if (!list) { html += '<ul>'; list = true; } html += `<li>${inline(line.replace(/^-\s+/, ''))}</li>`; continue; }
    if (list) { html += '</ul>'; list = false; }
    if (line.trim()) html += `<p>${inline(line)}</p>`;
  }
  if (list) html += '</ul>'; flushCode(); return html;
}
function renderDocumentationTree() {
  const children = (parent, depth = 0) => documentationItems.filter(item => (item.parent_id || '') === (parent || '')).map(item => { const folder = item.kind === 'folder', collapsed = collapsedDocumentFolders.has(item.id); return `<div class="documentation-node document-depth-${Math.min(depth, 8)}"><div class="documentation-row">${folder ? `<button class="document-toggle" data-document-toggle="${item.id}" aria-label="${collapsed ? 'Раскрыть' : 'Свернуть'}">${collapsed ? '›' : '⌄'}</button>` : '<span class="document-page-icon">¶</span>'}<button data-document-id="${item.id}" class="documentation-link ${item.id === selectedDocumentId ? 'active' : ''}"><strong>${esc(item.title)}</strong>${folder ? '' : `<small>${item.content_chars || 0} символов · v${item.version}</small>`}</button></div>${folder && !collapsed ? `<div class="documentation-children">${children(item.id, depth + 1)}</div>` : ''}</div>`; }).join('');
  $('#documentation-tree').innerHTML = `<button class="documentation-link documentation-start ${!selectedDocumentId ? 'active' : ''}" data-document-start><strong>Начать здесь</strong><small>Цель, правила и текущая работа</small></button>${children('') || '<div class="empty">Документов пока нет. Добавьте проверенное описание проекта.</div>'}`;
}
function renderProjectGuide() {
  const item = currentProject(), pages = documentationItems.filter(row => row.kind === 'page');
  const active = tasks.filter(row => !['done', 'cancelled'].includes(row.status));
  const focus = active.find(row => row.status === 'in_progress') || active.find(row => row.status === 'ready') || active[0];
  const searchable = pages.map(row => `${row.title} ${row.summary || ''}`.toLocaleLowerCase()).join(' ');
  const coverage = [
    ['Назначение и возможности', /(продукт|product|назначен|возможност)/],
    ['Архитектура и безопасность', /(архитект|architecture|безопас|security)/],
    ['Запуск и эксплуатация', /(запуск|эксплуатац|operation|deploy|установ)/],
    ['Порядок работы', /(работ|workflow|процесс|подключен|onboarding)/],
  ];
  const missing = coverage.filter(([, pattern]) => !pattern.test(searchable)).map(([label]) => label);
  const instructions = item?.instructions?.trim();
  const boundedInstructions = instructions && instructions.length > 1600 ? `${instructions.slice(0, 1600)}…` : instructions;
  $('#documentation-content').innerHTML = `<div class="document-header"><div><p class="document-meta">НАЧАТЬ ЗДЕСЬ · ПУТЕВОДИТЕЛЬ ДЛЯ НОВОГО УЧАСТНИКА</p><h1>${esc(item?.name || 'Проект')}</h1><p class="document-summary">Назначение, правила, устройство проекта и одно действие для продолжения.</p></div></div><article class="document-body project-guide"><h2>Что это за проект</h2><p>${esc(boundedInstructions || 'Назначение проекта ещё не описано. Владелец должен добавить его в инструкции проекта до передачи работы.')}</p><h2>С чего начать</h2>${focus ? `<section class="guide-focus"><strong>${esc(focus.key)} · ${esc(focus.title)}</strong><p>${esc(focus.description || focus.progress_summary || 'Описание результата ещё не заполнено.')}</p><small>Следующий шаг</small><p>${esc(focus.next_step || 'Следующий шаг не указан — уточните его перед началом работы.')}</p><button data-guide-task="${esc(focus.id)}">Открыть карточку</button></section>` : '<p>Активной работы нет. Создайте карточку с ожидаемым результатом и следующим шагом.</p>'}<h2>Как устроен проект</h2>${pages.length ? `<div class="guide-pages">${pages.map(row => `<button data-guide-document="${esc(row.id)}"><strong>${esc(row.title)}</strong><span>${esc(row.summary || 'Краткое описание не заполнено.')}</span></button>`).join('')}</div>` : '<p>Проверенных страниц пока нет. Проект ещё не готов к самостоятельному знакомству.</p>'}<h2>Правила проекта</h2><p>${instructions ? 'Обязательные правила приведены выше. Подробные процедуры открывайте в соответствующих страницах, а не восстанавливайте из чата.' : 'Правила ещё не зафиксированы.'}</p>${missing.length ? `<section class="guide-gaps"><h2>Что ещё нужно описать</h2><ul>${missing.map(label => `<li>${esc(label)}</li>`).join('')}</ul></section>` : '<p class="guide-ready">Основные темы для самостоятельного знакомства представлены.</p>'}</article>`;
}
async function openDocumentation(nodeId = '') {
  if (!documentationLoaded) { const result = await api(`/api/v1/projects/${encodeURIComponent(project)}/documentation`); documentationItems = result.items || []; documentationLoaded = true; }
  selectedDocumentId = nodeId || selectedDocumentId || '';
  renderDocumentationTree();
  if (!selectedDocumentId) { selectedDocument = null; renderProjectGuide(); return; }
  selectedDocument = await api(`/api/v1/projects/${encodeURIComponent(project)}/documentation/${encodeURIComponent(selectedDocumentId)}`);
  if (selectedDocument.kind === 'folder') { $('#documentation-content').innerHTML = `<div class="document-header"><div><p class="document-meta">ПАПКА</p><h1>${esc(selectedDocument.title)}</h1></div><button data-edit-document class="document-menu">•••</button></div><p>${esc(selectedDocument.summary || 'Раздел проектной документации.')}</p>`; return; }
  const links = await api(`/api/v1/projects/${encodeURIComponent(project)}/documentation/${encodeURIComponent(selectedDocumentId)}/links`);
  const props = Object.entries(selectedDocument.properties || {}).map(([key, value]) => `<span><strong>${esc(key)}</strong>: ${esc(value)}</span>`).join('');
  const aliases = (selectedDocument.aliases || []).map(value => `<span>${esc(value)}</span>`).join('');
  const related = [...(links.backlinks || []).map(item => `<button data-document-id="${item.node_id}">← ${esc(item.title)}</button>`), ...(links.outgoing || []).filter(item => item.resolved).map(item => `<button data-document-id="${item.node_id}">→ ${esc(item.label)}</button>`)].join('');
  $('#documentation-content').innerHTML = `<div class="document-header"><div><p class="document-meta">ОБНОВЛЕНО ${fmt(selectedDocument.updated_at)} · ВЕРСИЯ ${selectedDocument.version}${selectedDocument.source_path ? ` · ${esc(selectedDocument.source_path)}` : ''}</p><h1>${esc(selectedDocument.title)}</h1><p class="document-summary">${esc(selectedDocument.summary || '')}</p>${props || aliases ? `<div class="document-properties">${props}${aliases}</div>` : ''}</div><button data-edit-document class="document-menu">•••</button></div><article class="document-body">${renderMarkdown(selectedDocument.content)}</article><aside class="document-relations"><h2>Связи страницы</h2>${related || '<p>Добавьте ссылку вида [[Название страницы]], чтобы связать знания.</p>'}${(links.unresolved || []).length ? `<p class="document-unresolved">Не найдены: ${links.unresolved.map(item => esc(item.label)).join(', ')}</p>` : ''}<small>Локальный граф: ${(links.graph?.nodes || []).length} узлов · ${(links.graph?.edges || []).length} связей</small></aside>`;
}

function openDocumentDialog(kind, existing = null) {
  const form = $('#document-form'); form.reset();
  form.elements.kind.value = existing?.kind || kind; form.elements.node_id.value = existing?.id || ''; form.elements.expected_version.value = existing?.version || '';
  form.elements.title.value = existing?.title || ''; form.elements.summary.value = existing?.summary || ''; form.elements.content.value = existing?.content || ''; form.elements.change_reason.value = '';
  form.elements.aliases.value = (existing?.aliases || []).join(', '); form.elements.properties.value = Object.entries(existing?.properties || {}).map(([key, value]) => `${key}: ${value ?? ''}`).join('\n');
  $('#document-parent').innerHTML = '<option value="">В корне</option>' + documentationItems.filter(item => item.kind === 'folder' && item.id !== existing?.id).map(item => `<option value="${item.id}">${esc(item.title)}</option>`).join('');
  $('#document-parent').value = existing?.parent_id || '';
  $('#document-work-item').innerHTML = '<option value="">Без связи</option>' + tasks.map(item => `<option value="${item.key}">${esc(item.display_label)}</option>`).join('');
  $('#document-work-item').value = existing?.work_item_id ? (tasks.find(item => item.id === existing.work_item_id)?.key || '') : '';
  $$('.document-page-field').forEach(node => node.hidden = form.elements.kind.value !== 'page'); $$('.document-edit-field').forEach(node => node.hidden = !existing);
  if (form.elements.kind.value === 'page') loadDocumentTemplates().catch(error => notify(error.message));
  $('#document-dialog-title').textContent = existing ? 'Изменить документ' : (kind === 'folder' ? 'Новая папка' : 'Новая Markdown-страница'); openDialog('document-dialog');
}

const routeSections = {overview: 'connect', inbox: 'inbox', work: 'connect', board: 'connect', flow: 'connect', coordination: 'connect', documentation: 'connect', context: 'connect', people: 'workspace', connect: 'connect', settings: 'settings'};
function routePathname() { const prefix = basePath.replace(/\/$/, ''); const path = location.pathname.startsWith(prefix) ? location.pathname.slice(prefix.length) : location.pathname; return path || '/'; }
routeSections.knowledge = 'knowledge'; routeSections.observe = 'observe';
routeSections.documentation = 'projectdocs';
function parseRoute() {
  const parts = routePathname().split('/').filter(Boolean).map(value => { try { return decodeURIComponent(value); } catch { return value; } });
  if (parts[0] === 'app' && parts[1] === 'workspaces' && parts[2]) return {view: 'account', accountSection: 'workspace', workspaceSlug: parts[2]};
  if (parts[0] === 'app' && parts[1] === 'connect') return {view: 'connect'};
  if (parts[0] === 'app' && parts[1] === 'pricing') return {view: 'pricing'};
  if (parts[0] === 'app') return {view: parts[1] === 'account' ? 'account' : 'home', accountSection: ['profile','projects','organizations','security'].includes(parts[2]) ? parts[2] : 'profile'};
  if (parts[0] === 'invite' && parts[1]) return {view: 'invite', inviteId: parts[1]};
  const pendingInvite = sessionStorage.getItem('continuara_pending_invite_id');
  if (!parts.length && pendingInvite) return {view: 'invite', inviteId: pendingInvite};
  if (parts[0] === 'projects' && parts[1]) {
    const section = parts[2] || 'connect';
    return {project: parts[1], view: routeSections[section] || 'overview', workSection: ['flow','coordination'].includes(section) ? section : (section === 'work' ? 'current' : 'board'), task: section === 'work' ? parts[3] || '' : ''};
  }
  return {view: 'home'};
}
function routeFor(view = currentView) {
  let path;
  if (view === 'home') path = '/app';
  else if (view === 'pricing') path = '/app/pricing';
  else if (view === 'connect' && (connectMode !== 'current' || !project)) path = '/app/connect';
  else if (view === 'account' && currentAccountSection === 'workspace' && currentWorkspaceSlug) path = `/app/workspaces/${encodeURIComponent(currentWorkspaceSlug)}`;
  else if (view === 'account') path = `/app/account/${currentAccountSection}`;
  else if (!project) path = '/app';
  else if (view === 'board') {
    if (currentWorkSection === 'board') path = `/projects/${encodeURIComponent(project)}/board`;
    else if (currentWorkSection === 'flow') path = `/projects/${encodeURIComponent(project)}/flow`;
    else if (currentWorkSection === 'coordination') path = `/projects/${encodeURIComponent(project)}/coordination`;
    else { const item = tasks.find(row => row.id === selectedTaskId); path = `/projects/${encodeURIComponent(project)}/work${item ? `/${encodeURIComponent(item.key)}` : ''}`; }
  } else {
    const section = {workspace: 'people', connect: 'connect', inbox: 'inbox', settings: 'settings', projectdocs: 'documentation', knowledge: 'knowledge', observe: 'observe'}[view] || 'connect';
    path = `/projects/${encodeURIComponent(project)}/${section}`;
  }
  const query = new URLSearchParams(location.search); query.delete('connect');
  const suffix = query.toString();
  return `${basePath}${path}${suffix ? `?${suffix}` : ''}`;
}
function syncRoute(mode = 'push') {
  const target = routeFor();
  if (`${location.pathname}${location.search}` === target) return;
  history[mode === 'replace' ? 'replaceState' : 'pushState']({view: currentView, project, task: selectedTaskId}, '', target);
}
function placeWorkDetail() { const detail = $('#work-detail'), mount = currentWorkSection === 'current' ? $('#hierarchy-detail-mount') : currentWorkSection === 'board' ? $('#board-detail-mount') : null; if (detail && mount && detail.parentElement !== mount) mount.append(detail); if (detail) detail.hidden = !mount; }
function selectWorkSection(name) { currentWorkSection = ['todo','current','board','flow','coordination'].includes(name) ? name : 'todo'; $$('[data-work-section]').forEach(node => node.classList.toggle('active', node.dataset.workSection === currentWorkSection)); $$('[data-work-panel]').forEach(node => node.hidden = node.dataset.workPanel !== currentWorkSection); placeWorkDetail(); }
function selectAccountSection(name) { currentAccountSection = ['profile','projects','organizations','workspace','security'].includes(name) ? name : 'profile'; $$('[data-account-section]').forEach(node => node.classList.toggle('active', node.dataset.accountSection === currentAccountSection)); $$('[data-account-panel]').forEach(node => node.hidden = node.dataset.accountPanel !== currentAccountSection); }

async function boot() {
  localizeStaticControls();
  try {
    const [health, registration] = await Promise.all([api('/health'), api('/api/v1/auth/registration')]);
    registrationStatus = registration;
    $('#bootstrap-panel').hidden = health.bootstrapped || registration.enabled; $('#login-panel').hidden = !health.bootstrapped && !registration.enabled; $('#show-registration').hidden = !registration.enabled; $('#email-login-form').hidden = !registration.email; $('#github-login').hidden = !registration.github; $('#oidc-login').hidden = !registration.oidc; $('#oidc-login').textContent = `Войти через ${registration.oidc_label || 'OpenID Connect'}`;
    if (health.bootstrapped) {
      try { await connect(); return; } catch {}
    }
  } catch (error) { showError(error); }
  if (parseRoute().view === 'invite') await showInvitePage(false);
  else showPublic();
}

function finishBoot() { document.documentElement.classList.remove('app-booting'); enableAnnotationMode(); }
function showPublic() { $('#login').hidden = false; $('#invite-page').hidden = true; $('#app').hidden = true; finishBoot(); }
function showApp() { $('#login').hidden = true; $('#invite-page').hidden = true; $('#app').hidden = false; $('#auth-panel').hidden = true; document.body.classList.remove('auth-open'); finishBoot(); }

async function showInvitePage(authenticated) {
  const route = parseRoute(), inviteId = route.inviteId || sessionStorage.getItem('continuara_pending_invite_id');
  const secret = inviteId ? sessionStorage.getItem(`continuara_invite_secret_${inviteId}`) : '';
  $('#login').hidden = true; $('#app').hidden = true; $('#invite-page').hidden = false; finishBoot();
  const preview = $('#invite-preview'), actions = $('#invite-actions');
  $('#accept-project-invite').hidden = !authenticated; $('#invite-login').hidden = authenticated; $('#invite-register').hidden = authenticated; actions.hidden = true;
  if (!inviteId || !secret) { preview.innerHTML = '<h1>Ссылка неполная</h1><p>Попросите владельца проекта создать новую ссылку приглашения.</p>'; return; }
  try {
    const invitation = await api(`/api/v1/invitations/${encodeURIComponent(inviteId)}/preview`, {method: 'POST', body: JSON.stringify({secret})});
    preview.innerHTML = `<h1>${esc(invitation.project_name)}</h1><p>${esc(invitation.inviter_name)} приглашает вас работать над проектом в пространстве «${esc(invitation.workspace_name)}».</p><div class="invite-meta"><div><small>Роль</small><strong>${esc(invitation.project_role)}</strong></div><div><small>Ссылка действует до</small><strong>${fmt(invitation.expires_at)}</strong></div></div><p>${authenticated ? 'После подтверждения проект появится в вашем кабинете.' : 'Войдите или создайте аккаунт — после подтверждения проект появится в вашем кабинете.'}</p>`;
    actions.hidden = false;
  } catch { preview.innerHTML = '<h1>Приглашение недоступно</h1><p>Ссылка уже использована, отозвана или истекла. Попросите владельца проекта создать новую.</p>'; }
}

function enableAnnotationMode() {
  if (window.mountContinuaraAgentation) { window.mountContinuaraAgentation(); return; }
  if (document.querySelector('script[data-continuara-agentation]')) return;
  const script = document.createElement('script');
  script.dataset.continuaraAgentation = 'true';
  script.src = `${basePath}/static/agentation.js`;
  script.onload = () => { window.mountContinuaraAgentation(); notify('Режим разметки включён. Комментарии хранятся локально до копирования.'); };
  script.onerror = () => notify('Не удалось включить режим разметки');
  document.head.appendChild(script);
}

function localizeStaticControls() {
  const labels = {task: 'Задача', epic: 'Эпик', milestone: 'Этап', backlog: 'Бэклог', ready: 'Можно начинать', in_progress: 'В работе', blocked: 'Заблокировано', done: 'Завершено', cancelled: 'Отменено'};
  $$('select option').forEach(option => { if (labels[option.value]) option.textContent = labels[option.value]; });
  const editTitle = $('#edit-task-dialog h2'); if (editTitle) editTitle.textContent = 'Редактировать задачу';
}

async function connect() {
  const route = parseRoute();
  [identity, projects, organizations] = await Promise.all([api('/api/v1/auth/me'), api('/api/v1/projects'), api('/api/v1/organizations')]);
  if (identity.auth_type === 'session' && !csrfToken) { const csrf = await api('/api/v1/auth/csrf'); csrfToken = csrf.csrf_token; sessionStorage.setItem('continuara_csrf', csrfToken); }
  if (identity.auth_type === 'session') [account, workspaceOverview] = await Promise.all([api('/api/v1/account'), api('/api/v1/account/workspaces')]);
  else { account = null; workspaceOverview = []; }
  if (route.view === 'invite') { await showInvitePage(identity.auth_type === 'session'); return; }
  if (!projects.length && !canManage()) throw new Error('Для токена нет доступных проектов');
  const routedProject = resolveProjectReference(route.project);
  const rememberedProject = resolveProjectReference(sessionStorage.getItem('cmh_project'));
  project = (route.project ? routedProject : rememberedProject || projects[0])?.id || '';
  currentWorkspaceSlug = route.workspaceSlug || '';
  const routedOrganization = organizations.find(item => item.slug === currentWorkspaceSlug)?.id;
  const preferredOrganization = routedOrganization || sessionStorage.getItem('continuara_organization');
  organization = routedProject?.organization_id || (organizations.some(item => item.id === preferredOrganization) ? preferredOrganization : (currentProject()?.organization_id || organizations[0]?.id || ''));
  if (!route.project && !projectsInOrganization().some(item => item.id === project)) project = projectsInOrganization()[0]?.id || '';
  if (project) sessionStorage.setItem('cmh_project', project);
  else sessionStorage.removeItem('cmh_project');
  renderShell();
  if (!project && canManage() && !route.project) openDialog('project-dialog');
  selectedTaskId = route.task || '';
  await refresh();
  showApp();
  currentWorkSection = route.workSection || 'board'; currentAccountSection = route.accountSection || 'profile'; selectWorkSection(currentWorkSection); selectAccountSection(currentAccountSection);
  if (route.project && route.view === 'connect') connectMode = 'current';
  const initialView = new URLSearchParams(location.search).get('connect') === '1' && project ? 'connect' : (route.project && !routedProject ? 'home' : route.view);
  await openView(initialView, {historyMode: 'replace'});
  if (route.project && !routedProject) notify('Ссылка проекта неоднозначна или недоступна. Выберите проект в кабинете.');
}

function renderShell() {
  $('#organization').innerHTML = organizations.map(item => `<option value="${esc(item.id)}" ${item.id === organization ? 'selected' : ''}>${esc(item.name)}</option>`).join('');
  $('#project').innerHTML = projectsInOrganization().map(item => `<option value="${esc(item.id)}" ${item.id === project ? 'selected' : ''}>${esc(item.name)}</option>`).join('');
  const projectNav = $('#project-nav'); if (projectNav) projectNav.innerHTML = projects.map(item => `<option value="${esc(item.id)}" ${item.id === project ? 'selected' : ''}>${esc(item.name)}</option>`).join('');
  const projectMeta = $('.project-meta');
  if (projectMeta && !$('#settings-api-docs')) projectMeta.insertAdjacentHTML('beforeend', `<a id="settings-api-docs" class="settings-api-docs" href="${basePath}/docs" target="_blank" rel="noopener">Документация API →</a>`);
  const workspaceTree = $('#sidebar-workspace-tree');
  if (workspaceTree) workspaceTree.innerHTML = organizations.map(org => {
    const rows = projects.filter(item => item.organization_id === org.id && item.status !== 'archived' && !(item.slug === 'default' && item.name === 'My project' && !item.instructions));
    return `<section class="sidebar-workspace"><div class="sidebar-workspace-title"><span>W</span><strong>${esc(org.name)}</strong></div><div class="sidebar-workspace-projects">${rows.map(item => `<button class="sidebar-project-link ${item.id === project ? 'active' : ''}" data-enter-project="${esc(item.id)}"><span>${esc(item.name.slice(0, 1).toUpperCase())}</span><strong>${esc(item.name)}</strong></button>`).join('') || '<small>Нет доступных проектов</small>'}</div></section>`;
  }).join('') || '<small class="sidebar-empty">Пространств пока нет</small>';
  const headerActions = $('.header-actions'); if (headerActions) headerActions.style.display = 'flex';
  $('#connection-badge').textContent = identity?.auth_type === 'session' ? 'Личная сессия' : (isAdmin() ? 'Admin token' : 'Project token');
  $$('.admin-only').forEach(node => node.hidden = !canManage());
  $$('.human-only').forEach(node => node.hidden = identity?.auth_type !== 'session');
  $('#new-task').hidden = !can('tasks:write') || !project; $('#new-defect').hidden = !can('tasks:write') || !project; $('#new-request').hidden = !can('tasks:write') || !project; $('#new-memory').hidden = !can('memory:write') || !project; $('#new-resource').hidden = !can('memory:write') || !project;
  renderIdentity(); renderCommands();
}

async function refreshOrganization() {
  if (!organization || !canManageProject()) return;
  [organizationPeople, teams] = await Promise.all([api(`/api/v1/organizations/${encodeURIComponent(organization)}/users`), api(`/api/v1/organizations/${encodeURIComponent(organization)}/teams`)]);
  teams = await Promise.all(teams.map(async team => ({...team, members: await api(`/api/v1/teams/${encodeURIComponent(team.id)}/members`)})));
}

async function refreshWorkspace() {
  people = project ? await api(`/api/v1/projects/${encodeURIComponent(project)}/participants`) : [];
  if (!canManageProject()) { organizationPeople = []; teams = []; grants = []; projectInvites = []; devices = []; tokens = []; audit = []; operationsStatus = null; return; }
  await refreshOrganization();
  if (!project) { grants = []; devices = []; tokens = await api('/api/v1/auth/tokens'); return; }
  [tokens, devices, grants, projectInvites] = await Promise.all([api('/api/v1/auth/tokens'), api(`/api/v1/projects/${encodeURIComponent(project)}/devices`), api(`/api/v1/projects/${encodeURIComponent(project)}/grants`), api(`/api/v1/projects/${encodeURIComponent(project)}/invites`)]);
}

async function refresh() {
  const indicator = $('#loading-indicator'); if (indicator) indicator.hidden = false;
  try {
    tasks = []; memories = []; resources = []; lessonProposals = []; requests = [];
    projectRevisions = []; projectMilestones = []; flowData = null; planProposals = []; attention = null;
    selectedTaskId = ''; selectedActivities = []; selectedWorkflow = null; projectQuality = null;
    workspaceLoaded = false; trashLoaded = false; renderAll();
  } catch (error) {
    notify('Не удалось обновить проект. Проверьте соединение и повторите действие.');
    throw error;
  } finally { if (indicator) indicator.hidden = true; }
}

function renderAll() { renderHome(); renderProject(); renderAttention(); renderTodo(); renderBoard(); renderWorkTree(); renderWorkDetail(); renderRequests(); renderLessonProposals(); renderFlow(); renderPlanProposals(); renderResources(); renderMemories(); renderContextControls(); renderContextBriefing(); renderTokens(); renderDevices(); renderOverview(); renderWorkspace(); renderProjectVersions(); renderTrash(); renderAccount(); renderCommands(); populateDialogs(); }
function renderHome() {
  const isPlaceholder = item => item.slug === 'default' && item.name === 'My project' && !item.instructions;
  const visibleProjects = projects.filter(item => !isPlaceholder(item));
  const projectRows = rows => `<div class="workspace-project-table"><div class="workspace-project-header"><span>Проект</span><span>Пространство</span><span>Доступ</span><span>Действия</span></div>${rows.map(item => `<article class="workspace-project-row"><div class="workspace-project-copy"><strong>${esc(item.name)}</strong><small>${esc(item.slug)}</small></div><div><strong>${esc(organizations.find(org => org.id === item.organization_id)?.name || 'Личное пространство')}</strong></div><span>${item.can_manage ? 'Можно управлять ключами и участниками' : 'Доступ участника'}</span><div class="workspace-project-actions"><button data-enter-project="${esc(item.id)}">Управлять</button>${item.can_manage ? `<button class="ghost-dark" data-project-status="${esc(item.id)}" data-next-status="${item.status === 'archived' ? 'active' : 'archived'}">${item.status === 'archived' ? 'Вернуть' : 'В архив'}</button>` : ''}</div></article>`).join('')}</div>`;
  const overviewById = new Map(workspaceOverview.map(item => [item.id, item]));
  const personalWorkspace = organizations.find(org => org.id === organization) || organizations[0];
  const workspaceBlock = (org, personal = false) => { const rows = (overviewById.get(org.id)?.projects || []).filter(item => !(item.slug === 'default' && item.name === 'My project')), activeRows = rows.filter(item => item.status !== 'archived'), archivedRows = rows.filter(item => item.status === 'archived'); return `<section class="workspace-block"><div class="workspace-block-head"><div class="workspace-block-identity"><div class="workspace-glyph">W</div><div><span>${personal ? 'МОЁ ПРОСТРАНСТВО' : org.owner_id === identity?.user_id ? 'СОЗДАНО МНОЙ' : 'ОБЩЕЕ ПРОСТРАНСТВО'}</span><h2>${esc(org.name)}</h2><p>${activeRows.length ? `${activeRows.length} ${activeRows.length === 1 ? 'проект' : activeRows.length < 5 ? 'проекта' : 'проектов'}` : 'Активных проектов пока нет'}</p></div></div>${personal ? '<button class="workspace-connect-top" data-connect-mode="discover">+ Подключить Codex</button>' : ''}</div><div class="workspace-projects">${activeRows.length ? projectRows(activeRows) : personal ? '<div class="workspace-empty"><strong>Проектов пока нет</strong><p>Подключите рабочую директорию — проект появится здесь автоматически.</p></div>' : '<div class="workspace-empty"><p>В этом пространстве пока нет доступных проектов.</p></div>'}${archivedRows.length ? `<details class="workspace-archive"><summary>Архив · ${archivedRows.length}</summary>${projectRows(archivedRows)}</details>` : ''}</div></section>`; };
  $('#workspace-structure').innerHTML = organizations.length ? organizations.map(org => workspaceBlock(org, org.id === personalWorkspace?.id)).join('') : '<section class="workspace-block"><div class="empty">Рабочее пространство пока недоступно.</div></section>';
  const owned = $('#owned-projects'); if (owned) owned.innerHTML = '';
  $('#shared-projects').innerHTML = '';
}
function renderProject() { const item = currentProject(); if (!item) return; $('#project-title').textContent = item.name; $('#sidebar-project-name').textContent = item.name; const connectSlug = $('#connect-project-slug'); if (connectSlug) connectSlug.textContent = item.slug; $('#project-summary').textContent = item.instructions || 'Добавьте инструкции проекта, чтобы каждый подключённый harness получал одинаковые правила.'; $('#meta-name').textContent = item.name; $('#meta-slug').textContent = item.slug; $('#meta-id').textContent = item.id; $('#meta-updated').textContent = fmt(item.updated_at); }
function renderOverview() {
  const active = tasks.filter(item => !['done', 'cancelled'].includes(item.status));
  const focus = active.find(item => item.status === 'in_progress') || active[0];
  $('#metric-active').textContent = String(active.length); $('#metric-memory').textContent = String(memories.length); $('#metric-clients').textContent = canManage() ? String(devices.filter(item => !item.revoked_at).length) : '1'; $('#metric-next').textContent = focus?.next_step || 'Не задан'; $('#overview-next-title').textContent = focus ? `Продолжить: ${focus.title}` : 'Создать первую работу'; $('#service-endpoint').textContent = `${location.origin}${basePath}/mcp`;
  const list = $('#overview-task-list');
  list.innerHTML = active.length ? active.map(item => {
    const state = statusLabels[item.status] || item.status;
    const summary = item.progress_summary || item.description || 'Описание и прогресс пока не заполнены.';
    const next = item.next_step || 'Следующий шаг не указан.';
    return `<button class="overview-task ${item.id === focus?.id ? 'current' : ''}" data-overview-task="${esc(item.id)}"><span class="overview-task-meta"><b>${esc(item.key)}</b><i>${esc(state)}</i></span><strong>${esc(item.title)}</strong><span class="overview-task-copy">${esc(summary)}</span><span class="overview-task-next"><b>Дальше</b>${esc(next)}</span></button>`;
  }).join('') : '<div class="empty"><strong>Активных задач пока нет.</strong><p>Создайте работу или подключите агента — новая карточка появится здесь вместе с описанием и следующим шагом.</p><button data-open-view="board">Создать задачу</button></div>';
  const quality = $('#project-quality');
  if (quality) quality.innerHTML = projectQuality ? `<div class="quality-score ${esc(projectQuality.status)}"><strong>${projectQuality.score}</strong><span>из 100<br>${esc(qualityStatuses[projectQuality.status] || projectQuality.status)}</span></div><div class="quality-content"><h2>Качество состояния проекта</h2><p>Расчёт по заполненности работы, возможности продолжения, запускам, точкам сохранения, контексту и итогам. Без субъективной оценки ИИ.</p><div class="quality-gaps">${projectQuality.gaps.length ? projectQuality.gaps.slice(0, 4).map(item => `<button data-open-view="${esc(item.view)}"><span class="quality-severity ${esc(item.severity)}"></span><span><strong>${esc(item.title)}</strong><small>${esc(item.detail)}</small></span><b>${esc(item.action)} →</b></button>`).join('') : '<div class="quality-ok">Критичных пробелов не найдено. Состояние проекта можно безопасно передавать следующему агенту.</div>'}</div></div>` : '';
}

const statuses = [['backlog', 'Бэклог'], ['ready', 'Можно начинать'], ['in_progress', 'В работе'], ['blocked', 'Заблокировано'], ['done', 'Завершено']];
const statusLabels = Object.fromEntries([...statuses, ['cancelled', 'Отменено']]);
const workTypes = {task: 'Задача', epic: 'Эпик', milestone: 'Этап'};
const priorityLabels = {0: 'P0 · Критично — сервис недоступен', 1: 'P1 · Срочно — сильный ущерб', 2: 'P2 · Обычно — плановая работа', 3: 'P3 · Низко — можно отложить', 4: 'P4 · Когда-нибудь'};
const memoryKinds = {fact: 'Факт', decision: 'Решение', procedure: 'Процедура', preference: 'Предпочтение', lesson: 'Вывод', note: 'Заметка', evidence: 'Подтверждение', outcome: 'Результат'};
const memoryStatuses = {active: 'Актуально', unverified: 'Нужно проверить', confirmed: 'Подтверждено', superseded: 'Заменено', archived: 'В архиве'};
const qualityStatuses = {healthy: 'Хорошее состояние', attention: 'Нужно внимание', critical: 'Критичные пробелы', empty: 'Проект не заполнен'};
const resourceStatuses = {active: 'Актуально', stale: 'Источник изменился', archived: 'В архиве'};
const resourceKinds = {document: 'Документ', repository: 'Репозиторий', url: 'Ссылка', artifact: 'Артефакт', reference: 'Справочник'};
const objectTypes = {work_item: 'Задача', memory: 'Знание', resource: 'Источник'};
const activityLabels = {'task.created': 'Задача создана', 'task.updated': 'Задача обновлена', 'run.started': 'Агент начал работу', 'run.finished': 'Агент завершил работу', 'checkpoint.created': 'Состояние сохранено', 'work_item.closeout': 'Работа завершена с итогом', 'work_item.closed': 'Работа завершена', 'lesson.accepted': 'Вывод принят', 'lesson.rejected': 'Вывод отклонён', 'request.created': 'Запрос создан', 'request.waiting': 'Ожидается ответ', 'request.acknowledged': 'Запрос принят', 'request.answered': 'Получен ответ', 'request.resumed': 'Работа продолжена', 'request.resolved': 'Запрос завершён', 'request.cancelled': 'Запрос отменён', 'request.expired': 'Срок запроса истёк', 'resource.created': 'Источник добавлен', 'resource.updated': 'Источник обновлён', 'resource.fingerprint_changed': 'Источник изменился', 'memory.created': 'Знание добавлено', 'memory.updated': 'Знание обновлено'};
const workflowStages = {planned: 'Можно начинать', executing: 'Агент работает', restart_ready: 'Можно продолжить', waiting: 'Ожидает решения', waiting_external: 'Ожидает ответа', closed: 'Работа завершена'};
const workflowSteps = {plan: 'План', run: 'Выполнение', activity: 'Ход работы', checkpoint: 'Точка продолжения', closeout: 'Итог', lesson_review: 'Проверка выводов', durable_memory: 'Знания проекта'};
const workflowIssues = {missing_description: 'Не описана цель', missing_acceptance_criteria: 'Нет критериев результата', missing_next_step: 'Не указан следующий шаг', unfinished_dependencies: 'Есть незавершённые зависимости', missing_structured_closeout: 'Не оформлен итог работы'};
const workflowActions = {'Review proposed lessons': 'Проверить предложенные выводы', 'No required action': 'Обязательных действий нет', 'Wait for or follow up on the linked Request': 'Дождаться ответа или напомнить адресату', 'Resolve dependencies or append an unblocked activity': 'Разобраться с зависимостями или снять блокировку', 'Publish a checkpoint before handoff or context compaction': 'Сохранить точку продолжения перед передачей работы', 'Start an attributable run': 'Запустить агента для этой задачи'};
const workflowLabel = (map, value) => map[value] || value;
function checklistProgress(item) { const rows = item.checklist || []; return rows.length ? {done: rows.filter(row => row.done).length, total: rows.length} : null; }
function card(item) { const priority = priorityLabels[item.priority] || `P${item.priority}`, progress = checklistProgress(item), overdue = item.due_at && new Date(item.due_at) < new Date() && item.status !== 'done'; return `<article class="card ${item.id === selectedTaskId ? 'selected' : ''} priority-border-${item.priority}" data-id="${esc(item.id)}" data-work-item="${esc(item.id)}"><div class="card-top"><span class="card-key">${esc(item.key)} · ${esc(workTypes[item.type] || 'Задача')}</span>${item.assignee_ref ? `<span class="assignee">${esc(item.assignee_ref)}</span>` : ''}</div><h3>${esc(item.title)}</h3>${(item.labels || []).length ? `<div class="card-labels">${item.labels.map(label => `<span>${esc(label)}</span>`).join('')}</div>` : ''}${item.progress_summary ? `<p class="card-progress">${esc(item.progress_summary)}</p>` : ''}${item.next_step ? `<p class="card-next"><b>Дальше</b>${esc(item.next_step)}</p>` : ''}<div class="card-footer"><span class="priority priority-${item.priority}" title="${esc(priority)}">P${item.priority}</span>${progress ? `<span class="check-progress ${progress.done === progress.total ? 'complete' : ''}">✓ ${progress.done}/${progress.total}</span>` : ''}${item.due_at ? `<time class="${overdue ? 'overdue' : ''}">${fmt(item.due_at)}</time>` : ''}</div></article>`; }
function renderTodo() { const mount = $('#todo-list'); if (!mount) return; const notes=tasks.filter(item=>(item.labels||[]).includes('quick-note') && !['done','cancelled'].includes(item.status)); const noteMount=$('#quick-notes'); if(noteMount) noteMount.innerHTML=notes.length?notes.map(item=>`<article class="todo-row"><span>${esc(item.title)}<small>${item.due_at?`Актуально до ${fmt(item.due_at)}`:'Без срока'}</small></span><button class="small ghost-dark" data-quick-note-trash="${esc(item.id)}" data-version="${item.version}">Удалить</button></article>`).join(''):'<p class="todo-empty">Буфер пуст</p>'; const groups = [['in_progress','Сейчас'],['ready','Дальше'],['backlog','Позже / бэклог'],['blocked','Ждёт']]; mount.innerHTML = groups.map(([status,label]) => { const rows = tasks.filter(item => item.type === 'task' && item.status === status && !(item.labels||[]).includes('quick-note')).sort((a,b) => a.priority-b.priority || String(a.due_at || '9999').localeCompare(String(b.due_at || '9999'))); return `<section class="todo-group"><h3>${label}<span>${rows.length}</span></h3>${rows.length ? rows.map(item => `<article class="todo-row"><button class="todo-open" data-work-item="${esc(item.id)}"><span>${esc(item.title)}</span><small>${esc(item.key)}${item.due_at ? ` · до ${fmt(item.due_at)}` : ''}</small></button><div>${status !== 'in_progress' ? `<button class="small ghost-dark" data-todo-status="in_progress" data-id="${esc(item.id)}">Сейчас</button>` : ''}<button class="small" data-todo-finish="${esc(item.id)}">Готово</button></div></article>`).join('') : '<p class="todo-empty">Пусто</p>'}</section>`; }).join(''); }

function renderAttention() {
  const mount = $('#attention-sections'); if (!mount) return;
  const count = attention?.count || 0, badge = $('#attention-nav-count');
  if (badge) { badge.textContent = String(count); badge.hidden = count === 0; }
  if (!attention) { mount.innerHTML = '<div class="empty">Откройте входящие, чтобы собрать актуальные пункты.</div>'; $('#attention-summary').innerHTML = ''; $('#attention-work-log').innerHTML = ''; return; }
  const sections = attention.sections || {}, refs = identityRefs();
  const definitions = [
    ['incoming_requests','Мне написали','Адресные вопросы, действия и согласования'],
    ['responses_received','Получены ответы','Ответы на отправленные мной запросы'],
    ['assigned_tasks','Назначено мне','Открытые задачи с моим назначением'],
    ['overdue_tasks','Просрочено','Открытая работа проекта с прошедшим сроком'],
    ['quick_notes','Разобрать заметки','Временный буфер: превратите в задачу, отложите или уберите'],
    ['knowledge_review','Проверить знания','Непроверенные утверждения не попадут в контекст возобновления'],
    ['freshness_due','Проверить источники','Плановая проверка выполняется подключённым агентом'],
  ];
  const requestRow = item => { const incoming = refs.has(String(item.to_principal)); let actions = ''; if (can('tasks:write') && incoming && item.status === 'pending') actions += `<button class="ghost-dark small" data-request-action="acknowledge" data-request-id="${esc(item.id)}">Принять</button>`; if (can('tasks:write') && incoming && ['pending','acknowledged'].includes(item.status)) actions += `<button class="small" data-request-action="answer" data-request-id="${esc(item.id)}">Ответить</button>`; if (can('tasks:write') && !incoming && item.status === 'answered') actions += `<button class="small" data-request-action="resolve" data-request-id="${esc(item.id)}">Завершить</button>`; return `<article class="attention-row"><div><span class="attention-kind">${incoming?'Входящее':'Ответ'} · ${esc(requestTypes[item.request_type] || item.request_type)}</span><strong>${esc(item.subject)}</strong><small>${esc(item.from_principal)} → ${esc(item.to_principal)}${item.due_at?` · до ${fmt(item.due_at)}`:''}</small></div><div>${actions}</div></article>`; };
  const taskRow = item => `<article class="attention-row"><div><span class="attention-kind">${esc(item.key)} · ${esc(statusLabels[item.status] || item.status)}</span><strong>${esc(item.title)}</strong><small>${item.due_at?`Срок ${fmt(item.due_at)}`:(item.next_step?`Дальше: ${esc(item.next_step)}`:'Следующий шаг не указан')}</small></div><button class="small ghost-dark" data-attention-work="${esc(item.id)}">Открыть</button></article>`;
  const noteRow = item => `<article class="attention-row"><div><span class="attention-kind">Быстрая заметка</span><strong>${esc(item.title)}</strong><small>${item.due_at?`Актуально до ${fmt(item.due_at)}`:'Без срока'}</small></div><div class="attention-actions"><button class="small" data-note-promote="${esc(item.id)}">В задачу</button><button class="small ghost-dark" data-note-snooze="${esc(item.id)}">Завтра</button><button class="danger-link" data-quick-note-trash="${esc(item.id)}" data-version="${item.version}">Готово</button></div></article>`;
  const reviewRow = item => `<article class="attention-row"><div><span class="attention-kind">${item.locator?'Источник':'Непроверенное знание'}</span><strong>${esc(item.title)}</strong><small>${item.locator?esc(item.locator):'Нужно подтвердить, заменить или архивировать'}</small></div><button class="small ghost-dark" data-open-view="memory">Проверить</button></article>`;
  const renderRow = (key,item) => key.includes('request') || key === 'responses_received' ? requestRow(item) : key === 'quick_notes' ? noteRow(item) : ['assigned_tasks','overdue_tasks'].includes(key) ? taskRow(item) : reviewRow(item);
  mount.innerHTML = definitions.map(([key,title,description]) => { const rows = sections[key] || []; return `<section class="panel attention-group ${rows.length?'':'attention-empty'}"><div class="section-head"><div><h2>${title}</h2><p>${description}</p></div><span class="count">${rows.length}</span></div>${rows.length?rows.map(item=>renderRow(key,item)).join(''):'<p class="todo-empty">Сейчас пусто</p>'}</section>`; }).join('');
  const activeCount = (attention.work_log?.doing || []).length, doneCount = (attention.work_log?.done || []).length;
  $('#attention-summary').innerHTML = `<article><span>Требует реакции</span><strong>${count}</strong></article><article><span>Сейчас в работе</span><strong>${activeCount}</strong></article><article><span>Недавно завершено</span><strong>${doneCount}</strong></article><small>Собрано ${fmt(attention.generated_at)} · данные не копируются в отдельную сущность</small>`;
  const logColumn = (title, rows, empty) => `<section><h3>${title}</h3>${rows.length?rows.map(taskRow).join(''):`<p class="todo-empty">${empty}</p>`}</section>`;
  $('#attention-work-log').innerHTML = logColumn('Делаем', attention.work_log?.doing || [], 'Активной работы нет') + logColumn('Сделали', attention.work_log?.done || [], 'Завершённых карточек пока нет');
}
function renderBoard() {
  const visible = visibleWorkIds();
  const labels = [...new Set(tasks.flatMap(item => item.labels || []))].sort(); $('#board-label').innerHTML = '<option value="">Все метки</option>' + labels.map(label => `<option ${label === boardLabel ? 'selected' : ''}>${esc(label)}</option>`).join('');
  const compare = boardSort === 'priority' ? ((a,b) => a.priority-b.priority || a.position-b.position) : boardSort === 'due' ? ((a,b) => (a.due_at || '9999').localeCompare(b.due_at || '9999')) : boardSort === 'updated' ? ((a,b) => String(b.updated_at).localeCompare(String(a.updated_at))) : ((a,b) => a.position-b.position);
  $('#board').innerHTML = statuses.map(([key, label]) => { const rows = tasks.filter(item => item.type === 'task' && item.status === key && visible.has(item.id) && (!boardLabel || (item.labels || []).includes(boardLabel)) && (!boardQuery || `${item.key} ${item.title} ${item.description} ${(item.labels || []).join(' ')}`.toLocaleLowerCase().includes(boardQuery))).sort(compare); return `<section class="column" data-status="${key}"><div class="column-head"><span>${label}</span><span class="count">${rows.length}</span></div>${rows.map(card).join('') || '<div class="column-empty">Нет карточек</div>'}</section>`; }).join('');
  $$('.card').forEach(node => { node.draggable = can('tasks:write'); node.ondragstart = () => node.classList.add('dragging'); node.ondragend = () => node.classList.remove('dragging'); });
  $$('.column').forEach(column => { column.ondragover = event => { if (can('tasks:write')) event.preventDefault(); }; column.ondrop = async () => { if (!can('tasks:write')) return; const node = $('.dragging'); if (!node) return; const item = tasks.find(row => row.id === node.dataset.id); if (column.dataset.status === 'done' && item) { openTaskCloseout(item); return; } try { await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(node.dataset.id)}`, {method: 'PATCH', body: JSON.stringify({status: column.dataset.status})}); await refresh(); } catch (error) { notify(error.message); } }; });
}

async function refreshSelectedActivity() {
  selectedRevisionDiff = null;
  const item = tasks.find(row => row.id === selectedTaskId);
  if (!item || !can('tasks:read')) { selectedActivities = []; selectedWorkflow = null; selectedTaskRevisions = []; return; }
  try { const [activityPage, workflow, revisionPage] = await Promise.all([api(`/api/v1/projects/${encodeURIComponent(project)}/activities/page?object_type=work_item&object_ref=${encodeURIComponent(item.key)}&limit=30`), api(`/api/v1/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(item.key)}/workflow`), api(`/api/v1/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(item.key)}/revisions/page?limit=30`)]); selectedActivities = activityPage.items; activityNextCursor = activityPage.next_cursor; selectedWorkflow = workflow; selectedTaskRevisions = revisionPage.items; taskRevisionNextCursor = revisionPage.next_cursor; }
  catch { selectedActivities = []; selectedWorkflow = null; selectedTaskRevisions = []; }
}

function revisionChanges(revision) { return (revision.diff_from_previous || []).map(change => `<li><strong>${esc(change.field)}</strong>: ${esc(JSON.stringify(change.before))} → ${esc(JSON.stringify(change.after))}</li>`).join(''); }
function renderTaskRevisions() { const options = selectedTaskRevisions.map(row => `<option value="${row.revision}">Версия ${row.revision}</option>`).join(''); const renderChange = change => `<li><strong>${esc(change.label || change.field)}</strong>${change.text_diff ? `<pre class="semantic-diff">${esc(change.text_diff.join('\n'))}</pre>` : `: ${esc(JSON.stringify(change.before))} → ${esc(JSON.stringify(change.after))}`}</li>`; return `<section class="workflow-panel"><div class="workflow-title"><div><span>История версий</span><strong>${selectedTaskRevisions.length}</strong></div></div>${selectedTaskRevisions.length > 1 ? `<div class="form-row"><label>От<select id="revision-from">${options}</select></label><label>До<select id="revision-to">${options}</select></label><button data-compare-revisions>Сравнить версии</button></div>${selectedRevisionDiff ? `<ul>${selectedRevisionDiff.changes.map(renderChange).join('') || '<li>Различий нет</li>'}</ul>` : ''}` : ''}${selectedTaskRevisions.map(revision => `<details><summary>Версия ${revision.revision} · ${esc(revision.change_type)} · ${fmt(revision.created_at)}</summary>${revision.change_reason ? `<p>${esc(revision.change_reason)}</p>` : ''}<ul>${revisionChanges(revision) || '<li>Начальный снимок</li>'}</ul>${can('tasks:write') && revision.revision !== selectedTaskRevisions[0]?.revision ? `<button data-restore-revision="${revision.revision}">Восстановить содержимое этой версии</button>` : ''}</details>`).join('')}${taskRevisionNextCursor ? '<button class="text-button" data-more-revisions>Показать более ранние версии</button>' : ''}</section>`; }
function renderProjectVersions() { const revisions = $('#project-revisions'), milestones = $('#project-milestones'); if (!revisions || !milestones) return; revisions.innerHTML = (projectRevisions.map(row => `<article class="project-version-card"><div class="version-card-head"><div><strong>Версия ${row.revision}</strong><small>${fmt(row.created_at)} · ${esc(row.changed_by)}</small></div>${canManage() && row.revision !== projectRevisions[0]?.revision ? `<button class="ghost-dark" data-restore-project-revision="${row.revision}">Восстановить инструкции</button>` : ''}</div><p>${esc(row.change_reason || row.change_type)}</p><ul>${revisionChanges(row)}</ul></article>`).join('') || '<div class="empty">Истории проекта пока нет.</div>') + (projectRevisionNextCursor ? '<button class="text-button" data-more-project-revisions>Показать более ранние версии проекта</button>' : ''); milestones.innerHTML = projectMilestones.map(row => `<article class="project-version-card milestone-card"><div class="version-card-head"><div><strong>${esc(row.title)}</strong><small>${fmt(row.created_at)}</small></div><span>${(row.manifest?.work_items || []).length} карточек</span></div><p>${esc(row.description)}</p></article>`).join('') || '<div class="empty">Контрольных этапов пока нет.</div>'; }

function taskBranch(parentId = null, depth = 0, seen = new Set()) {
  const rows = tasks.filter(item => visibleWorkIds().has(item.id) && (item.parent_id || null) === parentId).sort((a, b) => a.position - b.position || a.task_number - b.task_number);
  return rows.map(item => {
    if (seen.has(item.id)) return '';
    const nextSeen = new Set(seen); nextSeen.add(item.id);
    const bulk = ['done','cancelled'].includes(item.status) ? '<span class="bulk-check-placeholder"></span>' : `<label class="bulk-check" title="Выбрать для группового изменения"><input type="checkbox" data-bulk-work="${esc(item.id)}" ${bulkWorkIds.has(item.id) ? 'checked' : ''} aria-label="Выбрать ${esc(item.key)}"></label>`;
    return `<div class="tree-node">${bulk}<button class="tree-item ${item.id === selectedTaskId ? 'selected' : ''}" data-work-item="${esc(item.id)}" style="--depth:${depth}"><span class="work-type ${esc(item.type || 'task')}">${esc((workTypes[item.type] || 'Задача').slice(0,1))}</span><span><strong>${esc(item.key)} · ${esc(item.title)}</strong><small>${esc(statusLabels[item.status] || item.status)}${item.assignee_ref ? ` · ${esc(item.assignee_ref)}` : ''}</small></span></button>${taskBranch(item.id, depth + 1, nextSeen)}</div>`;
  }).join('');
}

function visibleWorkIds() {
  const query = ($('#work-filter-query')?.value || '').trim().toLowerCase(), type = $('#work-filter-type')?.value || '', status = $('#work-filter-status')?.value || '';
  const refs = identityRefs();
  const presetMatches = item => workPreset === 'all' || (workPreset === 'current' && item.id === selectedTaskId) || (workPreset === 'assigned' && refs.has(String(item.assignee_ref || ''))) || (workPreset === 'blocked' && (item.status === 'blocked' || item.blocked_by_dependencies)) || (workPreset === 'defects' && item.work_kind === 'defect');
  const visible = new Set(tasks.filter(item => presetMatches(item) && (!query || `${item.key} ${item.title} ${item.description} ${item.assignee_ref || ''}`.toLowerCase().includes(query)) && (!type || item.type === type) && (!status || item.status === status)).map(item => item.id));
  for (const id of [...visible]) { let item = tasks.find(row => row.id === id); while (item?.parent_id) { visible.add(item.parent_id); item = tasks.find(row => row.id === item.parent_id); } }
  return visible;
}

function renderWorkTree() {
  const tree = $('#work-tree'); if (!tree) return;
  tree.innerHTML = tasks.length ? taskBranch() : '<div class="empty">Работы пока нет.</div>';
  renderBulkPlan();
}

function renderBulkPlan() {
  for (const id of [...bulkWorkIds]) if (!tasks.some(item => item.id === id)) bulkWorkIds.delete(id);
  const count = bulkWorkIds.size, counter = $('#bulk-count'), apply = $('#bulk-apply');
  if (counter) counter.textContent = count ? `Выбрано: ${count}` : 'Не выбрано';
  if (apply) apply.disabled = !count || !can('tasks:write');
  $$('[data-work-preset]').forEach(button => button.classList.toggle('active', button.dataset.workPreset === workPreset));
}

function activityText(item) {
  const payload = item.payload || {};
  if (payload.body) return payload.body;
  if (payload.result) return payload.result;
  if (item.event_type === 'task.updated') return `Изменены: ${Object.keys(payload).filter(key => key !== 'updated_at').join(', ')}`;
  if (item.event_type === 'task.created') return 'Задача создана';
  if (item.event_type === 'lesson.accepted') return 'Вывод принят и опубликован в знания';
  if (item.event_type === 'lesson.rejected') return 'Вывод отклонён';
  return '';
}

function closeoutArtifact(workflow) {
  const activity = workflow?.closeout;
  if (!activity) return '';
  const payload = activity.payload || {};
  const list = (title, values, pick = value => value) => values?.length ? `<div><strong>${esc(title)}</strong><ul>${values.map(value => `<li>${esc(pick(value))}</li>`).join('')}</ul></div>` : '';
  return `<section class="result-box closeout-artifact"><span>Итоговый артефакт</span><p><strong>Цель:</strong> ${esc(payload.intent || '')}</p><p><strong>Итог:</strong> ${esc(payload.result || '')}</p>${list('Что получилось хорошо', payload.went_well)}${list('Проблемы', payload.problems)}${list('Решения', payload.decisions, value => value.summary || value.body || JSON.stringify(value))}${list('Отклонённые варианты', payload.rejected_options, value => value.summary || value.body || JSON.stringify(value))}${list('Артефакты', payload.artifacts, value => value.ref || value.resource_ref || value.title || JSON.stringify(value))}${list('Предложенные выводы', payload.proposed_lessons)}${list('Следующие действия', payload.next_actions)}</section>`;
}

function renderEpicDetail(item) {
  const children = tasks.filter(row => row.parent_id === item.id).sort((a, b) => a.position - b.position || a.task_number - b.task_number);
  const executable = children.filter(row => row.type === 'task'), completed = executable.filter(row => ['done','cancelled'].includes(row.status)).length;
  const percent = executable.length ? Math.round(completed / executable.length * 100) : 0;
  const counts = statuses.map(([status, label]) => ({status, label, count: executable.filter(row => row.status === status).length})).filter(row => row.count);
  return `<div class="work-detail-head epic-detail-head"><div><p class="eyebrow">ЭПИК · ${esc(item.key)}</p><h2>${esc(item.title)}</h2><p>Группа связанных задач</p></div><span class="status-pill ${esc(item.status)}">${completed} из ${executable.length} завершено</span></div>
    ${item.description ? `<p class="work-description">${esc(item.description)}</p>` : ''}
    <section class="epic-progress"><div><span>Прогресс дочерних задач</span><strong>${percent}%</strong></div><div class="epic-progress-track"><i style="width:${percent}%"></i></div><div class="epic-status-counts">${counts.map(row => `<span class="${esc(row.status)}"><b>${row.count}</b>${esc(row.label)}</span>`).join('') || '<span>Дочерних задач пока нет</span>'}</div></section>
    <section class="epic-children"><div class="section-head"><div><p class="eyebrow">СОСТАВ ЭПИКА</p><h3>Дочерние карточки</h3></div>${can('tasks:write') ? `<button data-add-child="${esc(item.key)}">+ Задача в эпик</button>` : ''}</div><div class="epic-child-list">${children.map(child => `<button data-work-item="${esc(child.id)}" class="epic-child"><span class="work-type ${esc(child.type)}">${esc((workTypes[child.type] || 'Задача').slice(0,1))}</span><span><strong>${esc(child.key)} · ${esc(child.title)}</strong><small>${esc(statusLabels[child.status] || child.status)} · P${child.priority}${child.assignee_ref ? ` · ${esc(child.assignee_ref)}` : ''}</small></span><i>→</i></button>`).join('') || '<div class="empty">Добавьте первую задачу — эпик будет считать общий прогресс автоматически.</div>'}</div></section>
    ${item.next_step ? `<section class="next-action"><span>Следующее действие для группы</span><strong>${esc(item.next_step)}</strong></section>` : ''}
    ${can('tasks:write') ? `<div class="detail-actions"><button class="ghost-dark" data-edit-work="${esc(item.id)}">Редактировать эпик</button><button class="danger-link" data-trash-type="work_item" data-trash-ref="${esc(item.key)}">В корзину</button></div>` : ''}`;
}

function renderWorkDetail() {
  const container = $('#work-detail'); if (!container) return;
  const item = tasks.find(row => row.id === selectedTaskId);
  if (!item) { container.innerHTML = '<div class="empty">Выберите элемент слева или на доске.</div>'; return; }
  if (item.type === 'epic') { container.innerHTML = renderEpicDetail(item); return; }
  const dependencies = item.dependency_items || [];
  const workflow = selectedWorkflow?.work_item?.id === item.id ? selectedWorkflow : null;
  const issues = workflow?.quality?.issues || [];
  container.innerHTML = `<div class="work-detail-head"><div><p class="eyebrow">${esc(workTypes[item.type] || 'Задача')} · ${esc(item.key)}</p><h2>${esc(item.title)}</h2></div><span class="status-pill ${esc(item.status)}">${esc(statusLabels[item.status] || item.status)}</span></div>
    ${item.description ? `<p class="work-description">${esc(item.description)}</p>` : ''}
    ${workflow ? `<section class="workflow-panel"><div class="workflow-title"><div><span>Состояние работы</span><strong>${esc(workflowLabel(workflowStages, workflow.stage))}</strong></div><span class="workflow-health ${workflow.quality.ready ? 'ready' : 'attention'}">${workflow.quality.ready ? 'Всё необходимое заполнено' : `Нужно уточнить: ${issues.length}`}</span></div><div class="pipeline-steps">${workflow.pipeline.map(step => `<span>${esc(workflowLabel(workflowSteps, step))}</span>`).join('')}</div><div class="workflow-primary-action"><span>Что делать сейчас</span><strong>${esc(workflowLabel(workflowActions, workflow.next_required_action))}</strong></div><div class="workflow-facts"><div><span>Активные агенты</span><strong>${workflow.active_runs.length}</strong></div><div><span>Последнее сохранение состояния</span><strong>${workflow.latest_checkpoint ? fmt(workflow.latest_checkpoint.created_at) : 'Ещё не было'}</strong></div></div>${issues.length ? `<div class="quality-issues">${issues.map(issue => `<span>${esc(workflowLabel(workflowIssues, issue))}</span>`).join('')}</div>` : ''}</section>` : '<section class="workflow-panel loading">Не удалось получить состояние работы. Обновите страницу или повторите позже.</section>'}
    <div class="work-facts"><div><span>Исполнитель</span><strong>${esc(item.assignee_ref || 'Не назначен')}</strong></div><div><span>Срок</span><strong>${fmt(item.due_at)}</strong></div><div><span>Начато</span><strong>${fmt(item.started_at)}</strong></div><div><span>Завершено</span><strong>${fmt(item.completed_at)}</strong></div></div>
    ${item.progress_summary ? `<section class="work-summary"><span>Прогресс</span><p>${esc(item.progress_summary)}</p></section>` : ''}
    ${(item.labels || []).length ? `<div class="detail-labels">${item.labels.map(label => `<button data-filter-label="${esc(label)}">${esc(label)}</button>`).join('')}</div>` : ''}
    ${(item.properties || []).length ? `<section class="work-summary"><span>Свойства</span>${item.properties.map(property => `<p><strong>${esc(property.name)}:</strong> ${esc(property.value ?? '—')}</p>`).join('')}</section>` : ''}
    ${item.next_step ? `<section class="next-action"><span>Следующее действие</span><strong>${esc(item.next_step)}</strong></section>` : ''}
    ${(item.checklist || []).length ? `<section class="card-checklist"><div class="activity-head"><h3>Чек-лист</h3><span>${checklistProgress(item).done}/${checklistProgress(item).total}</span></div>${item.checklist.map((row,index) => `<label><input type="checkbox" data-check-item="${index}" ${row.done ? 'checked' : ''} ${can('tasks:write') ? '' : 'disabled'}><span>${esc(row.text)}</span></label>`).join('')}</section>` : ''}
    ${dependencies.length ? `<div class="dependency-list"><span>Зависит от</span>${dependencies.map(dep => `<button data-work-item="${esc(dep.id)}" class="dependency ${dep.status}">${esc(dep.key)} · ${esc(dep.title)} · ${esc(statusLabels[dep.status] || dep.status)}</button>`).join('')}</div>` : ''}
    ${(item.related_items || []).length ? `<div class="dependency-list"><span>Связанные карточки</span>${item.related_items.map(related => `<button data-work-item="${esc(related.id)}" class="dependency ${related.status}">${esc(related.key)} · ${esc(related.title)}</button>`).join('')}</div>` : ''}
    ${item.duplicate_of ? `<div class="dependency-list"><span>Дубликат</span><button data-work-item="${esc(item.duplicate_of.id)}" class="dependency ${item.duplicate_of.status}">${esc(item.duplicate_of.key)} · ${esc(item.duplicate_of.title)}</button></div>` : ''}
    ${(item.attachments || []).length ? `<div class="dependency-list"><span>Материалы проекта</span>${item.attachments.map(resource => `<button data-open-view="resources" class="dependency">${esc(resource.title)} · ${esc(resource.kind)}</button>`).join('')}</div>` : ''}
    ${workflow?.closeout ? closeoutArtifact(workflow) : (item.result_summary ? `<section class="result-box"><span>Результат</span><p>${esc(item.result_summary)}</p></section>` : '')}${renderTaskRevisions()}
    ${can('tasks:write') ? `<div class="detail-actions"><button class="ghost-dark" data-edit-work="${esc(item.id)}">Редактировать</button>${!['done','cancelled'].includes(item.status) ? `<button data-closeout="${esc(item.id)}">Завершить работу</button>` : ''}<button class="danger-link" data-trash-type="work_item" data-trash-ref="${esc(item.key)}">В корзину</button></div>` : ''}
    ${can('tasks:write') ? '<form id="card-comment-form" class="card-comment"><label>Комментарий<textarea name="body" rows="2" required maxlength="10000" placeholder="Короткое обновление для команды…"></textarea></label><button>Отправить</button></form>' : ''}<div class="activity-head"><h3>Ход работы</h3><span>${selectedActivities.length}</span></div><div class="activity-stream">${selectedActivities.length ? selectedActivities.map(event => `<article><span class="activity-dot"></span><div><strong>${esc(activityLabels[event.event_type] || 'Изменение')}</strong><p>${esc(activityText(event))}</p><small>${fmt(event.created_at)} · ${esc(event.created_by)}</small></div></article>`).join('') : '<div class="empty">Событий пока нет.</div>'}</div>${activityNextCursor ? '<button class="text-button" data-more-activity>Показать больше событий</button>' : ''}`;
}

const requestTypes = {question: 'Нужен ответ', action: 'Нужно действие', approval: 'Нужно согласование', review: 'Нужна проверка'};
const requestStatuses = {pending: 'Ожидает адресата', acknowledged: 'Принят в работу', answered: 'Получен ответ', resolved: 'Завершён', cancelled: 'Отменён', expired: 'Срок истёк'};
const requestDomains = {general: 'Общее', product: 'Продукт', design: 'Дизайн', security: 'Безопасность', architecture: 'Архитектура', infrastructure: 'Инфраструктура', quality: 'Качество', business: 'Бизнес', legal: 'Юридическое', other: 'Другое'};
const requestDecisions = {approved: 'Согласовано', changes_requested: 'Нужны изменения', rejected: 'Отклонено', answered: 'Дан ответ'};

function renderFlow() {
  const summary = $('#flow-summary'), timeline = $('#flow-timeline'); if (!summary || !timeline) return;
  if (!flowData) { summary.innerHTML = ''; timeline.innerHTML = '<div class="empty">Данные потока пока недоступны.</div>'; return; }
  const value = flowData.summary;
  summary.innerHTML = [['WIP', value.wip], ['Не начато', value.never_started], ['Заблокировано', value.blocked], ['Завершено за 7 дней', value.throughput_7d], ['Median cycle', duration(value.median_cycle_seconds)], ['P85 cycle', duration(value.p85_cycle_seconds)]].map(([label, amount]) => `<article><span>${esc(label)}</span><strong>${esc(amount ?? '—')}</strong></article>`).join('');
  const rows = flowData.items.filter(item => !['done','cancelled'].includes(item.work_item.status) || item.runs.length || item.waits.length);
  timeline.innerHTML = rows.length ? rows.map(item => `<article class="flow-row"><div class="flow-row-title"><strong>${esc(item.work_item.key)} · ${esc(item.work_item.title)}</strong><small>${esc(item.state === 'never_started' ? 'Ещё не начато' : statusLabels[item.work_item.status] || item.work_item.status)}</small></div><div class="flow-metrics"><span>Календарь <b>${duration(item.calendar_seconds)}</b></span><span>Runs <b>${duration(item.run_elapsed_seconds)}</b></span><span>Активное покрытие <b>${duration(item.active_coverage_seconds)}</b></span><span>Ожидание <b>${duration(item.waiting_seconds)}</b></span></div><div class="flow-segments">${item.runs.map(run => `<span class="run ${esc(run.lease_state)}" title="${esc(run.harness)} · lease до ${fmt(run.lease_expires_at)}">${esc(run.harness)} · ${run.lease_state === 'stale' ? 'нет heartbeat' : duration(run.elapsed_seconds)}</span>`).join('')}${item.waits.map(wait => `<span class="wait" title="${esc(wait.subject)}">${esc(requestDomains[wait.domain] || wait.domain)} ждёт · ${duration(wait.elapsed_seconds)}</span>`).join('') || (item.state === 'never_started' ? '<span class="not-started">Нет запусков</span>' : '')}</div></article>`).join('') : '<div class="empty">Работы для временной шкалы пока нет.</div>';
}

function renderPlanProposals() {
  const container = $('#plan-proposals'); if (!container) return;
  $('#plan-proposal-count').textContent = String(planProposals.filter(item => item.status === 'proposed').length);
  container.innerHTML = planProposals.length ? planProposals.map(item => `<article class="proposal-row"><div><span class="status-pill ${esc(item.status)}">${esc(item.status)}</span><h3>${esc(item.title)}</h3><p>${esc(item.goal)}</p><small>${item.changes.length} изменений · версия ${item.version} · ${fmt(item.created_at)}</small><details><summary>Показать изменения</summary>${item.changes.map(change => `<label class="proposal-change"><input type="checkbox" data-plan-change="${esc(item.id)}" value="${esc(change.change_id)}" ${item.status === 'proposed' ? 'checked' : 'disabled'}><span><strong>${esc(change.operation === 'create' ? 'Новая карточка' : change.task_key || change.task)}</strong><small>${esc(change.rationale)}</small></span></label>`).join('')}</details></div>${can('tasks:write') && item.status === 'proposed' ? `<div class="proposal-actions"><button data-plan-apply="${esc(item.id)}">Применить выбранное</button><button class="danger-link" data-plan-reject="${esc(item.id)}">Отклонить</button></div>` : ''}</article>`).join('') : '<div class="empty">Предложений пока нет. Подключённый planner-agent может подготовить их через MCP без прямого изменения карточек.</div>';
}

function identityRefs() { return new Set([identity?.subject_ref, identity?.id, identity?.user_id, identity?.username].filter(Boolean).map(String)); }
function renderRequests() {
  const container = $('#requests'); if (!container) return;
  const active = requests.filter(item => !['resolved', 'cancelled', 'expired'].includes(item.status));
  $('#request-count').textContent = String(active.length);
  const refs = identityRefs();
  container.innerHTML = requests.length ? requests.map(item => {
    const incoming = refs.has(String(item.to_principal));
    const outgoing = refs.has(String(item.from_principal)) || refs.has(String(item.on_behalf_of || ''));
    const task = item.task_key ? `<button class="text-button" data-work-key="${esc(item.task_key)}">${esc(item.task_key)}</button>` : '<span>Без задачи</span>';
    let actions = '';
    if (can('tasks:write') && incoming && item.status === 'pending') actions += `<button class="ghost-dark small" data-request-action="acknowledge" data-request-id="${esc(item.id)}">Принять</button>`;
    if (can('tasks:write') && incoming && ['pending','acknowledged'].includes(item.status)) actions += `<button class="small" data-request-action="answer" data-request-id="${esc(item.id)}">Ответить</button>`;
    if (can('tasks:write') && outgoing && item.status === 'answered') actions += `<button class="small" data-request-action="resolve" data-request-id="${esc(item.id)}">Завершить</button>`;
    if (can('tasks:write') && outgoing && ['pending','acknowledged'].includes(item.status)) actions += `<button class="danger-link" data-request-action="cancel" data-request-id="${esc(item.id)}">Отменить</button>`;
    const thread = requestThreads[item.id];
    return `<article class="request-row ${incoming ? 'incoming' : 'outgoing'}"><div class="request-main"><div><span class="memory-kind">${esc(requestTypes[item.request_type] || item.request_type)} · ${esc(requestDomains[item.domain] || item.domain)} · ${item.blocking ? 'блокирует' : 'рекомендация'}</span><h3>${esc(item.subject)}</h3></div><span class="status-pill ${esc(item.status)}">${esc(item.decision ? requestDecisions[item.decision] : requestStatuses[item.status] || item.status)}</span></div>${item.context ? `<p>${esc(item.context)}</p>` : ''}${item.expected_response ? `<small>Ожидается: ${esc(item.expected_response)}</small>` : ''}${item.response ? `<blockquote>${esc(item.response)}</blockquote>` : ''}<div class="request-meta">${task}<span>От: ${esc(item.from_principal)}</span><span>Кому: ${esc(item.to_principal)}</span>${item.due_at ? `<span>До ${fmt(item.due_at)}</span>` : ''}<button class="text-button" data-request-thread="${esc(item.id)}">${thread ? 'Скрыть историю' : 'Показать историю'}</button></div>${thread ? `<div class="request-thread">${thread.events.map(event => `<div><strong>${esc(requestStatuses[event.event_type.replace('request.','')] || event.event_type)}</strong><small>${fmt(event.created_at)} · ${esc(event.created_by)}</small></div>`).join('')}</div>` : ''}${actions ? `<div class="request-actions">${actions}</div>` : ''}</article>`;
  }).join('') : '<div class="empty">Запросов пока нет. Создайте запрос, когда для продолжения нужен ответ или действие другого участника.</div>';
}

function renderLessonProposals() {
  const container = $('#lesson-proposals'); if (!container) return;
  $('#lesson-count').textContent = String(lessonProposals.length);
  container.innerHTML = lessonProposals.length ? lessonProposals.map(item => `<article class="lesson-row"><div><span class="card-key">${esc(item.key)} · вывод</span><p>${esc(item.body)}</p><small>Предложено ${fmt(item.created_at)}</small></div>${can('memory:write') ? `<div class="lesson-actions"><button data-review-lesson="${esc(item.id)}" data-decision="accept">Принять</button><button class="reject" data-review-lesson="${esc(item.id)}" data-decision="reject">Отклонить</button></div>` : '<span class="status-pill">Ожидает проверки</span>'}</article>`).join('') : '<div class="empty">Нет выводов, ожидающих проверки.</div>';
}
function renderMemories(rows = memories) { $('#memories').innerHTML = rows.length ? rows.map(item => `<article class="memory"><span class="memory-kind">${esc(memoryKinds[item.kind] || item.kind)} · ${esc(memoryStatuses[item.status] || item.status)}</span>${item.subject_key ? `<small>Тема: ${esc(item.subject_key)}</small>` : ''}<h3>${esc(item.title)}</h3><p>${esc(item.body)}</p><div class="tags">${(item.tags || []).map(tag => `<span>${esc(tag)}</span>`).join('')}</div>${can('memory:write') ? `<button class="danger-link" data-trash-type="memory" data-trash-ref="${esc(item.id)}">В корзину</button>` : ''}</article>`).join('') : '<div class="empty">Записей пока нет. Сохраняйте только долговечные знания, а не полную переписку.</div>'; }
function resourceLocator(item) { return item.locator.startsWith('https://') ? `<a href="${esc(item.locator)}" target="_blank" rel="noopener noreferrer">${esc(item.locator)}</a>` : `<code>${esc(item.locator)}</code>`; }
function renderResources(rows = resources) { const container = $('#resources'); if (!container) return; $('#resource-count').textContent = String(rows.length); container.innerHTML = rows.length ? rows.map(item => `<article class="resource-card"><div class="resource-card-head"><span class="memory-kind">${esc(resourceKinds[item.kind] || item.kind)} · ${esc(resourceStatuses[item.status] || item.status)}</span><span>Кратко / обзор / оригинал</span></div><h3>${esc(item.title)}</h3><p class="resource-l0">${esc(item.l0_abstract)}</p>${item.l1_overview ? `<details><summary>Показать обзор</summary><p>${esc(item.l1_overview)}</p></details>` : ''}<div class="resource-locator">${resourceLocator(item)}</div>${item.fingerprint ? `<small>Отпечаток SHA-256 ${esc(item.fingerprint.slice(0, 12))}…</small>` : ''}${can('memory:write') ? `<button class="danger-link" data-trash-type="resource" data-trash-ref="${esc(item.id)}">В корзину</button>` : ''}</article>`).join('') : '<div class="empty">Источников пока нет. Добавьте краткое описание и ссылку на полный материал.</div>'; }
function renderContextControls() {
  const select = $('#context-task'); if (!select) return;
  const active = tasks.filter(item => !['done', 'cancelled'].includes(item.status));
  const focusId = contextPacket?.active_work?.focus?.id || selectedTaskId;
  select.innerHTML = '<option value="">Автоматически выбрать главную работу</option>' + active.map(item => `<option value="${esc(item.key)}">${esc(item.key)} — ${esc(item.title)}</option>`).join('');
  const focus = active.find(item => item.id === focusId || item.key === focusId); select.value = focus?.key || '';
}
function contextRows(title, rows, render) { return rows?.length ? `<section class="briefing-section"><h2>${esc(title)}</h2><div class="briefing-list">${rows.map(render).join('')}</div></section>` : ''; }
function renderContextBriefing() {
  const node = $('#context-briefing'); if (!node) return;
  if (!contextPacket) { node.innerHTML = '<div class="empty">Нажмите «Собрать контекст», чтобы увидеть ровно то, что получит агент.</div>'; return; }
  const packet = contextPacket, focus = packet.active_work?.focus, checkpoint = packet.latest_checkpoint;
  const instructions = packet.instructions ? `<section class="briefing-section briefing-rules"><h2>Правила проекта</h2><p>${esc(packet.instructions)}</p></section>` : `<section class="briefing-section briefing-warning"><h2>Правила проекта не заданы</h2><p>Добавьте их в настройках проекта — без них агент не знает общих ограничений.</p></section>`;
  const work = focus ? `<section class="briefing-work"><span>${esc(focus.key)} · ${esc(statusLabels[focus.status] || focus.status)}</span><h2>${esc(focus.title)}</h2><div class="briefing-facts"><div><small>Что уже сделано</small><p>${esc(focus.progress_summary || focus.description || 'Прогресс не зафиксирован.')}</p></div><div class="briefing-next"><small>Что делать дальше</small><strong>${esc(focus.next_step || checkpoint?.next_action || 'Следующий шаг не указан.')}</strong></div></div>${packet.active_work?.focus_reason ? `<details><summary>Почему выбрана эта работа</summary><p>${esc(packet.active_work.focus_reason)}</p></details>` : ''}</section>` : '<section class="briefing-work"><h2>Активной работы нет</h2><p>Создайте карточку или переведите её в работу.</p></section>';
  const knowledge = contextRows('Решения и знания, включённые в пакет', packet.relevant_knowledge, item => `<article><span>${esc(memoryKinds[item.kind] || item.kind)}</span><strong>${esc(item.title)}</strong><p>${esc(item.body)}</p></article>`);
  const sources = contextRows('Источники для проверки', packet.relevant_resources, item => `<article><span>${esc(resourceKinds[item.kind] || item.kind)}</span><strong>${esc(item.title)}</strong><p>${esc(item.l0_abstract)}</p><div class="resource-locator">${resourceLocator(item)}</div></article>`);
  const docs = contextRows('Документация, включённая в пакет', packet.relevant_documents, item => `<article><span>Документ</span><strong>${esc(item.title)}</strong><p>${esc(item.summary || item.content_excerpt)}</p></article>`);
  node.innerHTML = `<div class="briefing-meta"><strong>Рабочий контекст собран</strong><span>${packet.budget?.actual_chars || 0} из ${packet.budget?.max_chars || 4000} символов · ${fmt(packet.generated_at)}</span></div>${work}${instructions}${checkpoint ? `<section class="briefing-section"><h2>Точка продолжения</h2><p><strong>${esc(checkpoint.current_goal)}</strong></p><p>${esc(checkpoint.current_work || '')}</p></section>` : ''}${knowledge}${docs}${sources}${!knowledge && !docs && !sources ? '<div class="empty">Дополнительные знания и источники для этой работы не выбраны.</div>' : ''}`;
}
async function loadContextPacket() {
  const node = $('#context-briefing'); if (node) node.innerHTML = '<div class="empty">Собираем рабочий контекст…</div>';
  const focusTask = $('#context-task')?.value || tasks.find(item => item.id === selectedTaskId)?.key || undefined;
  contextPacket = await api(`/api/v1/projects/${encodeURIComponent(project)}/context-packet`, {method: 'POST', body: JSON.stringify({focus_task: focusTask, query: 'продолжить текущую работу', max_chars: 12000})});
  renderContextControls(); renderContextBriefing();
}
function renderTrash() { const container = $('#trash'); if (!container) return; container.innerHTML = trashItems.length ? trashItems.map(item => `<article class="token-row"><div><strong>${esc(item.title)}</strong><small>${esc(objectTypes[item.object_type] || item.object_type)} · ${fmt(item.deleted_at)}</small></div><div><strong>${esc(item.deletion_reason)}</strong><small>Кем: ${esc(item.deleted_by)}</small></div><div></div><button data-restore-type="${esc(item.object_type)}" data-restore-id="${esc(item.id)}" data-restore-version="${item.version}">Восстановить</button></article>`).join('') : '<div class="empty">Корзина пуста.</div>'; }
function renderIdentity() { if (!identity || !$('#identity-title')) return; $('#identity-title').textContent = identity.name || identity.user_name || 'Текущее подключение'; const scope = identity.project_slug ? `Проект: ${identity.project_slug}` : 'Admin-доступ ко всем проектам'; $('#identity-details').textContent = `${scope}${identity.subject_ref ? ` · ${identity.subject_ref}` : ''}`; $('#identity-scopes').innerHTML = (identity.scopes || []).map(item => `<span>${esc(item)}</span>`).join(''); }
function tokenRow(item) { return `<article class="token-row"><div><strong>${esc(item.name)}</strong><small>${esc(item.user_name || 'operator')} · ${esc(item.subject_ref || 'без subject ref')}</small></div><div><strong>${esc(item.project_slug || 'admin')}</strong><small>${(item.scopes || []).map(esc).join(', ')}</small></div><div><strong class="${item.revoked_at ? 'revoked' : ''}">${item.revoked_at ? 'Отозван' : 'Активен'}</strong><small>${item.expires_at ? `до ${fmt(item.expires_at)}` : 'без срока'}</small></div>${item.revoked_at ? '' : `<button data-revoke="${esc(item.id)}">Отозвать</button>`}</article>`; }
function renderTokens() { const container = $('#tokens'); if (!container || !canManage()) return; const rows = tokens.filter(item => !item.project_id || item.project_id === project); container.innerHTML = rows.length ? rows.map(tokenRow).join('') : '<div class="empty">Для проекта ещё нет client tokens.</div>'; }
function deviceRow(item) { return `<article class="token-row"><div><strong>${esc(item.name)}</strong><small>${esc(item.user_name)} · ${esc(item.harness)}</small></div><div><strong>${esc(item.subject_ref)}</strong><small>${(item.scopes || []).map(esc).join(', ')}</small></div><div><strong class="${item.revoked_at ? 'revoked' : ''}">${item.revoked_at ? 'Отозвано' : 'Подключено'}</strong><small>${item.last_seen_at ? `активность ${fmt(item.last_seen_at)}` : `создано ${fmt(item.created_at)}`}</small></div>${item.revoked_at ? '' : `<button data-revoke-device="${esc(item.id)}">Отключить</button>`}</article>`; }
function renderDevices() { const container = $('#devices'); if (!container || !canManage()) return; container.innerHTML = devices.length ? devices.map(deviceRow).join('') : '<div class="empty">Подключённых устройств пока нет.</div>'; }

function renderWorkspace() {
  if (!canManage()) return;
  const activeAgents = devices.filter(item => !item.revoked_at);
  $('#people-count').textContent = String(people.length); $('#teams-count').textContent = String(teams.length); $('#grants-count').textContent = String(grants.length); $('#agents-count').textContent = String(activeAgents.length);
  $('#people').innerHTML = people.length ? people.map(item => `<article class="entity-row"><span class="avatar">${esc(item.name.slice(0, 2).toUpperCase())}</span><div><strong>${esc(item.name)}</strong><small>${esc(item.role)}</small></div><span class="entity-id">${esc(item.id.slice(0, 8))}</span></article>`).join('') : '<div class="empty">Добавьте первого участника.</div>';
  $('#teams').innerHTML = teams.length ? teams.map(item => `<article class="team-row"><div class="team-title"><div><strong>${esc(item.name)}</strong><small>${esc(item.slug)} · ${item.members.length} участников</small></div><button class="small ghost-dark" data-add-member="${esc(item.id)}">+ Участник</button></div><div class="member-chips">${item.members.map(member => `<span>${esc(member.name)} · ${esc(member.role)} <button aria-label="Удалить" data-remove-member="${esc(item.id)}" data-user-id="${esc(member.id)}">×</button></span>`).join('') || '<em>Нет участников</em>'}</div></article>`).join('') : '<div class="empty">Команды позволяют переиспользовать доступ между проектами.</div>';
  $('#grants').innerHTML = grants.length ? grants.map(item => { const type = item.user_id ? 'user' : 'team'; const subjectId = item.user_id || item.team_id; const subject = item.user_name || item.team_name || subjectId; const owner = item.user_id === currentProject()?.owner_id; return `<article class="access-row"><div><span class="subject-type">${type}</span><strong>${esc(subject)}</strong></div><span class="role-badge">${owner ? 'owner' : esc(item.role)}</span>${owner ? '<span class="protected-label">Защищён</span>' : `<button class="danger-link" data-revoke-grant="${esc(type)}" data-subject-id="${esc(subjectId)}">Убрать</button>`}</article>`; }).join('') : '<div class="empty">У проекта пока нет grants.</div>';
  $('#project-invites').innerHTML = projectInvites.length ? projectInvites.map(item => `<article class="access-row"><div><span class="subject-type">${esc(item.status)}</span><strong>${esc(item.recipient_email || 'Ссылка без адресата')} · ${esc(item.project_role)}</strong><small>Доставка: ${esc(item.delivery_status || 'не запрашивалась')}${item.last_delivery_at ? ` · ${fmt(item.last_delivery_at)}` : ''}${item.last_delivery_error ? ' · временная ошибка' : ''}<br>Создал ${esc(item.created_by_name)} · до ${fmt(item.expires_at)}</small></div><span class="role-badge">${item.uses}/${item.max_uses}</span>${item.status === 'pending' ? `<div><button data-resend-project-invite="${esc(item.id)}" ${item.recipient_email ? '' : 'disabled'}>Отправить снова</button><button class="danger-link" data-revoke-project-invite="${esc(item.id)}">Отозвать</button></div>` : '<span></span>'}</article>`).join('') : '<div class="empty">Активных приглашений нет. Создайте одноразовую ссылку и отправьте её человеку.</div>';
  $('#agents').innerHTML = activeAgents.length ? activeAgents.map(deviceRow).join('') : '<div class="empty">Создайте одноразовый код и подключите Codex, Claude Code или Hermes.</div>';
}

function duration(value) {
  if (value === null || value === undefined) return '—';
  const seconds = Math.max(0, Number(value) || 0);
  if (seconds < 120) return `${Math.round(seconds)} сек`;
  if (seconds < 7200) return `${Math.round(seconds / 60)} мин`;
  return `${Math.round(seconds / 3600)} ч`;
}

function renderOperationsStatus() {
  const badge = $('#operations-state'), container = $('#operations-status');
  if (!badge || !container) return;
  if (!operationsStatus) { badge.textContent = 'Не проверено'; badge.classList.add('attention'); return; }
  const series = operationsStatus.http?.series || [];
  const requests = series.reduce((sum, item) => sum + Number(item.count || 0), 0);
  const errors = series.reduce((sum, item) => sum + Number(item.errors || 0), 0);
  const maximum = series.reduce((value, item) => Math.max(value, Number(item.max_ms || 0)), 0);
  const backup = operationsStatus.backup || {};
  const backupText = backup.state === 'ok' ? `${duration(backup.age_seconds)} назад` : (backup.state === 'not_configured' ? 'Не настроена' : 'Требует внимания');
  badge.textContent = operationsStatus.status === 'ok' ? 'Работает' : 'Требует внимания';
  badge.classList.toggle('attention', operationsStatus.status !== 'ok');
  container.innerHTML = `<article><span>Версия</span><strong>${esc(operationsStatus.version)}</strong></article><article><span>Последняя backup</span><strong>${esc(backupText)}</strong></article><article><span>После запуска</span><strong>${esc(duration(operationsStatus.http?.uptime_seconds))}</strong></article><article><span>HTTP</span><strong>${requests} запросов · ${errors} ошибок · max ${Math.round(maximum)} мс</strong></article>`;
}

function renderAccount() {
  if (!account) return;
  $('#account-name').textContent = account.name;
  $('#account-username').textContent = account.username;
  $('#account-created').textContent = fmt(account.created_at);
  $('#account-organizations').textContent = account.organizations.map(item => item.name).join(', ') || '—';
  $('#account-projects').textContent = account.projects.map(item => item.name).join(', ') || '—';
  $('#profile-name').textContent = account.name;
  $('#profile-username').textContent = account.username;
  $('#profile-created').textContent = fmt(account.created_at);
  $('#profile-avatar').textContent = (account.name || account.username || 'C').slice(0, 1).toUpperCase();
  $('#account-login-methods').innerHTML = [registrationStatus.email ? '<article><span>Email-код</span><strong>Доступно</strong></article>' : '', `<article><span>Логин и пароль</span><strong>Резервный способ</strong></article>`, registrationStatus.github ? '<article><span>GitHub</span><strong>Подключено</strong></article>' : '', registrationStatus.oidc ? `<article><span>${esc(registrationStatus.oidc_label || 'OpenID Connect')}</span><strong>Подключено</strong></article>` : ''].filter(Boolean).join('');
  $('#account-project-table').innerHTML = projects.filter(item => !(item.slug === 'default' && item.name === 'My project' && !item.instructions)).map(item => `<article class="account-table-row"><div><strong>${esc(item.name)}</strong><small>${esc(organizations.find(org => org.id === item.organization_id)?.name || 'Личное пространство')}</small></div><span>${item.owner_id === identity?.user_id ? 'Мой проект' : 'Общий со мной'}</span><button data-enter-project="${esc(item.id)}">Открыть</button></article>`).join('') || '<div class="empty">Проектов пока нет.</div>';
  $('#account-organization-table').innerHTML = organizations.map(item => `<article class="account-table-row"><div><strong>${esc(item.name)}</strong><small>${projects.filter(projectItem => projectItem.organization_id === item.id).length} проектов</small></div><span>Пространство</span><button data-open-organization="${esc(item.id)}">Показать проекты</button></article>`).join('') || '<div class="empty">Пространств пока нет.</div>';
  const selectedWorkspace = organizations.find(item => item.slug === currentWorkspaceSlug) || organizations.find(item => item.id === organization);
  const workspaceProjects = selectedWorkspace ? projects.filter(item => item.organization_id === selectedWorkspace.id) : [];
  $('#workspace-detail-title').textContent = selectedWorkspace?.name || 'Пространство недоступно';
  $('#workspace-detail-summary').textContent = selectedWorkspace ? `Вам доступны проекты: ${workspaceProjects.length}. Доступ к каждому проекту управляется отдельно.` : 'Вернитесь к списку пространств и выберите доступное.';
  $('#workspace-detail-projects').innerHTML = workspaceProjects.map(item => `<article class="account-table-row"><div><strong>${esc(item.name)}</strong><small>${item.owner_id === identity?.user_id ? 'Мой проект' : 'Общий со мной'}</small></div><span>Проект</span><button data-enter-project="${esc(item.id)}">Открыть</button></article>`).join('') || '<div class="empty">В этом пространстве нет доступных проектов. Создайте проект или попросите владельца прислать ссылку-приглашение.</div>';
  $('#workspace-detail-people').innerHTML = workspacePeople.map(item => `<article class="account-table-row"><div><strong>${esc(item.name)}</strong><small>${esc(item.role)}</small></div><span>Участник пространства</span></article>`).join('') || '<div class="empty">Список участников появится после открытия пространства.</div>';
  const agentsMount = $('#workspace-detail-agents');
  queueMicrotask(() => decorateNativeProfiles(agentsMount));
  if (agentsMount) agentsMount.innerHTML = workspaceAgentProfiles.map(item => `<article class="account-table-row"><div><strong>${esc(item.name)}</strong><small>${esc(item.agent_ref)}${item.role ? ` · ${esc(item.role)}` : ''}</small></div><span>${Number(item.project_count || 0)} проектов</span><span>${(item.capabilities || []).map(value => esc(value)).join(', ') || 'Возможности ещё не описаны'}</span></article>`).join('') || '<div class="empty">Подключите первого агента к проекту — его переносимый профиль появится здесь автоматически.</div>';
  $('#account-sessions').innerHTML = account.sessions.map(item => `<article class="token-row"><div><strong>${item.id === account.current_session_id ? 'Текущая сессия' : 'Browser session'}</strong><small>${esc(item.user_agent || 'unknown device')}</small></div><div><strong>${item.revoked_at ? 'Отозвана' : 'Активна'}</strong><small>до ${fmt(item.expires_at)}</small></div><div></div>${item.revoked_at ? '' : `<button data-revoke-session="${esc(item.id)}">Завершить</button>`}</article>`).join('') || '<div class="empty">Нет browser sessions.</div>';
}

function populateDialogs() {
  const personOptions = organizationPeople.map(item => `<option value="${esc(item.id)}">${esc(item.name)} · ${esc(item.role)}</option>`).join('');
  $('#member-user').innerHTML = personOptions; $('#member-team').innerHTML = teams.map(item => `<option value="${esc(item.id)}">${esc(item.name)}</option>`).join('');
  const eligible = new Set(); grants.forEach(grant => { if (grant.user_id) eligible.add(grant.user_id); if (grant.team_id) teams.find(team => team.id === grant.team_id)?.members.forEach(member => eligible.add(member.id)); });
  $('#task-parent').innerHTML = '<option value="">Без родителя</option>' + tasks.filter(item => item.status !== 'cancelled').map(item => `<option value="${esc(item.key)}">${esc(item.key)} · ${esc(item.title)}</option>`).join('');
  $('#request-task').innerHTML = '<option value="">Без связи с задачей</option>' + tasks.filter(item => !['done','cancelled'].includes(item.status)).map(item => `<option value="${esc(item.key)}">${esc(item.key)} · ${esc(item.title)}</option>`).join('');
  const principalOptions = [
    ...people.map(item => ({value: item.id, label: `${item.name} · человек`})),
    ...tokens.filter(item => item.project_id === project && !item.revoked_at && item.subject_ref).map(item => ({value: item.subject_ref, label: `${item.name} · агент`})),
  ];
  $('#request-principals').innerHTML = principalOptions.map(item => `<option value="${esc(item.value)}">${esc(item.label)}</option>`).join('');
  $('#edit-task-parent').innerHTML = '<option value="">Без родителя</option>' + tasks.filter(item => item.id !== selectedTaskId && item.status !== 'cancelled').map(item => `<option value="${esc(item.key)}">${esc(item.key)} · ${esc(item.title)}</option>`).join('');
  for (const form of [$('#task-form'), $('#edit-task-form')]) {
    const availableTasks = tasks.filter(item => item.id !== selectedTaskId && item.status !== 'cancelled');
    form.elements.related_tasks.innerHTML = availableTasks.map(item => `<option value="${esc(item.key)}">${esc(item.key)} · ${esc(item.title)}</option>`).join('');
    form.elements.duplicate_of.innerHTML = '<option value="">Не дубликат</option>' + availableTasks.map(item => `<option value="${esc(item.key)}">${esc(item.key)} · ${esc(item.title)}</option>`).join('');
    form.elements.resource_ids.innerHTML = resources.map(item => `<option value="${esc(item.id)}">${esc(item.title)} · ${esc(item.kind)}</option>`).join('');
  }
  updateGrantSubjects();
}
function updateGrantSubjects() { const rows = $('#grant-subject-type').value === 'team' ? teams : organizationPeople; $('#grant-subject').innerHTML = rows.map(item => `<option value="${esc(item.id)}">${esc(item.name)}</option>`).join(''); }
function renderCommands() {
  if (!project) return;
}
function connectionState(item) {
  if (item.revoked_at) return {label: 'Отключён', detail: `отозвано ${fmt(item.revoked_at)}`, tone: 'revoked'};
  if (item.refresh_expires_at && new Date(item.refresh_expires_at) <= new Date()) return {label: 'Нужно переподключить', detail: `credential истёк ${fmt(item.refresh_expires_at)}`, tone: 'attention'};
  if (!item.last_seen_at) return {label: 'Ожидает первого запуска', detail: `создано ${fmt(item.created_at)}`, tone: 'attention'};
  const ageMinutes = Math.max(0, (Date.now() - new Date(item.last_seen_at).getTime()) / 60000);
  return {label: ageMinutes < 15 ? 'Недавно обращался' : 'Подключён', detail: `последнее обращение ${fmt(item.last_seen_at)}`, tone: ''};
}
function renderConnectStatus() {
  const status = $('#agent-startup-status'); if (!status) return;
  const version = releaseManifest?.client_version || 'не определена', minimum = releaseManifest?.minimum_supported_client_version || 'не определена', launcher = releaseManifest?.launcher_version || 'не определена';
  const fixed = connectMode === 'current';
  status.innerHTML = `<article><span>Цель подключения</span><strong>${fixed ? esc(currentProject()?.name || project) : 'По рабочей директории'}</strong><small>${fixed ? 'открытый проект зафиксирован' : 'существующий или новый проект'}</small></article><article><span>Версия подключения</span><strong>${esc(version)}</strong><small>минимум ${esc(minimum)} · launcher ${esc(launcher)}</small></article><article><span>Локальное состояние</span><strong>.continuara</strong><small>в каталоге проекта, не в домашней папке</small></article>`;
}
async function prepareConnectPage() {
  if (!project) return;
  await prepareNativeProfileChoice();
  const fixed = connectMode === 'current', item = currentProject();
  $('#connect-eyebrow').textContent = fixed ? 'ТЕКУЩИЙ ПРОЕКТ · ПОДКЛЮЧЕНИЕ' : 'ЛИЧНЫЙ КАБИНЕТ · ПОДКЛЮЧЕНИЕ';
  $('#connect-title').textContent = fixed ? `Подключить Codex к ${item?.name || project}` : 'Подключить рабочую директорию';
  $('#connect-lead').textContent = fixed ? 'Создайте команду и выполните её в рабочей директории. Агент подключится именно к открытому проекту.' : 'Скопируйте команду и выполните её в рабочей папке. Знакомый репозиторий подключится автоматически, для нового появится личный проект. Только при нескольких совпадениях Continuara спросит, какой выбрать.';
  $('#connect-confirm-label').textContent = fixed ? 'ПРОЕКТ ЗАФИКСИРОВАН' : 'ВЫ НЕ ВЫБИРАЕТЕ ПРОЕКТ ЗАРАНЕЕ';
  $('#connect-confirm-name').textContent = fixed ? (item?.name || project) : 'Решает рабочая директория';
  $('#connect-confirm-copy').textContent = fixed ? 'Команда с этой страницы не сможет подключиться к другому проекту. Локальные файлы подключения будут созданы внутри выбранной рабочей директории.' : 'Открытый ранее проект не используется как выбранная цель. Installer передаёт имя и безопасные сведения Git-репозитория; Continuara находит доступный проект либо создаёт новый.';
  $('#instant-connect-command').textContent = fixed ? `Команда ещё не создана. Она будет привязана к проекту «${item?.name || project}».` : 'Команда ещё не создана. Проект определится в каталоге, где вы её запустите.';
  $('#connect-command-help').innerHTML = fixed ? 'Команда действует 30 минут. Она создаёт локальную <code>.continuara</code>; credential будет привязан только к этому проекту.' : 'Команда действует 30 минут. Она создаёт локальную <code>.continuara</code>; credential будет привязан только к найденному проекту.';
  try {
    releaseManifest = await api('/version');
    renderConnectStatus();
    $$('[data-connect-harness]').forEach(node => node.classList.toggle('active', node.dataset.connectHarness === selectedConnectHarness));
  } catch (error) { $('#agent-startup-status').innerHTML = '<div class="empty">Не удалось проверить подключение. Обновите страницу или создайте новую команду.</div>'; notify(error.message); }
}
async function prepareInstantConnectCommand(force = false) {
  if (!canManage() || !project || (instantConnectCommand && !force)) return;
  const target = $('#instant-connect-command'); if (!target) return;
  target.textContent = 'Создаём безопасную команду…';
  try {
    const harnessNames = {codex: 'Codex', 'claude-code': 'Claude Code', hermes: 'Hermes'};
    const harness = harnessNames[selectedConnectHarness] ? selectedConnectHarness : 'codex';
    const selectedProfile = document.getElementById('native-connect-profile')?.value;
    const subjectRef = selectedProfile || `device:${crypto.randomUUID()}/harness:${harness}`;
    const issued = await api('/api/v1/auth/device-pairings', {method: 'POST', body: JSON.stringify({project, name: `Мой ${harnessNames[harness]}`, harness, subject_ref: subjectRef, scopes: ['memory:read','memory:write','tasks:read','tasks:write','feedback:write'], ttl_minutes: 30, auto_discover: connectMode !== 'current'})});
    const service = `${location.origin}${basePath}`;
    instantConnectCommand = `curl -fsSL '${service}/install.sh' | sh -s -- --url '${service}' --code '${issued.code}' --harness '${harness}'`;
    instantConnectAttempt = {subjectRef, harness, pairingId: issued.id};
    sessionStorage.setItem('continuara_connect_attempt', JSON.stringify(instantConnectAttempt));
    target.textContent = instantConnectCommand;
    $('#copy-instant-connect').disabled = false;
  } catch (error) { target.textContent = 'Не удалось создать команду. Обновите страницу.'; notify(error.message); }
}
async function verifyInstantConnect() {
  const harnessNames = {codex: 'Codex', 'claude-code': 'Claude Code', hermes: 'Hermes'};
  const result = $('#connect-verification-result'); result.innerHTML = '<div class="empty">Проверяем подключение…</div>';
  const latestProjects = await api('/api/v1/projects');
  projects = latestProjects;
  if (identity?.auth_type === 'session') {
    workspaceOverview = await api('/api/v1/account/workspaces');
    renderShell(); renderHome(); renderAccount();
  }
  const groups = await Promise.all(latestProjects.filter(item => item.can_manage).map(async item => {
    try { return {project: item, devices: await api(`/api/v1/projects/${encodeURIComponent(item.id)}/devices`)}; }
    catch { return {project: item, devices: []}; }
  }));
  if (!instantConnectAttempt) {
    try { instantConnectAttempt = JSON.parse(sessionStorage.getItem('continuara_connect_attempt') || 'null'); } catch { instantConnectAttempt = null; }
  }
  const expectedSubject = instantConnectAttempt?.harness === selectedConnectHarness ? instantConnectAttempt.subjectRef : '';
  const expectedPairing = instantConnectAttempt?.pairingId;
  const matches = groups.flatMap(group => group.devices.filter(item => !item.revoked_at && item.harness === selectedConnectHarness && (!expectedSubject || item.subject_ref === expectedSubject) && (!expectedPairing || item.pairing_id === expectedPairing)).map(item => ({...item, project_name: group.project.name, project_slug: group.project.slug, project_id: group.project.id}))).sort((a, b) => new Date(b.last_seen_at || b.created_at) - new Date(a.last_seen_at || a.created_at));
  const connected = matches.find(item => item.last_seen_at);
  if (connected) result.innerHTML = `<article class="connect-success"><span>✓</span><div><strong>${esc(harnessNames[selectedConnectHarness])} подключён</strong><p>Проект: ${esc(connected.project_name)} · подтверждено ${fmt(connected.last_seen_at)}</p><button data-enter-project="${esc(connected.project_id)}">Открыть проект</button></div></article>`;
  else if (matches[0]) result.innerHTML = '<div class="connect-waiting"><strong>Команда создана, ждём первый запуск</strong><p>Запустите скопированную команду в папке проекта, затем повторите проверку.</p></div>';
  else result.innerHTML = `<div class="connect-waiting"><strong>${expectedSubject ? 'Эта команда ещё не подключилась' : 'Подключение пока не найдено'}</strong><p>${expectedSubject ? 'Запустите созданную команду в папке проекта и повторите проверку.' : 'Сначала получите и запустите команду в папке проекта.'}</p></div>`;
}
async function openView(name, options = {}) {
  if (name === 'projectdocs') await openLivingDocumentation();
  if (['knowledge','observe'].includes(name)) await openNativeWorkspace(name);
  currentView = name;
  $$('.tab').forEach(node => node.classList.toggle('active', node.dataset.view === name)); $$('.view').forEach(node => node.hidden = node.id !== `${name}-view`);
  const cabinetView = ['home', 'account', 'pricing'].includes(name) || (name === 'connect' && connectMode !== 'current');
  $$('.project-navigation').forEach(node => node.hidden = cabinetView);
  $$('.cabinet-navigation').forEach(node => node.hidden = !cabinetView);
  const sidebarSwitcher = $('#sidebar-project-switcher'); if (sidebarSwitcher) sidebarSwitcher.open = cabinetView && name !== 'pricing';
  $('#sidebar-scope-label').textContent = cabinetView ? 'РАБОЧЕЕ ПРОСТРАНСТВО' : 'ТЕКУЩИЙ ПРОЕКТ';
  $('#sidebar-project-name').textContent = cabinetView ? (organizations.find(item => item.id === organization)?.name || 'Моё пространство') : (currentProject()?.name || 'Проект не выбран');
  if (name === 'workspace' && canManage() && !workspaceLoaded) {
    try { await refreshWorkspace(); workspaceLoaded = true; renderWorkspace(); populateDialogs(); }
    catch (error) { notify(error.message); }
  }
  if (name === 'account' && currentAccountSection === 'workspace' && organization && identity?.auth_type === 'session') {
    try { [workspacePeople, workspaceAgentProfiles] = await Promise.all([api(`/api/v1/organizations/${encodeURIComponent(organization)}/users`), api(`/api/v1/organizations/${encodeURIComponent(organization)}/agent-profiles`)]); renderAccount(); }
    catch (error) { notify(error.message); }
  }
  if (name === 'connect') await prepareConnectPage();
  if (name === 'pricing') await openPricing();
  if (name === 'inbox' && project && can('tasks:read') && can('memory:read')) {
    try {
      [attention, people, tasks] = await Promise.all([api(`/api/v1/projects/${encodeURIComponent(project)}/attention`), api(`/api/v1/projects/${encodeURIComponent(project)}/participants`), api(`/api/v1/projects/${encodeURIComponent(project)}/tasks`)]);
      requests = [...(attention.sections?.incoming_requests || []), ...(attention.sections?.responses_received || [])];
      renderAttention(); populateDialogs();
    } catch (error) { const mount = $('#attention-sections'); if (mount) mount.innerHTML = `<div class="empty">${esc(error.message)}</div>`; }
  }
  if (name === 'board' && project && can('tasks:read')) {
    try { tasks = await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks`); renderTodo(); renderBoard(); renderWorkTree(); renderWorkDetail(); populateDialogs(); }
    catch (error) { $('#todo-list').innerHTML = `<div class="empty">${esc(error.message)}</div>`; }
  }
  if (name === 'documentation') {
    try { await openDocumentation(); } catch (error) { $('#documentation-content').innerHTML = `<div class="empty">${esc(error.message)}</div>`; }
  }
  if (name === 'memory' && project && can('memory:read')) {
    try { await loadContextPacket(); } catch (error) { contextPacket = null; $('#context-briefing').innerHTML = `<div class="empty">Не удалось собрать контекст: ${esc(error.message)}</div>`; }
  }
  document.title = name === 'home' ? 'Continuara' : `${currentProject()?.name || 'Continuara'} · ${document.querySelector(`[data-view="${name}"]`)?.textContent.trim() || 'Continuara'}`;
  if (options.historyMode !== 'none') syncRoute(options.historyMode || 'push');
}

async function restoreRoute() {
  if (!identity) return;
  const route = parseRoute();
  const routedProject = resolveProjectReference(route.project);
  if (route.project && !routedProject) {
    project = ''; sessionStorage.removeItem('cmh_project'); resetDocumentation(); renderShell();
    await openView('home', {historyMode: 'replace'});
    notify('Ссылка проекта неоднозначна или недоступна. Выберите проект в кабинете.');
    return;
  }
  if (routedProject && routedProject.id !== project) {
    project = routedProject.id; resetDocumentation(); organization = currentProject()?.organization_id || organization; sessionStorage.setItem('cmh_project', project); renderShell(); selectedTaskId = route.task || ''; await refresh();
  } else if (route.task) {
    const item = tasks.find(row => row.key === route.task || row.id === route.task); if (item && item.id !== selectedTaskId) { selectedTaskId = item.id; await refreshSelectedActivity(); renderBoard(); renderWorkTree(); renderWorkDetail(); }
  }
  currentWorkspaceSlug = route.workspaceSlug || currentWorkspaceSlug;
  if (route.workspaceSlug) { const targetOrganization = organizations.find(item => item.slug === route.workspaceSlug); if (targetOrganization) { organization = targetOrganization.id; sessionStorage.setItem('continuara_organization', organization); renderShell(); renderAccount(); } }
  selectWorkSection(route.workSection || 'current'); selectAccountSection(route.accountSection || 'profile');
  if (route.project && route.view === 'connect') connectMode = 'current';
  await openView(route.view, {historyMode: route.project ? 'replace' : 'none'});
}
window.addEventListener('popstate', () => { restoreRoute().catch(error => notify(error.message)); });
$('#documentation-tree').onclick = event => { if (event.target.closest('[data-document-start]')) { selectedDocumentId = ''; selectedDocument = null; renderDocumentationTree(); renderProjectGuide(); return; } const toggle = event.target.closest('[data-document-toggle]'); if (toggle) { const id = toggle.dataset.documentToggle; if (collapsedDocumentFolders.has(id)) collapsedDocumentFolders.delete(id); else collapsedDocumentFolders.add(id); renderDocumentationTree(); return; } const target = event.target.closest('[data-document-id]'); if (target) openDocumentation(target.dataset.documentId).catch(error => notify(error.message)); };
$('#documentation-content').onclick = async event => {
  if (event.target.closest('[data-edit-document]') && selectedDocument) { openDocumentDialog(selectedDocument.kind, selectedDocument); return; }
  const guideDocument = event.target.closest('[data-guide-document]'); if (guideDocument) { await openDocumentation(guideDocument.dataset.guideDocument); return; }
  const guideTask = event.target.closest('[data-guide-task]'); if (guideTask) { selectedTaskId = guideTask.dataset.guideTask; selectWorkSection('current'); await refreshSelectedActivity(); renderBoard(); renderWorkTree(); renderWorkDetail(); await openView('board'); }
  const linked = event.target.closest('[data-document-id]'); if (linked) { await openDocumentation(linked.dataset.documentId); return; }
  const wiki = event.target.closest('[data-wiki-target]'); if (wiki) { const target = wiki.dataset.wikiTarget.toLocaleLowerCase(), match = documentationItems.find(item => item.title.toLocaleLowerCase() === target || (item.aliases || []).some(alias => alias.toLocaleLowerCase() === target)); if (match) await openDocumentation(match.id); else notify(`Страница «${wiki.dataset.wikiTarget}» не найдена`); }
};
$('#new-document-page').onclick = () => openDocumentDialog('page');
$('#new-document-folder').onclick = () => openDocumentDialog('folder');
$('#documentation-search-form').onsubmit = async event => { event.preventDefault(); const query = $('#documentation-search').value.trim(); if (!query) { documentationLoaded = false; await openDocumentation(); return; } const result = await api(`/api/v1/projects/${encodeURIComponent(project)}/documentation/search?q=${encodeURIComponent(query)}`); documentationItems = result.items || []; selectedDocumentId = ''; renderDocumentationTree(); };
$('#document-form').onsubmit = async event => {
  event.preventDefault(); const form = new FormData(event.target), nodeId = form.get('node_id');
  const properties = Object.fromEntries(String(form.get('properties') || '').split('\n').map(line => line.split(/:(.*)/s)).filter(parts => parts[0]?.trim()).map(parts => [parts[0].trim(), (parts[1] || '').trim()]));
  const body = {kind: form.get('kind'), title: form.get('title'), parent_id: form.get('parent_id') || null, summary: form.get('summary') || '', content: form.get('kind') === 'page' ? (form.get('content') || '') : '', work_item: form.get('work_item') || null, aliases: String(form.get('aliases') || '').split(',').map(value => value.trim()).filter(Boolean), properties};
  try {
    const saved = nodeId ? await api(`/api/v1/projects/${encodeURIComponent(project)}/documentation/${encodeURIComponent(nodeId)}`, {method: 'PATCH', body: JSON.stringify({...body, kind: undefined, expected_version: Number(form.get('expected_version')), change_reason: form.get('change_reason') || 'Updated from web workspace'})}) : await api(`/api/v1/projects/${encodeURIComponent(project)}/documentation`, {method: 'POST', body: JSON.stringify(body)});
    event.target.closest('dialog').close(); documentationLoaded = false; selectedDocumentId = saved.id; await openDocumentation(saved.id); notify('Документация сохранена');
  } catch (error) { notify(error.message); }
};
async function loadDocumentTemplates() { const result = await api(`/api/v1/projects/${encodeURIComponent(project)}/documentation/templates`); const select = $('#document-template'); select.innerHTML = result.items.map(item => `<option value="${esc(item.key)}">${esc(item.title)}</option>`).join(''); select.onchange = () => { const preset = result.items.find(item => item.key === select.value), form = $('#document-form'); if (!preset || preset.key === 'blank' || form.elements.content.value) return; form.elements.content.value = preset.content; form.elements.properties.value = Object.entries(preset.properties || {}).map(([key, value]) => `${key}: ${value}`).join('\n'); }; }
$('#export-markdown').onclick = async () => { try { const bundle = await api(`/api/v1/projects/${encodeURIComponent(project)}/documentation/export`), blob = new Blob([JSON.stringify(bundle, null, 2)], {type: 'application/json'}), link = document.createElement('a'); link.href = URL.createObjectURL(blob); link.download = `${project}-markdown-export.json`; link.click(); URL.revokeObjectURL(link.href); notify(`Экспортировано страниц: ${bundle.files.length}`); } catch (error) { notify(error.message); } };
function openDialog(id) { $(`#${id}`).showModal(); }
function openTaskCloseout(item) { const form = $('#closeout-form'); form.elements.task.value = item.key; form.elements.intent.value = item.description || item.title; form.elements.result.value = item.progress_summary || ''; openDialog('closeout-dialog'); }

for (const id of ['task-form', 'edit-task-form']) {
  const form = $(`#${id}`), anchor = form?.querySelector('[name="progress_summary"]')?.closest('label') || form?.querySelector('[name="next_step"]')?.closest('label');
  if (form && anchor) anchor.insertAdjacentHTML('beforebegin', '<label>Метки — через запятую<input name="labels" maxlength="1000" placeholder="frontend, срочно"></label><label>Чек-лист — по одному пункту на строку<textarea name="checklist" rows="4" maxlength="20000" placeholder="Подготовить макет\nПроверить на мобильном"></textarea></label><label>Свойства — название: значение<textarea name="properties" rows="3" maxlength="10000" placeholder="Клиент: Acme\nОценка: 5"></textarea></label><label>Связанные карточки<select name="related_tasks" multiple size="4"></select></label><label>Дубликат карточки<select name="duplicate_of"><option value="">Не дубликат</option></select></label><label>Материалы проекта<select name="resource_ids" multiple size="4"></select></label>');
}
$('#task-form h2')?.insertAdjacentHTML('afterend', '<label>Шаблон<select name="template"><option value="blank">Пустая карточка</option><option value="implementation">Реализация</option><option value="research">Исследование</option><option value="verification">Проверка</option></select></label>');
$('#task-form').elements.template.onchange = event => { const form = event.target.form, presets = {blank:{description:'', next_step:'', labels:''}, implementation:{description:'Цель:\n\nОжидаемый результат:', next_step:'Уточнить критерии приёмки и начать реализацию', labels:'implementation'}, research:{description:'Вопрос исследования:\n\nГраницы и источники:\n\nКакое решение должно поддержать:', next_step:'Собрать первичные источники и проверить ключевые гипотезы', labels:'research'}, verification:{description:'Что проверяем:\n\nРиск:\n\nОжидаемое доказательство:', next_step:'Подготовить воспроизводимый сценарий проверки', labels:'verification'}}; const preset = presets[event.target.value]; if (!preset || event.target.value === 'blank' || form.elements.description.value || form.elements.next_step.value) return; form.elements.description.value=preset.description; form.elements.next_step.value=preset.next_step; form.elements.labels.value=preset.labels; };

$('#board-search').oninput = event => { boardQuery = event.target.value.trim().toLocaleLowerCase(); renderBoard(); };
$('#board-label').onchange = event => { boardLabel = event.target.value; renderBoard(); };
$('#board-sort').onchange = event => { boardSort = event.target.value; renderBoard(); };
$('#board-filter-clear').onclick = () => { boardQuery = boardLabel = ''; boardSort = 'position'; $('#board-search').value = ''; $('#board-sort').value = 'position'; renderBoard(); };
$('#quick-todo-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target), due = form.get('due_at'); try { await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks`, {method:'POST', body:JSON.stringify({title:form.get('title'), type:'task', status:form.get('bucket'), priority:2, due_at:due ? new Date(`${due}T23:59:00`).toISOString() : null, next_step:form.get('title')})}); event.target.reset(); tasks=await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks`); renderTodo(); notify('Добавлено в Todo'); } catch(error) { notify(error.message); } };
$('#quick-note-form').onsubmit = async event => { event.preventDefault(); const form=new FormData(event.target),due=form.get('due_at'); try { await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks`,{method:'POST',body:JSON.stringify({title:form.get('title'),type:'task',status:'backlog',priority:4,due_at:due?new Date(`${due}T23:59:00`).toISOString():null,next_step:'Удалить заметку, когда она больше не нужна',labels:['quick-note']})}); event.target.reset(); tasks=await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks`); renderTodo(); notify('Заметка добавлена в быстрый буфер'); } catch(error){notify(error.message);} };
document.addEventListener('click', async event => { const statusButton=event.target.closest('[data-todo-status]'), finishButton=event.target.closest('[data-todo-finish]'); if (finishButton) { const item=tasks.find(row=>row.id===finishButton.dataset.todoFinish); if (item) openTaskCloseout(item); return; } if (!statusButton) return; const item=tasks.find(row=>row.id===statusButton.dataset.id); if (!item) return; try { await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(item.key)}`, {method:'PATCH', body:JSON.stringify({status:statusButton.dataset.todoStatus, expected_version:item.version})}); tasks=await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks`); renderTodo(); } catch(error) { notify(error.message); } });
document.addEventListener('click', async event => { const button=event.target.closest('[data-quick-note-trash]'); if(!button)return; try { await api(`/api/v1/projects/${encodeURIComponent(project)}/trash/work_item/${encodeURIComponent(button.dataset.quickNoteTrash)}`,{method:'POST',body:JSON.stringify({reason:'Quick note expired or dismissed',expected_version:Number(button.dataset.version)})}); if(currentView==='inbox') await openView('inbox',{historyMode:'none'}); else { tasks=await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks`); renderTodo(); } notify('Заметка перемещена в корзину'); } catch(error){notify(error.message);} });
document.addEventListener('click', async event => { const promote=event.target.closest('[data-note-promote]'),snooze=event.target.closest('[data-note-snooze]'); if(!promote&&!snooze)return; const item=tasks.find(row=>row.id===(promote?.dataset.notePromote||snooze?.dataset.noteSnooze)); if(!item)return; try { const payload=promote?{labels:(item.labels||[]).filter(label=>label!=='quick-note'),status:'ready',priority:2,next_step:item.title,expected_version:item.version}:{due_at:new Date(Date.now()+86400000).toISOString(),expected_version:item.version}; await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(item.key)}`,{method:'PATCH',body:JSON.stringify(payload)}); await openView('inbox',{historyMode:'none'}); notify(promote?'Заметка стала задачей':'Заметка отложена до завтра'); } catch(error){notify(error.message);} });
document.addEventListener('submit', async event => { if (event.target.id !== 'card-comment-form') return; event.preventDefault(); const item = tasks.find(row => row.id === selectedTaskId), body = new FormData(event.target).get('body'); if (!item || !body) return; try { await api(`/api/v1/projects/${encodeURIComponent(project)}/activities`, {method:'POST', body:JSON.stringify({object_type:'work_item', object_ref:item.key, event_type:'comment', body})}); await refreshSelectedActivity(); renderWorkDetail(); notify('Комментарий добавлен'); } catch (error) { notify(error.message); } });
document.addEventListener('change', async event => { if (!event.target.matches('[data-check-item]')) return; const item = tasks.find(row => row.id === selectedTaskId), checklist = (item?.checklist || []).map(row => ({...row})), index = Number(event.target.dataset.checkItem); if (!item || !checklist[index]) return; checklist[index].done = event.target.checked; try { const saved = await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(item.key)}`, {method:'PATCH', body:JSON.stringify({checklist, expected_version:item.version, change_reason:'Checklist updated from card'})}); tasks = tasks.map(row => row.id === saved.id ? saved : row); await refreshSelectedActivity(); renderBoard(); renderWorkDetail(); } catch (error) { event.target.checked = !event.target.checked; notify(error.message); } });
document.addEventListener('click', event => { const label = event.target.closest('[data-filter-label]'); if (!label) return; boardLabel = label.dataset.filterLabel; selectWorkSection('board'); renderBoard(); });

let emailChallenge = null;
$('#email-login-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); $('#login-error').textContent = ''; try { emailChallenge = {email: String(form.get('email')).trim().toLowerCase(), ...(await api('/api/v1/auth/email/request-code', {method:'POST', body:JSON.stringify({email:form.get('email')})}))}; event.target.hidden = true; $('#email-code-form').hidden = false; $('#email-code-form input').focus(); } catch (error) { showError(error); } };
$('#email-code-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { const result = await api('/api/v1/auth/email/verify-code', {method:'POST', body:JSON.stringify({email:emailChallenge.email, challenge_id:emailChallenge.challenge_id, code:form.get('code')})}); csrfToken=result.csrf_token; sessionStorage.setItem('continuara_csrf',csrfToken); event.target.reset(); await connect(); } catch(error) { showError(error); } };
$('#email-code-back').onclick = () => { emailChallenge=null; $('#email-code-form').hidden=true; $('#email-login-form').hidden=false; };
document.querySelectorAll('[data-public-agent]').forEach(button => button.onclick = () => {
  document.querySelectorAll('[data-public-agent]').forEach(item => item.classList.toggle('active', item === button));
  sessionStorage.setItem('continuara_preferred_agent', button.dataset.publicAgent);
});
document.querySelectorAll('[data-open-auth]').forEach(button => button.onclick = () => {
  $('#auth-panel').hidden = false;
  document.body.classList.add('auth-open');
  $('#auth-panel input:not([type="hidden"])')?.focus();
});
document.querySelectorAll('[data-close-auth]').forEach(button => button.onclick = () => {
  $('#auth-panel').hidden = true;
  document.body.classList.remove('auth-open');
});
$('#registration-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { const result = await api('/api/v1/auth/register', {method: 'POST', body: JSON.stringify({email: form.get('email'), username: form.get('username'), password: form.get('password'), display_name: form.get('display_name'), organization_name: form.get('organization_name'), project_name: form.get('project_name')})}); csrfToken = result.csrf_token; sessionStorage.setItem('continuara_csrf', csrfToken); event.target.reset(); await connect(); notify('Аккаунт и workspace созданы'); } catch (error) { showError(error); } };
$('#show-registration').onclick = () => { $('#login-panel').hidden = true; $('#registration-panel').hidden = false; };
$('#show-login').onclick = () => { $('#registration-panel').hidden = true; $('#login-panel').hidden = false; };
$('#invite-login').onclick = () => { showPublic(); $('#registration-panel').hidden = true; $('#login-panel').hidden = false; $('#auth-panel').hidden = false; document.body.classList.add('auth-open'); };
$('#invite-register').onclick = () => { showPublic(); $('#login-panel').hidden = true; $('#registration-panel').hidden = false; $('#auth-panel').hidden = false; document.body.classList.add('auth-open'); };
$('#accept-project-invite').onclick = async () => {
  const inviteId = sessionStorage.getItem('continuara_pending_invite_id'), secret = inviteId && sessionStorage.getItem(`continuara_invite_secret_${inviteId}`);
  if (!inviteId || !secret) return showInvitePage(true);
  try {
    const joined = await api(`/api/v1/invitations/${encodeURIComponent(inviteId)}/accept`, {method: 'POST', body: JSON.stringify({secret})});
    sessionStorage.removeItem(`continuara_invite_secret_${inviteId}`); sessionStorage.removeItem('continuara_pending_invite_id');
    project = joined.project_id; sessionStorage.setItem('cmh_project', project);
    history.replaceState(null, '', `${basePath}/projects/${encodeURIComponent(project)}/connect`);
    await connect(); notify(`Проект «${joined.project_name}» добавлен в кабинет`);
  } catch (error) { notify(error.message); await showInvitePage(true); }
};
$('#bootstrap-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { const result = await api('/api/v1/auth/bootstrap', {method: 'POST', headers: {'X-Bootstrap-Secret': form.get('bootstrap_secret')}, body: JSON.stringify({name: form.get('name'), project_name: form.get('project_name'), project_slug: form.get('project_slug')})}); token = result.token; sessionStorage.setItem('cmh_token', token); $('#issued-token').value = token; $('#secret-title').textContent = 'Admin token создан'; openDialog('secret-dialog'); await connect(); } catch (error) { showError(error); } };
$('#disconnect').onclick = async () => { try { if (identity?.auth_type === 'session') await api('/api/v1/auth/logout', {method: 'POST'}); } catch {} sessionStorage.clear(); location.reload(); };
$('#organization').onchange = async event => { organization = event.target.value; sessionStorage.setItem('continuara_organization', organization); project = projectsInOrganization()[0]?.id || ''; if (project) sessionStorage.setItem('cmh_project', project); else sessionStorage.removeItem('cmh_project'); renderShell(); await refresh(); if (!project && canManage()) openDialog('project-dialog'); else await openView('connect'); };
$('#project').onchange = async event => { project = event.target.value; resetDocumentation(); sessionStorage.setItem('cmh_project', project); selectedTaskId = ''; await refresh(); await openView('connect'); };
if ($('#project-nav')) $('#project-nav').onchange = async event => { project = event.target.value; resetDocumentation(); organization = currentProject()?.organization_id || organization; sessionStorage.setItem('cmh_project', project); sessionStorage.setItem('continuara_organization', organization); selectedTaskId = ''; renderShell(); await refresh(); await openView('connect'); };
$$('.tab[data-view]').forEach(node => node.onclick = () => { if (node.dataset.accountTarget) selectAccountSection(node.dataset.accountTarget); if (node.dataset.view === 'connect' && node.classList.contains('project-navigation')) connectMode = 'current'; openView(node.dataset.view); });
const openRequestComposer = () => { populateDialogs(); const selected = tasks.find(item => item.id === selectedTaskId); $('#request-task').value = selected && !['done','cancelled'].includes(selected.status) ? selected.key : ''; openDialog('request-dialog'); };
$('#new-task').onclick = () => openDialog('task-dialog'); $('#new-defect').onclick = () => openDialog('defect-dialog'); $('#new-request').onclick = openRequestComposer; $('#inbox-new-request').onclick = openRequestComposer; $('#inbox-refresh').onclick = () => openView('inbox', {historyMode:'none'}); $('#new-memory').onclick = () => openDialog('memory-dialog'); $('#new-resource').onclick = () => openDialog('resource-dialog'); $('#new-project').onclick = () => openDialog('project-dialog'); $('#new-organization').onclick = () => openDialog('organization-dialog');
$('#workspace-new-project').onclick = () => openDialog('project-dialog');
$('#generate-instant-connect').onclick = async () => { instantConnectCommand = ''; instantConnectAttempt = null; sessionStorage.removeItem('continuara_connect_attempt'); $('#copy-instant-connect').disabled = true; await prepareInstantConnectCommand(true); }; $('#copy-instant-connect').onclick = async () => { if (instantConnectCommand) { await navigator.clipboard.writeText(instantConnectCommand); notify('Команда скопирована'); } }; $('#verify-instant-connect').onclick = () => verifyInstantConnect().catch(error => { $('#connect-verification-result').innerHTML = `<div class="connect-waiting"><strong>Не удалось проверить</strong><p>${esc(error.message)}</p></div>`; }); $('#new-person').onclick = $('#add-person').onclick = () => openDialog('person-dialog'); $('#new-team').onclick = $('#add-team').onclick = () => openDialog('team-dialog'); $('#new-grant').onclick = () => { updateGrantSubjects(); openDialog('grant-dialog'); };
$('#new-invite').onclick = $('#workspace-new-invite').onclick = () => openDialog('invite-dialog');
if ($('#new-milestone')) $('#new-milestone').onclick = () => openDialog('milestone-dialog');
$('#new-agent').onclick = () => { populateDialogs(); openDialog('pairing-dialog'); };
$('#new-token').onclick = () => openDialog('token-dialog');
$('#grant-subject-type').onchange = updateGrantSubjects; $$('.close').forEach(node => node.onclick = () => node.closest('dialog').close());

$('#task-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); const due = form.get('due_at'); try { const created = await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks`, {method: 'POST', body: JSON.stringify({title: form.get('title'), description: form.get('description'), type: form.get('type'), parent: form.get('parent') || null, status: form.get('status'), priority: Number(form.get('priority')), assignee_ref: form.get('assignee_ref') || null, due_at: due ? new Date(due).toISOString() : null, next_step: form.get('next_step'), labels: String(form.get('labels') || '').split(',').map(value => value.trim()).filter(Boolean), checklist: lines(form.get('checklist')).map(text => ({text, done:false})), properties: parseCardProperties(form.get('properties')), related_tasks: form.getAll('related_tasks'), duplicate_of: form.get('duplicate_of') || null, resource_ids: form.getAll('resource_ids')})}); selectedTaskId = created.id; event.target.reset(); $('#task-dialog').close(); await refresh(); notify('Задача создана'); } catch (error) { notify(error.message); } };
$('#defect-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { const created = await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks`, {method: 'POST', body: JSON.stringify({title: form.get('title'), type: 'task', work_kind: 'defect', domains: String(form.get('domains') || '').split(',').map(item => item.trim()).filter(Boolean), status: 'backlog', priority: form.get('severity') === 'critical' ? 0 : form.get('severity') === 'high' ? 1 : 2, next_step: 'Разобрать дефект и определить ответственного', defect: {severity: form.get('severity'), observed_behavior: form.get('observed_behavior'), expected_behavior: form.get('expected_behavior'), reproduction_steps: lines(form.get('reproduction_steps')), environment: form.get('environment') || null, affected_version: form.get('affected_version') || null, source_ref: form.get('source_ref') || null}})}); selectedTaskId = created.id; event.target.reset(); $('#defect-dialog').close(); await refresh(); notify('Дефект добавлен в общую очередь'); } catch (error) { notify(error.message); } };
$('#request-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target), due = form.get('due_at'), expires = form.get('expires_at'); try { await api(`/api/v1/projects/${encodeURIComponent(project)}/requests`, {method: 'POST', headers: {'Idempotency-Key': crypto.randomUUID()}, body: JSON.stringify({request_type: form.get('request_type'), domain: form.get('domain'), blocking: form.get('blocking') === 'on', to_principal: form.get('to_principal'), task: form.get('task') || null, subject: form.get('subject'), context: form.get('context'), expected_response: form.get('expected_response'), due_at: due ? new Date(due).toISOString() : null, expires_at: expires ? new Date(expires).toISOString() : null})}); event.target.reset(); $('#request-dialog').close(); if(currentView==='inbox') await openView('inbox',{historyMode:'none'}); else await refresh(); notify('Запрос отправлен'); } catch (error) { notify(error.message); } };
$('#request-answer-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { await api(`/api/v1/projects/${encodeURIComponent(project)}/requests/${encodeURIComponent(form.get('request_id'))}/transition`, {method: 'POST', headers: {'Idempotency-Key': crypto.randomUUID()}, body: JSON.stringify({action: form.get('action'), response: form.get('response'), decision: form.get('decision'), expected_version: Number(form.get('expected_version'))})}); $('#request-answer-dialog').close(); if(currentView==='inbox') await openView('inbox',{historyMode:'none'}); else await refresh(); notify(form.get('action') === 'answer' ? 'Решение сохранено, работа может продолжаться' : 'Запрос обновлён'); } catch (error) { notify(error.message); } };
const lines = value => String(value || '').split('\n').map(item => item.trim()).filter(Boolean);
const parseCardProperties = value => lines(value).map(row => { const split = row.indexOf(':'); const name = (split < 0 ? row : row.slice(0, split)).trim(), raw = split < 0 ? '' : row.slice(split + 1).trim(); let parsed = raw; if (/^-?\d+(\.\d+)?$/.test(raw)) parsed = Number(raw); else if (raw === 'true' || raw === 'false') parsed = raw === 'true'; return {name, value: parsed || (raw === '' ? null : parsed)}; });
const localDateValue = value => { if (!value) return ''; const date = new Date(value); return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16); };
$('#closeout-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(form.get('task'))}/closeout`, {method: 'POST', body: JSON.stringify({intent: form.get('intent'), result: form.get('result'), went_well: lines(form.get('went_well')), problems: lines(form.get('problems')), decisions: lines(form.get('decisions')).map(summary => ({summary})), rejected_options: lines(form.get('rejected_options')).map(summary => ({summary})), artifacts: lines(form.get('artifacts')).map(ref => ({ref})), proposed_lessons: lines(form.get('proposed_lessons')), next_actions: lines(form.get('next_actions'))})}); event.target.reset(); $('#closeout-dialog').close(); await refresh(); notify('Итоговый артефакт сохранён, работа завершена'); } catch (error) { notify(error.message); } };
$('#lesson-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); const decision = form.get('decision'); try { await api(`/api/v1/projects/${encodeURIComponent(project)}/lesson-proposals/${encodeURIComponent(form.get('proposal_id'))}/review`, {method: 'POST', body: JSON.stringify({decision, title: form.get('title') || null, body: form.get('body') || null, review_note: form.get('review_note')})}); event.target.reset(); $('#lesson-dialog').close(); await refresh(); notify(decision === 'accept' ? 'Вывод опубликован в знания' : 'Вывод отклонён'); } catch (error) { notify(error.message); } };
$('#edit-task-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target), due = form.get('due_at'), current = tasks.find(item => item.key === form.get('task')), oldChecks = new Map((current?.checklist || []).map(row => [row.text, row.done])); try { await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(form.get('task'))}`, {method: 'PATCH', body: JSON.stringify({title: form.get('title'), description: form.get('description'), type: form.get('type'), status: current?.status === 'done' ? undefined : form.get('status'), parent: form.get('parent') || null, priority: Number(form.get('priority')), assignee_ref: form.get('assignee_ref') || null, watchers: lines(form.get('watchers')), acceptance_criteria: lines(form.get('acceptance_criteria')), dependencies: lines(form.get('dependencies')), due_at: due ? new Date(due).toISOString() : null, labels: String(form.get('labels') || '').split(',').map(value => value.trim()).filter(Boolean), checklist: lines(form.get('checklist')).map(text => ({text, done:Boolean(oldChecks.get(text))})), properties: parseCardProperties(form.get('properties')), related_tasks: form.getAll('related_tasks'), duplicate_of: form.get('duplicate_of') || null, resource_ids: form.getAll('resource_ids'), progress_summary: form.get('progress_summary'), next_step: form.get('next_step'), expected_version: Number(form.get('expected_version'))})}); $('#edit-task-dialog').close(); await refresh(); notify('Задача обновлена'); } catch (error) { notify(error.message); } };
['#work-filter-query','#work-filter-type','#work-filter-status'].forEach(selector => { $(selector).oninput = renderWorkTree; });
$('#bulk-apply').onclick = async () => { const status = $('#bulk-status').value, selected = tasks.filter(item => bulkWorkIds.has(item.id)); if (!selected.length) return; try { $('#bulk-apply').disabled = true; for (const item of selected) await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(item.key)}`, {method: 'PATCH', body: JSON.stringify({status, expected_version: item.version})}); bulkWorkIds.clear(); await refresh(); notify(`Обновлено задач: ${selected.length}`); } catch (error) { notify(`Групповое изменение остановлено: ${error.message}`); await refresh(); } };
$('#memory-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { await api(`/api/v1/projects/${encodeURIComponent(project)}/memories`, {method: 'POST', body: JSON.stringify({kind: form.get('kind'), status: form.get('status'), subject_key: form.get('subject_key') || null, title: form.get('title'), body: form.get('body'), tags: String(form.get('tags')).split(',').map(item => item.trim()).filter(Boolean)})}); event.target.reset(); $('#memory-dialog').close(); await refresh(); notify('Знание сохранено'); } catch (error) { notify(error.message); } };
$('#resource-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { await api(`/api/v1/projects/${encodeURIComponent(project)}/resources`, {method: 'POST', body: JSON.stringify({kind: form.get('kind'), title: form.get('title'), locator: form.get('locator'), l0_abstract: form.get('l0_abstract'), l1_overview: form.get('l1_overview'), fingerprint: form.get('fingerprint') || null, metadata: {source: 'web'}})}); event.target.reset(); $('#resource-dialog').close(); await refresh(); notify('Источник проекта добавлен'); } catch (error) { notify(error.message); } };
$('#milestone-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { await api(`/api/v1/projects/${encodeURIComponent(project)}/milestones`, {method: 'POST', body: JSON.stringify({title: form.get('title'), description: form.get('description')})}); event.target.reset(); $('#milestone-dialog').close(); await refresh(); notify('Контрольный этап проекта зафиксирован'); } catch (error) { notify(error.message); } };
$('#organization-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { const created = await api('/api/v1/organizations', {method: 'POST', body: JSON.stringify({name: form.get('name')})}); organizations = await api('/api/v1/organizations'); organization = created.id; project = ''; sessionStorage.setItem('continuara_organization', organization); event.target.reset(); $('#organization-dialog').close(); renderShell(); await refresh(); await openView('home'); notify('Пространство создано — добавьте проект или пригласите коллег'); } catch (error) { notify(error.message); } };
$('#project-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { const created = await api('/api/v1/projects', {method: 'POST', body: JSON.stringify({name: form.get('name'), slug: form.get('slug'), instructions: form.get('instructions'), organization})}); projects = await api('/api/v1/projects'); project = created.id; selectedTaskId = ''; sessionStorage.setItem('cmh_project', project); event.target.reset(); $('#project-dialog').close(); renderShell(); await refresh(); await openView('connect'); notify('Проект создан'); } catch (error) { notify(error.message); } };
$('#person-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { await api(`/api/v1/organizations/${encodeURIComponent(organization)}/users`, {method: 'POST', body: JSON.stringify({name: form.get('name'), role: form.get('role')})}); event.target.reset(); $('#person-dialog').close(); await refreshWorkspace(); renderAll(); notify('Участник добавлен'); } catch (error) { notify(error.message); } };
$('#team-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { await api(`/api/v1/organizations/${encodeURIComponent(organization)}/teams`, {method: 'POST', body: JSON.stringify({name: form.get('name'), slug: form.get('slug')})}); event.target.reset(); $('#team-dialog').close(); await refreshWorkspace(); renderAll(); notify('Команда создана'); } catch (error) { notify(error.message); } };
$('#member-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { await api(`/api/v1/teams/${encodeURIComponent(form.get('team_id'))}/members`, {method: 'POST', body: JSON.stringify({user_id: form.get('user_id'), role: form.get('role')})}); $('#member-dialog').close(); await refreshWorkspace(); renderAll(); notify('Участник добавлен в команду'); } catch (error) { notify(error.message); } };
$('#grant-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); const type = form.get('subject_type'); try { await api(`/api/v1/projects/${encodeURIComponent(project)}/grants`, {method: 'POST', body: JSON.stringify({[`${type}_id`]: form.get('subject_id'), role: form.get('role')})}); $('#grant-dialog').close(); await refreshWorkspace(); renderAll(); notify('Доступ выдан'); } catch (error) { notify(error.message); } };
$('#invite-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { const invite = await api(`/api/v1/projects/${encodeURIComponent(project)}/invites`, {method: 'POST', body: JSON.stringify({email: form.get('email'), project_role: form.get('project_role'), ttl_days: Number(form.get('ttl_days'))})}); $('#issued-token').value = invite.invite_url.startsWith('http') ? invite.invite_url : `${location.origin}${invite.invite_url}`; $('#secret-title').textContent = 'Приглашение отправлено'; $('#secret-help').textContent = `Письмо отправлено на ${invite.recipient_email}. Ссылку ниже можно передать вручную, пока окно открыто.`; $('#secret-field-label').textContent = 'Резервная ссылка'; event.target.reset(); $('#invite-dialog').close(); openDialog('secret-dialog'); await refreshWorkspace(); renderAll(); } catch (error) { notify(error.message); } };
$('#accept-invite-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { const joined = await api('/api/v1/invites/accept', {method: 'POST', body: JSON.stringify({code: form.get('code')})}); event.target.reset(); [organizations, projects, account] = await Promise.all([api('/api/v1/organizations'), api('/api/v1/projects'), api('/api/v1/account')]); organization = joined.organization_id; sessionStorage.setItem('continuara_organization', organization); project = projectsInOrganization()[0]?.id || projects[0]?.id || ''; renderShell(); await refresh(); notify(`Вы присоединились к ${joined.organization_name}`); } catch (error) { notify(error.message); } };
$('#password-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); try { await api('/api/v1/account/password', {method: 'POST', body: JSON.stringify({current_password: form.get('current_password'), new_password: form.get('new_password')})}); event.target.reset(); account = await api('/api/v1/account'); renderAccount(); notify('Пароль обновлён, остальные сессии завершены'); } catch (error) { notify(error.message); } };
$('#show-password-form').onclick = () => { $('#password-form').hidden = false; $('#show-password-form').hidden = true; $('#password-form').elements.current_password.focus(); };
$('#cancel-password-form').onclick = () => { $('#password-form').reset(); $('#password-form').hidden = true; $('#show-password-form').hidden = false; };
$('#token-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); const scopes = form.getAll('scopes'); if (!scopes.length) return notify('Выберите хотя бы одно разрешение'); const expires = new Date(Date.now() + Number(form.get('ttl')) * 86400000).toISOString(); try { const issued = await api('/api/v1/auth/tokens', {method: 'POST', body: JSON.stringify({name: form.get('name'), subject_ref: `agent:${Date.now()}`, project, scopes, expires_at: expires})}); $('#issued-token').value = issued.token; $('#secret-title').textContent = `Ключ «${issued.name}» создан`; event.target.reset(); $('#token-dialog').close(); openDialog('secret-dialog'); await refreshWorkspace(); renderAll(); } catch (error) { notify(error.message); } };
$('#pairing-form').onsubmit = async event => { event.preventDefault(); const form = new FormData(event.target); const scopes = form.getAll('scopes'); if (!scopes.length) return notify('Выберите хотя бы одно разрешение'); try { const issued = await api('/api/v1/auth/device-pairings', {method: 'POST', body: JSON.stringify({project, name: form.get('name'), harness: 'codex', subject_ref: `device:${Date.now()}/harness:codex`, scopes, ttl_minutes: 10})}); const service = `${location.origin}${basePath}`; $('#issued-token').value = `curl -fsSL '${service}/install.sh' | sh -s -- --url '${service}' --code '${issued.code}' --project '${project}' --harness 'codex'`; $('#secret-title').textContent = 'Codex готов к подключению'; event.target.reset(); $('#pairing-dialog').close(); openDialog('secret-dialog'); } catch (error) { notify(error.message); } };
$('#search-form').onsubmit = async event => { event.preventDefault(); const query = $('#search').value.trim(); try { renderMemories(query ? await api(`/api/v1/projects/${encodeURIComponent(project)}/memories/search?q=${encodeURIComponent(query)}`) : memories); } catch (error) { notify(error.message); } };
$('#resource-search-form').onsubmit = async event => { event.preventDefault(); const query = $('#resource-search').value.trim(); try { renderResources(query ? await api(`/api/v1/projects/${encodeURIComponent(project)}/resources?query=${encodeURIComponent(query)}`) : resources); } catch (error) { notify(error.message); } };
$('#refresh-context').onclick = () => loadContextPacket().catch(error => notify(error.message));
$('#copy-token').onclick = async () => { await navigator.clipboard.writeText($('#issued-token').value); notify('Токен скопирован'); }; $('#close-secret').onclick = () => { $('#issued-token').value = ''; $('#secret-dialog').close(); };

document.body.addEventListener('click', async event => {
  const connectAction = event.target.closest('[data-connect-mode]'); if (connectAction) { connectMode = connectAction.dataset.connectMode === 'current' ? 'current' : 'discover'; instantConnectCommand = ''; await openView('connect'); }
  const harnessChoice = event.target.closest('[data-connect-harness]'); if (harnessChoice) { selectedConnectHarness = harnessChoice.dataset.connectHarness; sessionStorage.setItem('continuara_connect_harness', selectedConnectHarness); instantConnectCommand = ''; $('#copy-instant-connect').disabled = true; $$('[data-connect-harness]').forEach(node => node.classList.toggle('active', node === harnessChoice)); await prepareConnectPage(); }
  const accountSection = event.target.closest('[data-account-section]'); if (accountSection) { selectAccountSection(accountSection.dataset.accountSection); syncRoute(); }
  const sidebarWorkspace = event.target.closest('[data-open-sidebar-workspace]'); if (sidebarWorkspace) { organization = sidebarWorkspace.dataset.openSidebarWorkspace; currentWorkspaceSlug = organizations.find(item => item.id === organization)?.slug || ''; sessionStorage.setItem('continuara_organization', organization); const available = projectsInOrganization().filter(item => item.status !== 'archived'); if (!available.some(item => item.id === project)) project = available[0]?.id || ''; if (project) sessionStorage.setItem('cmh_project', project); else sessionStorage.removeItem('cmh_project'); renderShell(); renderHome(); await openView('home'); }
  const openOrganization = event.target.closest('[data-open-organization]'); if (openOrganization) { organization = openOrganization.dataset.openOrganization; currentWorkspaceSlug = organizations.find(item => item.id === organization)?.slug || ''; sessionStorage.setItem('continuara_organization', organization); project = projectsInOrganization()[0]?.id || ''; [workspacePeople, workspaceAgentProfiles] = await Promise.all([api(`/api/v1/organizations/${encodeURIComponent(organization)}/users`), api(`/api/v1/organizations/${encodeURIComponent(organization)}/agent-profiles`)]); renderShell(); renderAccount(); selectAccountSection('workspace'); syncRoute(); }
  const enterProject = event.target.closest('[data-enter-project]'); if (enterProject) { project = enterProject.dataset.enterProject; organization = currentProject()?.organization_id || organization; sessionStorage.setItem('cmh_project', project); sessionStorage.setItem('continuara_organization', organization); const sidebarSwitcher = $('#sidebar-project-switcher'); if (sidebarSwitcher) sidebarSwitcher.open = false; renderShell(); await refresh(); connectMode = 'current'; await openView('connect'); }
  const projectStatus = event.target.closest('[data-project-status]'); if (projectStatus) { const nextStatus = projectStatus.dataset.nextStatus, label = nextStatus === 'archived' ? 'перенести проект в архив' : 'вернуть проект из архива'; if (!confirm(`${label}?`)) return; try { const updated = await api(`/api/v1/projects/${encodeURIComponent(projectStatus.dataset.projectStatus)}`, {method:'PATCH', body:JSON.stringify({status:nextStatus, change_reason:nextStatus === 'archived' ? 'Перенос проекта в архив из кабинета' : 'Восстановление проекта из архива'})}); projects = projects.map(item => item.id === updated.id ? updated : item); workspaceOverview = await api('/api/v1/account/workspaces'); if (nextStatus === 'archived' && project === updated.id) { project = projects.find(item => item.status !== 'archived')?.id || ''; if (project) sessionStorage.setItem('cmh_project', project); else sessionStorage.removeItem('cmh_project'); } renderShell(); renderHome(); renderAccount(); notify(nextStatus === 'archived' ? 'Проект перенесён в архив' : 'Проект возвращён'); } catch (error) { notify(error.message); } }
  const workSection = event.target.closest('[data-work-section]'); if (workSection) { selectWorkSection(workSection.dataset.workSection); syncRoute(); }
  const copy = event.target.closest('[data-copy-target]'); if (copy) { await navigator.clipboard.writeText($(`#${copy.dataset.copyTarget}`).textContent); notify('Команда скопирована'); }
  const view = event.target.closest('[data-open-view]'); if (view) { if (view.dataset.openView === 'board') selectWorkSection('current'); openView(view.dataset.openView); }
  const overviewTask = event.target.closest('[data-overview-task]'); if (overviewTask) { selectedTaskId = overviewTask.dataset.overviewTask; selectWorkSection('current'); await refreshSelectedActivity(); renderBoard(); renderWorkTree(); renderWorkDetail(); openView('board'); }
  const attentionWork = event.target.closest('[data-attention-work]'); if (attentionWork) { selectedTaskId = attentionWork.dataset.attentionWork; selectWorkSection('current'); await openView('board'); await refreshSelectedActivity(); renderWorkDetail(); }
  const preset = event.target.closest('[data-work-preset]'); if (preset) { workPreset = preset.dataset.workPreset; renderWorkTree(); }
  const applyPlan = event.target.closest('[data-plan-apply]'); if (applyPlan) { const id = applyPlan.dataset.planApply; const selected = $$(`[data-plan-change="${CSS.escape(id)}"]:checked`).map(node => node.value); if (!selected.length) return notify('Выберите хотя бы одно изменение'); try { await api(`/api/v1/projects/${encodeURIComponent(project)}/plan-proposals/${encodeURIComponent(id)}/decision`, {method: 'POST', headers: {'Idempotency-Key': crypto.randomUUID()}, body: JSON.stringify({decision: 'apply', selected_change_ids: selected})}); await refresh(); notify('Выбранные изменения плана применены'); } catch (error) { notify(error.message); } }
  const rejectPlan = event.target.closest('[data-plan-reject]'); if (rejectPlan && confirm('Отклонить предложение планировщика?')) { try { await api(`/api/v1/projects/${encodeURIComponent(project)}/plan-proposals/${encodeURIComponent(rejectPlan.dataset.planReject)}/decision`, {method: 'POST', headers: {'Idempotency-Key': crypto.randomUUID()}, body: JSON.stringify({decision: 'reject'})}); await refresh(); notify('Предложение отклонено'); } catch (error) { notify(error.message); } }
  const workItem = event.target.closest('[data-work-item]'); if (workItem) { selectedTaskId = workItem.dataset.workItem; populateDialogs(); await refreshSelectedActivity(); renderBoard(); renderWorkTree(); renderWorkDetail(); syncRoute(); if (currentWorkSection === 'board') $('#work-detail')?.scrollIntoView({behavior: 'smooth', block: 'start'}); }
  const addChild = event.target.closest('[data-add-child]'); if (addChild) { populateDialogs(); const form = $('#task-form'); form.reset(); form.elements.type.value = 'task'; form.elements.parent.value = addChild.dataset.addChild; form.elements.status.value = 'backlog'; form.elements.priority.value = '2'; openDialog('task-dialog'); form.elements.title.focus(); }
  const workKey = event.target.closest('[data-work-key]'); if (workKey) { const item = tasks.find(row => row.key === workKey.dataset.workKey); if (item) { selectedTaskId = item.id; await refreshSelectedActivity(); renderBoard(); renderWorkTree(); renderWorkDetail(); syncRoute(); } }
  const requestAction = event.target.closest('[data-request-action]'); if (requestAction) { const item = requests.find(row => row.id === requestAction.dataset.requestId); if (item) { const action = requestAction.dataset.requestAction; if (action === 'answer') { const form = $('#request-answer-form'); form.elements.request_id.value = item.id; form.elements.action.value = action; form.elements.expected_version.value = item.version; form.elements.response.value = ''; $('#request-answer-title').textContent = item.subject; $('#request-response-label').hidden = false; $('#request-answer-submit').textContent = 'Отправить ответ'; openDialog('request-answer-dialog'); } else if ((action !== 'cancel' || confirm('Отменить этот запрос?'))) { try { await api(`/api/v1/projects/${encodeURIComponent(project)}/requests/${encodeURIComponent(item.id)}/transition`, {method: 'POST', headers: {'Idempotency-Key': crypto.randomUUID()}, body: JSON.stringify({action, expected_version: item.version})}); if(currentView==='inbox') await openView('inbox',{historyMode:'none'}); else await refresh(); notify(action === 'acknowledge' ? 'Запрос принят в работу' : action === 'resolve' ? 'Запрос завершён' : 'Запрос отменён'); } catch (error) { notify(error.message); } } } }
  const requestThread = event.target.closest('[data-request-thread]'); if (requestThread) { const id = requestThread.dataset.requestThread; if (requestThreads[id]) delete requestThreads[id]; else { try { requestThreads[id] = await api(`/api/v1/projects/${encodeURIComponent(project)}/requests/${encodeURIComponent(id)}/thread`); } catch (error) { return notify(error.message); } } renderRequests(); }
  const editWork = event.target.closest('[data-edit-work]'); if (editWork) { const item = tasks.find(row => row.id === editWork.dataset.editWork); if (item) { selectedTaskId = item.id; populateDialogs(); const form = $('#edit-task-form'); form.elements.task.value = item.key; form.elements.expected_version.value = item.version; form.elements.title.value = item.title; form.elements.description.value = item.description || ''; form.elements.type.value = item.type || 'task'; form.elements.status.value = item.status; form.elements.parent.value = item.parent?.key || ''; form.elements.priority.value = item.priority; form.elements.assignee_ref.value = item.assignee_ref || ''; form.elements.due_at.value = localDateValue(item.due_at); form.elements.watchers.value = (item.watchers || []).join('\n'); form.elements.acceptance_criteria.value = (item.acceptance_criteria || []).join('\n'); form.elements.dependencies.value = (item.dependency_items || []).map(row => row.key).join('\n'); form.elements.labels.value = (item.labels || []).join(', '); form.elements.checklist.value = (item.checklist || []).map(row => row.text).join('\n'); form.elements.properties.value = (item.properties || []).map(row => `${row.name}: ${row.value ?? ''}`).join('\n'); for (const option of form.elements.related_tasks.options) option.selected = (item.related_items || []).some(row => row.key === option.value); form.elements.duplicate_of.value = item.duplicate_of?.key || ''; for (const option of form.elements.resource_ids.options) option.selected = (item.attachments || []).some(row => row.id === option.value); form.elements.progress_summary.value = item.progress_summary || ''; form.elements.next_step.value = item.next_step || ''; openDialog('edit-task-dialog'); } }
  const moreActivity = event.target.closest('[data-more-activity]'); if (moreActivity && activityNextCursor) { const item = tasks.find(row => row.id === selectedTaskId); const page = await api(`/api/v1/projects/${encodeURIComponent(project)}/activities/page?object_type=work_item&object_ref=${encodeURIComponent(item.key)}&limit=30&cursor=${encodeURIComponent(activityNextCursor)}`); selectedActivities.push(...page.items); activityNextCursor = page.next_cursor; renderWorkDetail(); }
  const moreRevisions = event.target.closest('[data-more-revisions]'); if (moreRevisions && taskRevisionNextCursor) { const item = tasks.find(row => row.id === selectedTaskId); const page = await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(item.key)}/revisions/page?limit=30&cursor=${encodeURIComponent(taskRevisionNextCursor)}`); selectedTaskRevisions.push(...page.items); taskRevisionNextCursor = page.next_cursor; renderWorkDetail(); }
  const moreProjectRevisions = event.target.closest('[data-more-project-revisions]'); if (moreProjectRevisions && projectRevisionNextCursor) { const page = await api(`/api/v1/projects/${encodeURIComponent(project)}/revisions/page?limit=30&cursor=${encodeURIComponent(projectRevisionNextCursor)}`); projectRevisions.push(...page.items); projectRevisionNextCursor = page.next_cursor; renderProjectVersions(); }
  const restoreRevision = event.target.closest('[data-restore-revision]'); if (restoreRevision) { const item = tasks.find(row => row.id === selectedTaskId); const reason = prompt('Почему нужно восстановить эту версию? История не будет удалена.'); if (item && reason?.trim()) { try { await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(item.key)}/revisions/restore`, {method: 'POST', body: JSON.stringify({revision: Number(restoreRevision.dataset.restoreRevision), reason: reason.trim(), expected_version: item.version})}); await refresh(); notify('Старая версия восстановлена как новая'); } catch (error) { notify(error.message); } } }
  const compareRevisions = event.target.closest('[data-compare-revisions]'); if (compareRevisions) { const item = tasks.find(row => row.id === selectedTaskId); if (item) { try { selectedRevisionDiff = await api(`/api/v1/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(item.key)}/revisions/diff?from_revision=${encodeURIComponent($('#revision-from').value)}&to_revision=${encodeURIComponent($('#revision-to').value)}`); renderWorkDetail(); } catch (error) { notify(error.message); } } }
  const restoreProjectRevision = event.target.closest('[data-restore-project-revision]'); if (restoreProjectRevision) { const reason = prompt('Почему нужно восстановить инструкции проекта? История не будет удалена.'); if (reason?.trim()) { try { await api(`/api/v1/projects/${encodeURIComponent(project)}/revisions/restore`, {method: 'POST', body: JSON.stringify({revision: Number(restoreProjectRevision.dataset.restoreProjectRevision), reason: reason.trim(), expected_version: currentProject().version})}); projects = await api('/api/v1/projects'); await refresh(); notify('Инструкции проекта восстановлены как новая версия'); } catch (error) { notify(error.message); } } }
  const closeout = event.target.closest('[data-closeout]'); if (closeout) { const item = tasks.find(row => row.id === closeout.dataset.closeout); if (item) openTaskCloseout(item); }
  const review = event.target.closest('[data-review-lesson]'); if (review) { const item = lessonProposals.find(row => row.id === review.dataset.reviewLesson); if (item) { const form = $('#lesson-form'); form.elements.proposal_id.value = item.id; form.elements.decision.value = review.dataset.decision; form.elements.body.value = item.body; form.elements.title.value = ''; form.elements.review_note.value = ''; $('#lesson-dialog-title').textContent = review.dataset.decision === 'accept' ? 'Принять вывод' : 'Отклонить вывод'; $('#lesson-submit').textContent = review.dataset.decision === 'accept' ? 'Принять и опубликовать' : 'Отклонить'; form.elements.title.closest('label').hidden = review.dataset.decision !== 'accept'; openDialog('lesson-dialog'); } }
  const trash = event.target.closest('[data-trash-type]'); if (trash) { const reason = prompt('Почему объект нужно убрать? Он останется в корзине и его можно восстановить.'); if (reason?.trim()) { try { await api(`/api/v1/projects/${encodeURIComponent(project)}/trash/${encodeURIComponent(trash.dataset.trashType)}/${encodeURIComponent(trash.dataset.trashRef)}`, {method: 'POST', body: JSON.stringify({reason: reason.trim()})}); trashLoaded = false; await refresh(); notify('Объект перемещён в корзину'); } catch (error) { notify(error.message); } } }
  const restore = event.target.closest('[data-restore-type]'); if (restore) { try { await api(`/api/v1/projects/${encodeURIComponent(project)}/trash/${encodeURIComponent(restore.dataset.restoreType)}/${encodeURIComponent(restore.dataset.restoreId)}/restore`, {method: 'POST', body: JSON.stringify({expected_version: Number(restore.dataset.restoreVersion)})}); trashItems = await api(`/api/v1/projects/${encodeURIComponent(project)}/trash`); await refresh(); trashLoaded = true; renderTrash(); notify('Объект восстановлен'); } catch (error) { notify(error.message); } }
  const addMember = event.target.closest('[data-add-member]'); if (addMember) { populateDialogs(); $('#member-team').value = addMember.dataset.addMember; openDialog('member-dialog'); }
  const removeMember = event.target.closest('[data-remove-member]'); if (removeMember && confirm('Убрать участника из команды?')) { try { await api(`/api/v1/teams/${encodeURIComponent(removeMember.dataset.removeMember)}/members/${encodeURIComponent(removeMember.dataset.userId)}`, {method: 'DELETE'}); await refreshWorkspace(); renderAll(); notify('Участник удалён из команды'); } catch (error) { notify(error.message); } }
  const revokeGrant = event.target.closest('[data-revoke-grant]'); if (revokeGrant && confirm('Убрать этот доступ к проекту?')) { try { await api(`/api/v1/projects/${encodeURIComponent(project)}/grants/${encodeURIComponent(revokeGrant.dataset.revokeGrant)}/${encodeURIComponent(revokeGrant.dataset.subjectId)}`, {method: 'DELETE'}); await refreshWorkspace(); renderAll(); notify('Доступ отозван'); } catch (error) { notify(error.message); } }
  const revokeProjectInvite = event.target.closest('[data-revoke-project-invite]'); if (revokeProjectInvite && confirm('Отозвать эту ссылку приглашения?')) { try { await api(`/api/v1/projects/${encodeURIComponent(project)}/invites/${encodeURIComponent(revokeProjectInvite.dataset.revokeProjectInvite)}`, {method: 'DELETE'}); await refreshWorkspace(); renderAll(); notify('Ссылка отозвана'); } catch (error) { notify(error.message); } }
  const resendProjectInvite = event.target.closest('[data-resend-project-invite]'); if (resendProjectInvite) { try { await api(`/api/v1/projects/${encodeURIComponent(project)}/invites/${encodeURIComponent(resendProjectInvite.dataset.resendProjectInvite)}/resend`, {method:'POST'}); await refreshWorkspace(); renderAll(); notify('Новое письмо отправлено; прежняя ссылка отозвана'); } catch (error) { await refreshWorkspace(); renderAll(); notify(error.message); } }
  const revoke = event.target.closest('[data-revoke]'); if (revoke && confirm('Отозвать этот токен? Подключение сразу перестанет работать.')) { try { await api(`/api/v1/auth/tokens/${encodeURIComponent(revoke.dataset.revoke)}`, {method: 'DELETE'}); await refreshWorkspace(); renderAll(); notify('Токен отозван'); } catch (error) { notify(error.message); } }
  const revokeDevice = event.target.closest('[data-revoke-device]'); if (revokeDevice && confirm('Отключить это устройство? Access и обновление сразу перестанут работать.')) { try { await api(`/api/v1/projects/${encodeURIComponent(project)}/devices/${encodeURIComponent(revokeDevice.dataset.revokeDevice)}`, {method: 'DELETE'}); await refreshWorkspace(); renderAll(); notify('Устройство отключено'); } catch (error) { notify(error.message); } }
  const revokeSession = event.target.closest('[data-revoke-session]'); if (revokeSession && confirm('Завершить эту browser session?')) { try { await api(`/api/v1/account/sessions/${encodeURIComponent(revokeSession.dataset.revokeSession)}`, {method: 'DELETE'}); if (revokeSession.dataset.revokeSession === account.current_session_id) { sessionStorage.clear(); location.reload(); return; } account = await api('/api/v1/account'); renderAccount(); notify('Сессия завершена'); } catch (error) { notify(error.message); } }
});

document.body.addEventListener('change', event => {
  const checkbox = event.target.closest('[data-bulk-work]');
  if (!checkbox) return;
  if (checkbox.checked) bulkWorkIds.add(checkbox.dataset.bulkWork); else bulkWorkIds.delete(checkbox.dataset.bulkWork);
  renderBulkPlan();
});

boot();

// Standalone edition: use the existing session API without an email provider.
$('#password-login-form').onsubmit = async event => {
  event.preventDefault();
  const form = new FormData(event.target);
  $('#login-error').textContent = '';
  try {
    const result = await api('/api/v1/auth/login', {method:'POST', body:JSON.stringify({username:form.get('username'), password:form.get('password')})});
    csrfToken = result.csrf_token;
    sessionStorage.setItem('continuara_csrf', csrfToken);
    event.target.reset();
    await connect();
  } catch (error) { showError(error); }
};
