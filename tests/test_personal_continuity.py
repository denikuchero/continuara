"""Personal continuation contracts; fixtures contain no owner-project content."""
import json


BASE = '/api/v1/projects/default'


def issue(client, headers, scopes, name='fixture'):
    response = client.post('/api/v1/auth/tokens', headers=headers, json={
        'name': name, 'project': 'default', 'scopes': scopes,
    })
    assert response.status_code == 201, response.text
    value = response.json()
    return value, {'Authorization': 'Bearer ' + value['token']}


def rpc(client, headers, name, args=None):
    return client.post('/mcp', headers=headers, json={
        'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
        'params': {'name': name, 'arguments': args or {}},
    })


def test_release_requires_owner_confirmation_and_preserves_resume(client, admin):
    _, headers = admin
    _, writer = issue(client, headers, ['tasks:read', 'tasks:write', 'memory:read'])
    task = client.post(BASE + '/tasks', headers=writer, json={'title': 'Interrupted maintenance'}).json()
    run = client.post(BASE + '/runs', headers=writer, json={'task': task['key'], 'harness': 'fixture'}).json()
    checkpoint = {'run_id': run['id'], 'task': task['key'], 'sequence': 1,
                  'current_goal': 'Verify restart', 'current_work': 'Step one verified', 'next_action': 'Check step two'}
    saved = client.post(BASE + '/checkpoints', headers=writer, json=checkpoint)
    assert saved.status_code == 201, saved.text
    before = client.get(BASE + '/tasks/' + task['key'], headers=headers).json()
    release_path = BASE + '/runs/' + run['id'] + '/release'
    body = {'task': task['key'], 'expected_heartbeat_at': run['heartbeat_at'],
            'confirm_stopped': True, 'reason': 'Fixture worker has stopped.'}
    assert client.post(release_path, headers=writer, json=body).status_code == 403
    assert client.post(release_path, headers=headers, json={**body, 'confirm_stopped': False}).status_code == 422
    # A newer heartbeat requires a fresh human confirmation, not blind retry.
    heartbeat = client.post(BASE + '/runs/' + run['id'] + '/heartbeat', headers=writer, json={}).json()
    assert client.post(release_path, headers=headers, json=body).status_code == 409
    body['expected_heartbeat_at'] = heartbeat['heartbeat_at']
    result = client.post(release_path, headers=headers, json=body)
    assert result.status_code == 200, result.text
    assert result.json()['release_reason'] == 'owner_released'
    assert result.json()['principal_id'] == run['principal_id']
    assert client.post(release_path, headers=headers, json=body).status_code == 409
    assert client.post(BASE + '/checkpoints', headers=writer, json={**checkpoint, 'sequence': 2}).status_code == 409
    assert client.post(BASE + '/runs/' + run['id'] + '/heartbeat', headers=writer, json={}).status_code == 409
    after = client.get(BASE + '/tasks/' + task['key'], headers=headers).json()
    assert after['version'] == before['version']
    assert after['status'] == 'in_progress'
    assert after['progress_summary'] == 'Step one verified'
    # Fresh credential/session can resume from the old immutable checkpoint.
    _, fresh = issue(client, headers, ['tasks:read', 'tasks:write', 'memory:read'], 'fresh')
    next_run = client.post(BASE + '/runs', headers=fresh, json={'task': task['key'], 'harness': 'fresh'})
    assert next_run.status_code == 201, next_run.text
    packet = client.post(BASE + '/context-packet', headers=fresh, json={'focus_task': task['key'], 'max_chars': 4000}).json()
    assert packet['latest_checkpoint']['id'] == saved.json()['id']
    assert packet['selection']['mode'] == 'explicit'
    assert len(json.dumps(packet, ensure_ascii=False)) <= 4000


def test_review_is_advisory_bounded_and_ambiguous(client, admin):
    _, headers = admin
    tasks = [client.post(BASE + '/tasks', headers=headers, json={'title': 'Candidate ' + str(i), 'status': 'in_progress'}).json() for i in range(2)]
    guide = client.post(BASE + '/documentation', headers=headers, json={'kind': 'page', 'title': 'Orientation', 'content': 'Verify current task.'}).json()
    store = client.app.state.store
    with store.db.principal_context(store.authenticate(headers['Authorization'][7:])), store.db.connect() as conn:
        conn.execute("UPDATE document_nodes SET updated_at='2000-01-01T00:00:00Z' WHERE id=?", (guide['id'],))
    response = client.get(BASE + '/continuity-review?limit=1', headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['advisory_only'] and result['age_is_not_proof_of_obsolescence']
    assert len(result['warnings']) == 2  # One task AND one guide, no starvation.
    assert result['selection']['requires_choice'] is True
    for task in tasks:
        current = client.get(BASE + '/tasks/' + task['key'], headers=headers).json()
        assert current['version'] == task['version'] and current['status'] == 'in_progress'
    packet = client.post(BASE + '/context-packet', headers=headers, json={'max_chars': 4000}).json()
    assert packet['selection']['requires_choice'] is True
    assert len(packet['selection']['candidates']) == 2
    assert len(json.dumps(packet, ensure_ascii=False)) <= 4000
    _, reader = issue(client, headers, ['memory:read'])
    assert client.get(BASE + '/continuity-review', headers=reader).status_code == 403
    assert 'error' in rpc(client, reader, 'continuity_review').json()
    assert client.get(BASE + '/continuity-review?limit=21', headers=headers).status_code == 422


def test_review_and_sources_respect_project_token_lifecycle(client, admin):
    _, headers = admin
    token, reader = issue(client, headers, ['memory:read', 'tasks:read'])
    client.post('/api/v1/projects', headers=headers, json={'slug': 'other', 'name': 'Private other'})
    source = client.post(BASE + '/resources', headers=headers, json={
        'title': 'Source', 'locator': 'repo:README.md', 'l0_abstract': 'Canonical orientation',
    }).json()
    assert client.get(BASE + '/continuity-review', headers=reader).status_code == 200
    assert rpc(client, reader, 'continuity_review').json()['result']['structuredContent']['advisory_only']
    target = client.get(BASE + '/resources/' + source['id'] + '/access-target', headers=reader)
    assert target.status_code == 200, target.text
    assert target.json()['status'] == 'requires_local_connector'
    assert rpc(client, reader, 'resource_access_check', {'resource_id': source['id']}).json()['result']['structuredContent'] == target.json()
    for path in ('/continuity-review', '/resources/' + source['id'] + '/access-target'):
        assert client.get('/api/v1/projects/other' + path, headers=reader).status_code == 404
        assert client.get('/api/v1/projects/other' + path, headers=headers).status_code in (200, 404)
    assert client.get('/api/v1/projects/other/resources/' + source['id'] + '/access-target', headers=headers).status_code == 404
    assert 'error' in rpc(client, reader, 'resource_access_check', {'project': 'other', 'resource_id': source['id']}).json()
    # Expiry is forced only in the disposable test DB, never production.
    store = client.app.state.store
    with store.db.principal_context(store.authenticate(headers['Authorization'][7:])), store.db.connect() as conn:
        conn.execute("UPDATE api_tokens SET expires_at='2000-01-01T00:00:00Z' WHERE id=?", (token['id'],))
    assert client.get(BASE + '/continuity-review', headers=reader).status_code == 401
    assert rpc(client, reader, 'resource_access_check', {'resource_id': source['id']}).status_code == 401
    revoked, revoked_headers = issue(client, headers, ['memory:read', 'tasks:read'], 'revoke')
    assert client.delete('/api/v1/auth/tokens/' + revoked['id'], headers=headers).status_code == 204
    assert client.get(BASE + '/resources/' + source['id'] + '/access-target', headers=revoked_headers).status_code == 401


def test_release_exact_project_and_task_boundary(client, admin):
    _, headers = admin
    first = client.post(BASE + '/tasks', headers=headers, json={'title': 'First'}).json()
    second = client.post(BASE + '/tasks', headers=headers, json={'title': 'Second'}).json()
    run = client.post(BASE + '/runs', headers=headers, json={'task': first['key'], 'harness': 'fixture'}).json()
    body = {'task': first['key'], 'expected_heartbeat_at': run['heartbeat_at'], 'confirm_stopped': True, 'reason': 'Stopped test worker'}
    path = '/runs/' + run['id'] + '/release'
    assert client.post(BASE + path, headers=headers, json={**body, 'task': second['key']}).status_code == 404
    client.post('/api/v1/projects', headers=headers, json={'slug': 'other', 'name': 'Other'})
    client.post('/api/v1/projects/other/tasks', headers=headers, json={'title': 'Same key, different project'})
    assert client.post('/api/v1/projects/other' + path, headers=headers, json=body).status_code == 404
    assert client.post(BASE + '/runs', headers=headers, json={'task': first['key'], 'harness': 'duplicate'}).status_code == 409
    assert client.post(BASE + path, json=body).status_code == 401


def test_human_owner_release_and_viewer_denial(client, admin):
    from fastapi.testclient import TestClient
    # A real browser session, not an operator token, controls its own project.
    with TestClient(client.app) as owner_client, TestClient(client.app) as viewer_client:
        def register(session, name):
            response = session.post('/api/v1/auth/register', json={
                'username': name, 'password': 'correct horse battery staple', 'display_name': name,
                'organization_name': name + ' org', 'project_name': name + ' project',
            })
            assert response.status_code == 201, response.text
            return response.json()
        owner = register(owner_client, 'continuity-owner')
        viewer = register(viewer_client, 'continuity-viewer')
        csrf = {'X-CSRF-Token': owner['csrf_token']}
        viewer_csrf = {'X-CSRF-Token': viewer['csrf_token']}
        base = '/api/v1/projects/' + owner['project_id']
        task = owner_client.post(base + '/tasks', headers=csrf, json={'title': 'Owned work'}).json()
        run = owner_client.post(base + '/runs', headers=csrf, json={'task': task['key'], 'harness': 'fixture'}).json()
        body = {'task': task['key'], 'expected_heartbeat_at': run['heartbeat_at'], 'confirm_stopped': True, 'reason': 'Stopped fixture worker'}
        path = base + '/runs/' + run['id'] + '/release'
        assert viewer_client.post(path, headers=viewer_csrf, json=body).status_code == 404
        invite = owner_client.post('/api/v1/organizations/' + owner['organization_id'] + '/invites', headers=csrf, json={'role': 'member'}).json()
        assert viewer_client.post('/api/v1/invites/accept', headers=viewer_csrf, json={'code': invite['code']}).status_code == 200
        assert owner_client.post(base + '/grants', headers=csrf, json={'user_id': viewer['user_id'], 'role': 'viewer'}).status_code == 201
        assert viewer_client.get(base + '/continuity-review').status_code == 200
        assert viewer_client.post(path, headers=viewer_csrf, json=body).status_code == 404
        assert owner_client.post(path, json=body).status_code == 403  # CSRF mandatory.
        assert owner_client.post(path, headers=csrf, json=body).status_code == 200
        # Global operator recovery is explicit UUID-only; browser owners and
        # ordinary agent tokens never gain that administrative surface.
        second = owner_client.post(base + '/runs', headers=csrf, json={'task': task['key'], 'harness': 'second-fixture'}).json()
        operator_path = '/api/v1/admin/projects/' + owner['project_id'] + '/runs/' + second['id'] + '/release'
        second_body = {**body, 'expected_heartbeat_at': second['heartbeat_at']}
        assert owner_client.post(operator_path, headers=csrf, json=second_body).status_code == 403
        assert viewer_client.post(operator_path, headers=viewer_csrf, json=second_body).status_code == 403
        _, operator = admin
        assert client.post('/api/v1/admin/projects/default/runs/' + second['id'] + '/release', headers=operator, json=second_body).status_code == 422
        result = client.post(operator_path, headers=operator, json=second_body)
        assert result.status_code == 200, result.text
        assert result.json()['principal_id'] == second['principal_id']


def test_closed_history_cannot_hide_current_work(client, admin):
    import uuid
    _, headers = admin
    current = client.post(BASE + '/tasks', headers=headers, json={'title': 'Current work', 'status': 'in_progress'}).json()
    store = client.app.state.store
    principal = store.authenticate(headers['Authorization'][7:])
    with store.db.principal_context(principal), store.db.connect() as conn:
        for index in range(205):
            conn.execute('INSERT INTO tasks(id,project_id,task_number,title,status,created_by) VALUES(?,?,?,?,?,?)',
                         (str(uuid.uuid4()), current['project_id'], index + 2, 'Closed fixture', 'done', principal['user_id']))
    packet = client.post(BASE + '/context-packet', headers=headers, json={'max_chars': 4000}).json()
    assert packet['active_work']['focus']['id'] == current['id']
    assert packet['selection']['requires_choice'] is False


def test_heartbeat_release_race_has_one_winner(client, admin):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    _, headers = admin
    task = client.post(BASE + '/tasks', headers=headers, json={'title': 'Concurrent lease'}).json()
    run = client.post(BASE + '/runs', headers=headers, json={'task': task['key'], 'harness': 'fixture'}).json()
    path = BASE + '/runs/' + run['id']
    barrier = Barrier(2)
    def heartbeat():
        barrier.wait(timeout=10)
        return client.post(path + '/heartbeat', headers=headers, json={}).status_code
    def release():
        barrier.wait(timeout=10)
        return client.post(path + '/release', headers=headers, json={
            'task': task['key'], 'expected_heartbeat_at': run['heartbeat_at'],
            'confirm_stopped': True, 'reason': 'Stopped concurrent fixture',
        }).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(heartbeat), pool.submit(release)
        assert sorted((first.result(timeout=15), second.result(timeout=15))) == [200, 409]
