"""Run unchanged against SQLite and the restricted PostgreSQL role."""


def owner(client):
    response = client.post('/api/v1/auth/register', json={
        'username': 'one-command-owner', 'password': 'long fixture password',
        'display_name': 'Owner', 'organization_name': 'Workspace', 'project_name': 'My project',
    })
    assert response.status_code == 201
    return response.json(), {'X-CSRF-Token': response.json()['csrf_token']}


def pairing(client, headers):
    response = client.post('/api/v1/auth/device-pairings', headers=headers, json={
        'project': 'default', 'name': 'One command agent', 'harness': 'codex',
        'subject_ref': 'agent:one-command', 'scopes': ['memory:read'], 'auto_discover': True,
    })
    assert response.status_code == 201
    return response.json()['code']


def exchange(client, code, **hints):
    return client.post('/api/v1/auth/device-pairings/exchange', json={
        'code': code, 'repository_name': 'same-folder', **hints,
    })


def test_new_private_project_and_known_clone(client, admin):
    registered, headers = owner(client)
    member = client.post(f"/api/v1/organizations/{registered['organization_id']}/users", headers=headers,
                         json={'name': 'Anchor collaborator', 'role': 'member'}).json()
    assert client.post('/api/v1/projects/default/grants', headers=headers,
                       json={'user_id': member['id'], 'role': 'editor'}).status_code == 201
    remote = 'https://example.test/company/repository.git'
    code = pairing(client, headers)
    result = exchange(client, code, repository_remote=remote)
    assert result.status_code == 200
    device = result.json()
    assert device['project_id'] != registered['project_id']
    assert device['project_slug'] == 'same-folder'
    assert exchange(client, code, repository_remote=remote).status_code == 422
    grants = client.get(f"/api/v1/projects/{device['project_id']}/grants", headers=headers).json()
    assert len(grants) == 1 and grants[0]['user_id'] == registered['user_id']
    another = exchange(client, pairing(client, headers), repository_name='renamed-clone',
                       repository_remote='git@example.test:company/repository.git')
    assert another.status_code == 200 and another.json()['project_id'] == device['project_id']
    projects = client.get('/api/v1/projects', headers=headers).json()
    assert len(projects) == 2
    assert any(p['slug'] == 'default' and p['name'] == 'My project' for p in projects)
    access = {'Authorization': 'Bearer ' + device['access_token']}
    assert [p['id'] for p in client.get('/api/v1/projects', headers=access).json()] == [device['project_id']]
    assert client.get('/api/v1/projects/default/tasks', headers=access).status_code in (403, 404)


def test_same_folder_name_never_merges_projects(client, admin):
    _, headers = owner(client)
    devices = []
    for hints in ({}, {}, {'repository_remote': 'https://example.test/other/repo.git'}):
        response = exchange(client, pairing(client, headers), **hints)
        assert response.status_code == 200
        devices.append(response.json())
    assert len({d['project_id'] for d in devices}) == 3
    assert [d['project_slug'] for d in devices] == ['same-folder', 'same-folder-2', 'same-folder-3']


def test_ambiguity_requires_choice_without_consuming_code(client, admin):
    registered, headers = owner(client)
    target = client.post('/api/v1/projects', headers=headers, json={'slug': 'second', 'name': 'Second'}).json()
    remote = 'https://example.test/shared/repo.git'
    for project in (registered['project_id'], target['id']):
        assert client.post(f'/api/v1/projects/{project}/repository-bindings', headers=headers,
                           json={'remote_locator': remote, 'root_alias': 'repo'}).status_code == 201
    code = pairing(client, headers)
    response = exchange(client, code, repository_remote=remote).json()
    assert response['selection_required'] and response['reason'] == 'ambiguous'
    assert {p['id'] for p in response['candidates']} == {registered['project_id'], target['id']}
    assert exchange(client, code, repository_remote=remote, selected_project=admin[0]['project_id']).status_code == 422
    selected = exchange(client, code, repository_remote=remote, selected_project=target['id'])
    assert selected.status_code == 200 and selected.json()['project_id'] == target['id']
    created = exchange(client, pairing(client, headers), repository_remote=remote, create_project=True)
    assert created.status_code == 200 and created.json()['project_id'] not in {registered['project_id'], target['id']}


def test_revoked_session_cannot_automatically_provision(client, admin):
    registered, headers = owner(client)
    code = pairing(client, headers)
    with client.app.state.store.db.connect() as conn:
        conn.execute('UPDATE web_sessions SET revoked_at=? WHERE user_id=?',
                     ('2026-01-01T00:00:00Z', registered['user_id']))
    assert exchange(client, code).status_code == 422


def test_concurrent_new_clones_resolve_one_project(client, admin):
    from concurrent.futures import ThreadPoolExecutor
    _, headers = owner(client)
    codes = [pairing(client, headers) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda code: exchange(client, code,
                              repository_remote='https://example.test/concurrent/repo.git'), codes))
    assert [r.status_code for r in responses] == [200, 200]
    assert responses[0].json()['project_id'] == responses[1].json()['project_id']
    assert len(client.get('/api/v1/projects', headers=headers).json()) == 2
