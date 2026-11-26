"""Sanitized shapes from the owner's multi-project audit; no customer text."""
import json


def packet(client, headers, **body):
    response = client.post('/api/v1/projects/default/context-packet', headers=headers, json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert len(json.dumps(result, ensure_ascii=False)) <= result['budget']['max_chars']
    return result


def test_empty_query_discovers_existing_guide_without_instructions(client, admin):
    _, headers = admin
    guide = client.post('/api/v1/projects/default/documentation', headers=headers, json={
        'kind': 'page', 'title': 'Project orientation',
        'content': 'Use the private archive. Payment activation still needs verification.',
    })
    assert guide.status_code == 201, guide.text
    result = packet(client, headers, max_chars=4000)
    assert result['instructions'] == ''
    assert result['relevant_documents'][0]['id'] == guide.json()['id']
    assert any(r['source_type'] == 'document' for r in result['retrieval_reasons'])


def test_truncated_task_requires_full_workflow_even_without_project_instructions(client, admin):
    _, headers = admin
    task = client.post('/api/v1/projects/default/tasks', headers=headers, json={
        'title': 'Resume approved maintenance', 'status': 'in_progress',
        'next_step': 'Inspect only. ' * 60 + 'Do not deploy until separate approval.',
    }).json()
    result = packet(client, headers, focus_task=task['key'], max_chars=12000)
    assert result['context_complete'] is False
    assert 'task_workflow_get' in result['required_reads']


def test_unmatched_query_does_not_present_unrelated_resources(client, admin):
    _, headers = admin
    response = client.post('/api/v1/projects/default/resources', headers=headers, json={
        'title': 'Unrelated past release', 'locator': 'repo:old-release.md',
        'l0_abstract': 'Historical release evidence',
    })
    assert response.status_code == 201
    result = packet(client, headers, query='nonexistentzxqsubject', max_chars=12000)
    assert result['relevant_resources'] == []


def test_guide_truncation_requires_document_read_and_never_crosses_project(client, admin):
    _, headers = admin
    client.post('/api/v1/projects', headers=headers, json={'slug': 'other', 'name': 'Other'})
    client.post('/api/v1/projects/other/documentation', headers=headers, json={
        'kind': 'page', 'title': 'Other boundary', 'content': 'Never expose this marker.',
    })
    guide = client.post('/api/v1/projects/default/documentation', headers=headers, json={
        'kind': 'page', 'title': 'Long orientation', 'content': 'Context. ' * 200,
    }).json()
    issued = client.post('/api/v1/auth/tokens', headers=headers, json={
        'name': 'Reader', 'project': 'default', 'scopes': ['memory:read', 'tasks:read'],
    }).json()
    bound = {'Authorization': 'Bearer ' + issued['token']}
    result = packet(client, bound, max_chars=4000)
    assert result['context_complete'] is False
    assert 'document_get' in result['required_reads']
    assert result['relevant_documents'][0]['id'] == guide['id']
    assert 'Other boundary' not in json.dumps(result)
    denied = client.post('/api/v1/projects/other/context-packet', headers=bound, json={})
    assert denied.status_code == 404


def test_legacy_startup_is_not_an_english_keyword_search(client, admin):
    _, headers = admin
    client.post('/api/v1/projects/default/tasks', headers=headers, json={
        'title': 'Old current work', 'status': 'ready', 'next_step': 'Inspect',
    })
    latest = client.post('/api/v1/projects/default/tasks', headers=headers, json={
        'title': 'Новая работа', 'status': 'ready', 'next_step': 'Проверить',
    }).json()
    result = packet(client, headers, max_chars=4000)
    assert result['active_work']['focus']['id'] == latest['id']
    assert 'query match' not in result['active_work']['focus_reason']


def test_mcp_startup_reads_guide_and_reports_truncation(client, admin):
    _, headers = admin
    guide = client.post('/api/v1/projects/default/documentation', headers=headers, json={
        'kind': 'page', 'title': 'Orientation', 'content': 'Bounded context. ' * 100,
    }).json()
    response = client.post('/mcp', headers=headers, json={
        'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
        'params': {'name': 'context_packet_get', 'arguments': {'max_chars': 4000}},
    })
    result = response.json()['result']['structuredContent']
    assert result['relevant_documents'][0]['id'] == guide['id']
    assert 'document_get' in result['required_reads']
    assert len(json.dumps(result, ensure_ascii=False)) <= 4000
