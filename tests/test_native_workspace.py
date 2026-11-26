"""Acceptance boundaries for explicit publication and repository resolution."""
import json

from codex_memory_hub.repository_identity import normalize_remote


def issue(client, owner, project, subject, scopes=None):
    response = client.post('/api/v1/auth/tokens', headers=owner, json={
        'project': project, 'name': subject, 'subject_ref': subject,
        'scopes': scopes or ['memory:read', 'memory:write', 'tasks:read', 'tasks:write'],
    })
    assert response.status_code == 201
    data = response.json()
    return {'Authorization': 'Bearer ' + data['token']}, data['id']


def test_publication_offline_author_supersession_replay_and_revocation(client, admin):
    _, owner = admin
    for project in ('development', 'private'):
        assert client.post('/api/v1/projects', headers=owner, json={'name':project,'slug':project}).status_code == 201
    source, source_id = issue(client, owner, 'default', 'agent:ops')
    reader, reader_id = issue(client, owner, 'development', 'agent:developer', ['memory:read'])
    private, _ = issue(client, owner, 'private', 'agent:private', ['memory:read'])
    base = '/api/v1/projects/default'
    target = '/api/v1/projects/development'
    rule_response = client.post(base + '/publication-rules', headers=owner, json={'target_project':'development','title':'Development'})
    assert rule_response.status_code == 200
    rule = rule_response.json()[0]
    assert client.post(base + '/publication-rules', headers=source, json={'target_project':'private','title':'Unauthorized'}).status_code == 403
    memory = client.post(base + '/memories', headers=source, json={
        'kind':'procedure','title':'API deployment','body':'Canary v1. Check health. Roll back to prior image.',
        'subject_key':'deploy.api','status':'confirmed','source_ref':'repo:docs/runbook.md',
    }).json()
    payload = {'memory_id':memory['id'],'rule_id':rule['id']}
    publication = client.post(base + '/knowledge/publish', headers=source, json=payload)
    assert publication.status_code == 200
    assert client.post(base + '/knowledge/publish', headers=source, json=payload).json()['version'] == 1
    assert client.get(target + '/knowledge/shared', headers=reader).json()[0]['body'].startswith('Canary v1')
    assert client.get(base + '/memories/' + memory['id'], headers=reader).status_code == 404
    assert client.get('/api/v1/projects/private/knowledge/shared', headers=private).json() == []
    assert client.post(target + '/knowledge/publish', headers=reader, json=payload).status_code == 403
    first = client.post(target + '/knowledge/changes', headers=reader, json={}).json()
    replay = client.post(target + '/knowledge/changes', headers=reader, json={}).json()
    assert first == replay and len(first['items']) == 1
    assert client.post(target + '/knowledge/changes', headers=reader, json={'acknowledge':True,'after':first['next_cursor']}).json()['items'] == []
    assert client.post(target + '/knowledge/changes', headers=reader, json={'acknowledge':True,'after':999999}).status_code == 422
    assert client.post(target + '/knowledge/changes', headers=reader, json={}).json()['items'] == []
    replaced = client.post(base + '/memories/' + memory['id'] + '/supersede', headers=source, json={
        'kind':'procedure','title':'API deployment','body':'Canary v2. Verify readiness before switching. Roll back to v1.',
        'status':'confirmed','source_ref':'repo:docs/runbook-v2.md','expected_version':memory['version'],'reason':'New release',
    })
    assert replaced.status_code == 201
    assert client.get(target + '/knowledge/shared', headers=reader).json() == []  # Old text fails closed immediately.
    stale = client.get(base + '/knowledge/shared?outgoing=true', headers=source).json()[0]
    assert stale['status'] == 'stale'
    assert client.post(base + '/knowledge/publish', headers=source, json={
        'memory_id':replaced.json()['id'],'rule_id':rule['id'],'expected_version':stale['version'],
    }).status_code == 200
    assert client.get(target + '/knowledge/shared', headers=reader).json()[0]['body'].startswith('Canary v2')
    # Author credential disappears; the published projection remains readable.
    assert client.delete('/api/v1/auth/tokens/' + source_id, headers=owner).status_code == 204
    assert client.get(target + '/knowledge/shared', headers=reader).status_code == 200
    events = client.post(target + '/knowledge/changes', headers=reader, json={}).json()['items']
    assert [e['reason'] for e in events] == ['stale','active']
    assert client.post(base + '/publication-rules', headers=owner, json={'target_project':'development','title':'Development','enabled':False}).status_code == 200
    assert client.get(target + '/knowledge/shared', headers=reader).json() == []
    assert client.delete('/api/v1/auth/tokens/' + reader_id, headers=owner).status_code == 204
    assert client.get(target + '/knowledge/shared', headers=reader).status_code == 401


def test_unverified_and_expired_publication_access_denied(client, admin):
    _, owner = admin
    writer, _ = issue(client, owner, 'default', 'agent:writer')
    reader, token_id = issue(client, owner, 'default', 'agent:reader', ['memory:read'])
    note = client.post('/api/v1/projects/default/memories', headers=writer, json={
        'kind':'note','title':'Unverified','body':'Not yet verified','subject_key':'example.note','status':'unverified',
    }).json()
    rule = client.post('/api/v1/projects/default/publication-rules', headers=owner, json={'target_project':'default','title':'Current project'}).json()[0]
    assert client.post('/api/v1/projects/default/knowledge/publish', headers=writer, json={'memory_id':note['id'],'rule_id':rule['id']}).status_code == 422
    with client.app.state.store.db.connect() as conn:
        conn.execute('UPDATE api_tokens SET expires_at=? WHERE id=?', ('2000-01-01T00:00:00Z',token_id))
    assert client.get('/api/v1/projects/default/knowledge/shared', headers=reader).status_code == 401


def test_remote_identity_and_safe_discovery(client, admin):
    import pytest
    _, owner = admin
    assert normalize_remote('git@Example.com:Team/App.git') == normalize_remote('https://example.com/Team/App')
    assert normalize_remote('https://example.com/Team/Fork') != normalize_remote('https://example.com/Team/App')
    for unsafe in ('https://token@example.com/a/b','https://example.com/a?token=secret','/tmp/repo','ssh://user:password@example.com/a'):
        with pytest.raises(ValueError): normalize_remote(unsafe)
    assert client.post('/api/v1/projects/default/repository-bindings', headers=owner, json={'remote_locator':'https://example.com/Team/App','root_alias':'app'}).status_code == 201
    org = client.get('/api/v1/organizations', headers=owner).json()[0]['id']
    resolved = client.post(f'/api/v1/organizations/{org}/repository-resolve', headers=owner, json={'remote_locator':'git@example.com:Team/App.git','root_alias':'different'})
    assert resolved.status_code == 200 and resolved.json()['status'] == 'resolved'
    value = client.app.state.store.resolve_repository(client.app.state.store.first_user()['id'], org, 'git@example.com:Team/App.git', 'different')
    assert value['status'] == 'resolved'
    value = client.app.state.store.resolve_repository(client.app.state.store.first_user()['id'], org, 'https://example.com/Team/Fork', 'app')
    assert value['status'] == 'not_found'


def test_context_budget_with_long_attachments_and_policy(client, admin):
    _, owner = admin
    task = client.post('/api/v1/projects/default/tasks', headers=owner, json={
        'title':'Resume deployment','status':'in_progress','acceptance_criteria':['x'*1000]*12,
        'next_step':'Verify current requirements',
    }).json()
    packet = client.post('/api/v1/projects/default/context-packet', headers=owner, json={'focus_task':task['key'],'max_chars':4000}).json()
    assert len(json.dumps(packet,ensure_ascii=False)) <= 4000
    assert packet['active_work']['focus']['key'] == task['key']
    assert packet['context_complete'] is False and 'task_workflow_get' in packet['required_reads']


def test_handoff_terminal_expiry_and_target_task(client, admin):
    _, owner = admin
    client.post('/api/v1/projects', headers=owner, json={'slug':'target','name':'Target'})
    sender, _ = issue(client, owner, 'default', 'agent:sender')
    recipient, _ = issue(client, owner, 'target', 'agent:recipient')
    task = client.post('/api/v1/projects/target/tasks', headers=recipient, json={'title':'Review deployment'}).json()
    envelope = {
        'target_project':'target','to_agent_ref':'agent:recipient','subject':'Review','expected_output':'Risks',
        'idempotency_key':'handoff-review-001',
    }
    handoff = client.post('/api/v1/projects/default/workspace/handoffs', headers=sender, json=envelope).json()
    assert client.post('/api/v1/projects/default/workspace/handoffs',headers=sender,json=envelope).json()['id'] == handoff['id']
    route = '/api/v1/projects/target/workspace/handoffs/' + handoff['id'] + '/transition'
    assert client.post(route, headers=recipient, json={'action':'acknowledge','target_task':task['key'],'expected_version':1}).json()['target_task_id'] == task['id']
    assert client.post(route, headers=recipient, json={'action':'complete','response':'Checked canary','expected_version':2}).status_code == 200
    assert client.post(route, headers=recipient, json={'action':'acknowledge','expected_version':3}).status_code == 409
    expired = client.post('/api/v1/projects/default/workspace/handoffs',headers=sender,
                         json={**envelope,'idempotency_key':'handoff-expired-002','expires_at':'2000-01-01T00:00:00Z'}).json()
    assert client.post('/api/v1/projects/target/workspace/handoffs/'+expired['id']+'/transition',headers=recipient,
                       json={'action':'acknowledge','expected_version':1}).status_code == 409


def test_pairing_choices_identity_and_exact_device(client):
    registered = client.post('/api/v1/auth/register', json={'username':'resolver-owner','password':'long fixture password',
        'display_name':'Owner','organization_name':'Workspace','project_name':'Personal'}).json()
    headers = {'X-CSRF-Token':registered['csrf_token']}
    target = client.post('/api/v1/projects',headers=headers,json={'slug':'team','name':'Team'}).json()
    remote = 'https://example.com/team/repo.git'
    for project in ('default','team'):
        assert client.post(f'/api/v1/projects/{project}/repository-bindings',headers=headers,
                           json={'remote_locator':remote,'root_alias':'repo'}).status_code == 201
    def pair():
        response = client.post('/api/v1/auth/device-pairings',headers=headers,json={'project':'default','name':'My agent',
            'harness':'codex','subject_ref':'agent:stable','scopes':['memory:read'],'auto_discover':True})
        assert response.status_code == 201
        return response.json()
    issued = pair()
    payload = {'code':issued['code'],'repository_name':'new-clone','repository_remote':'git@example.com:team/repo.git'}
    before = len(client.get('/api/v1/projects',headers=headers).json())
    choice = client.post('/api/v1/auth/device-pairings/exchange',json=payload).json()
    assert choice['selection_required'] and choice['reason'] == 'ambiguous' and len(choice['candidates']) == 2
    assert len(client.get('/api/v1/projects',headers=headers).json()) == before
    device = client.post('/api/v1/auth/device-pairings/exchange',json={**payload,'selected_project':target['id']})
    assert device.status_code == 200 and device.json()['project_id'] == target['id']
    devices = client.get('/api/v1/projects/team/devices',headers=headers).json()
    assert devices[0]['pairing_id'] == issued['id'] and devices[0]['subject_ref'] == 'agent:stable'
    second = pair()
    unknown = client.post('/api/v1/auth/device-pairings/exchange',json={'code':second['code'],'repository_name':'non-git'}).json()
    assert unknown['project_slug'] == 'non-git' and 'selection_required' not in unknown
    assert len(client.get('/api/v1/projects',headers=headers).json()) == before + 1
    second = pair()
    with client.app.state.store.db.connect() as conn:
        conn.execute('UPDATE web_sessions SET revoked_at=? WHERE user_id=?',('2026-01-01T00:00:00Z',registered['user_id']))
    assert client.post('/api/v1/auth/device-pairings/exchange',json={'code':second['code'],'repository_name':'non-git'}).status_code == 422


def test_shared_mcp_scope_and_query_validation(client, admin):
    _, owner = admin
    read, _ = issue(client,owner,'default','agent:read',['memory:read'])
    no_read, _ = issue(client,owner,'default','agent:task',['tasks:read'])
    def call(headers, name, arguments):
        return client.post('/mcp',headers=headers,json={'jsonrpc':'2.0','id':1,'method':'tools/call',
                                                      'params':{'name':name,'arguments':arguments}}).json()
    assert not call(read,'knowledge_shared_get',{})['result'].get('isError', False)
    assert 'error' in call(no_read,'knowledge_shared_get',{}) or call(no_read,'knowledge_shared_get',{}).get('result',{}).get('isError')
    assert client.get('/api/v1/projects/default/knowledge/shared?limit=1000',headers=read).status_code == 422


def test_workspace_policy_overflow_requires_paged_reads(client, admin):
    _, owner = admin
    agent, _ = issue(client,owner,'default','agent:policy')
    org = client.get('/api/v1/organizations',headers=owner).json()[0]['id']
    for index in range(21):
        value = client.post(f'/api/v1/organizations/{org}/workspace-policies',headers=owner,
            json={'policy_key':f'policy.{index:02}','title':f'Policy {index}','body':'Mandatory constraint','priority':1})
        assert value.status_code == 201
    packet = client.post('/api/v1/projects/default/context-packet',headers=agent,json={'max_chars':4000}).json()
    assert packet['context_complete'] is False
    first = client.get('/api/v1/projects/default/workspace/context?limit=20',headers=agent).json()
    assert first['policies_complete'] is False and first['policies_next_offset'] == 20
    second = client.get('/api/v1/projects/default/workspace/context?limit=20&policies_offset=20',headers=agent).json()
    assert len(second['policies']) == 1 and second['policies_next_offset'] is None
