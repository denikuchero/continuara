"""A service/feature change updates durable docs without a documentation task."""
def rpc(client, headers, method, params=None):
    return client.post('/mcp', headers=headers, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}})

BASE = '/api/v1/projects/default'


def task_and_page(client, headers):
    task = client.post(BASE + '/tasks', headers=headers, json={'title': 'Deploy API', 'description': 'Verified service deployment', 'next_step': 'Verify public health'}).json()
    response = client.post(BASE + '/documentation', headers=headers, json={
        'kind': 'page', 'title': 'API production', 'content': 'API version 1 is deployed. [[Operations]]',
        'work_item': task['key'], 'properties': {'doc_section': 'deployment', 'doc_topic': 'deployment.api.production',
            'doc_environment': 'production', 'doc_state': 'verified', 'doc_source': 'repo:docs/deployment.md'},
    })
    assert response.status_code == 201, response.text
    return task, response.json()


def test_verified_change_updates_same_page_and_closeout_pins_revision(client, admin):
    _, h = admin
    task, page = task_and_page(client, h)
    updated = client.patch(BASE + '/documentation/' + page['id'], headers=h, json={
        'content': 'API version 2 is deployed. [[Operations]]', 'expected_version': page['version'],
        'properties': page['properties'], 'work_item': task['key'], 'change_reason': 'Verified release 2 health',
    })
    assert updated.status_code == 200, updated.text
    assert updated.json()['properties']['doc_state'] == 'verified'
    response = rpc(client, h, 'tools/call', {'name': 'work_item_closeout', 'arguments': {
        'task': task['key'], 'intent': 'Deploy API', 'result': 'Release 2 health verified',
        'documentation_review': {'status': 'updated', 'reason': 'Deployment page updated from observation',
            'pages': [{'node_id': page['id'], 'expected_version': 2}]},
    }}).json()
    assert 'error' not in response, response
    assert response['result']['structuredContent']['closeout']['documentation_review']['pages'][0]['version'] == 2
    history = client.get(BASE + '/documentation/' + page['id'] + '/revisions', headers=h).json()
    assert len(history) == 2
    assert 'version 1' in history[-1]['snapshot']['content']
    assert len(client.get(BASE + '/documentation', headers=h).json()['items']) == 1


def test_plain_edit_invalidates_verification_and_stale_closeout_is_atomic(client, admin):
    _, h = admin
    task, page = task_and_page(client, h)
    updated = client.patch(BASE + '/documentation/' + page['id'], headers=h, json={'content': 'Unverified change', 'expected_version': 1}).json()
    assert updated['properties']['doc_state'] == 'review'
    assert 'doc_verified_at' not in updated['properties']
    response = client.post(BASE + '/tasks/' + task['key'] + '/closeout', headers=h, json={
        'intent': 'Deploy', 'result': 'Done', 'documentation_review': {'status': 'updated', 'reason': 'Changed', 'pages': [{'node_id': page['id'], 'expected_version': 1}]},
    })
    assert response.status_code == 409
    assert client.get(BASE + '/tasks/' + task['key'], headers=h).json()['status'] != 'done'


def test_topics_sources_gaps_and_bounded_mcp(client, admin):
    _, h = admin
    _, page = task_and_page(client, h)
    duplicate = client.post(BASE + '/documentation', headers=h, json={'kind': 'page', 'title': 'Duplicate', 'properties': page['properties']})
    assert duplicate.status_code == 409
    unsafe = dict(page['properties'], doc_source='https://host.example/?token=secret')
    assert client.post(BASE + '/documentation', headers=h, json={'kind': 'page', 'title': 'Unsafe', 'properties': unsafe}).status_code == 422
    for i in range(12):
        assert client.post(BASE + '/documentation', headers=h, json={'kind': 'page', 'title': f'Usage {i}', 'content': 'Do not return body in overview'}).status_code == 201
    response = rpc(client, h, 'tools/call', {'name': 'documentation_maintenance_get', 'arguments': {'limit': 5}}).json()['result']['structuredContent']
    assert len(response['items']) == 5
    assert response['next_offset'] == 5
    assert response['total'] == 13
    assert all('content' not in p for p in response['items'])
    assert next(s for s in response['sections'] if s['key'] == 'operations')['page_count'] == 0


def test_documentation_is_project_bound_and_closeout_requires_read_scope(client, admin):
    _, h = admin
    task, page = task_and_page(client, h)
    client.post('/api/v1/projects', headers=h, json={'name': 'Other', 'slug': 'other'})
    def token(project, scopes):
        data = client.post('/api/v1/auth/tokens', headers=h, json={'name': 'agent', 'project': project, 'scopes': scopes}).json()
        return {'Authorization': 'Bearer ' + data['token']}, data
    bound, issued = token('other', ['memory:read'])
    assert client.get(BASE + '/documentation/maintenance', headers=bound).status_code in {403, 404}
    assert 'error' in rpc(client, bound, 'tools/call', {'name': 'documentation_maintenance_get', 'arguments': {'project': 'default'}}).json()
    writer, _ = token('default', ['tasks:write'])
    response = client.post(BASE + '/tasks/' + task['key'] + '/closeout', headers=writer, json={
        'intent': 'Deploy', 'result': 'Done', 'documentation_review': {'status': 'updated', 'reason': 'Changed', 'pages': [{'node_id': page['id'], 'expected_version': 1}]},
    })
    assert response.status_code == 403
    assert 'documentation_maintenance_get' not in {t['name'] for t in rpc(client, writer, 'tools/list').json()['result']['tools']}


def test_no_impact_is_explicit_without_fabricated_pages(client, admin):
    _, h = admin
    task = client.post(BASE + '/tasks', headers=h, json={'title': 'Read-only inspection'}).json()
    response = client.post(BASE + '/tasks/' + task['key'] + '/closeout', headers=h, json={'intent': 'Inspect', 'result': 'No change', 'documentation_review': {'status': 'none', 'reason': 'No project behavior or verified facts changed'}})
    assert response.status_code == 200, response.text
    assert client.get(BASE + '/documentation/maintenance', headers=h).json()['total'] == 0


def test_source_change_marks_page_for_review_and_preserves_history(client, admin):
    _, h = admin
    _, page = task_and_page(client, h)
    source = client.post(BASE + '/resources', headers=h, json={'title': 'Deployment evidence', 'locator': 'repo:docs/deployment.md', 'l0_abstract': 'Verified deployment', 'fingerprint': 'a' * 64}).json()
    response = client.patch(BASE + '/resources/' + source['id'], headers=h, json={'fingerprint': 'b' * 64, 'expected_version': source['version']})
    assert response.status_code == 200, response.text
    updated = client.get(BASE + '/documentation/' + page['id'], headers=h).json()
    assert updated['properties']['doc_state'] == 'review'
    assert updated['version'] == 2
    history = client.get(BASE + '/documentation/' + page['id'] + '/revisions', headers=h).json()
    assert history[-1]['snapshot']['properties']['doc_state'] == 'verified'
