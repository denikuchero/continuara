from fastapi.testclient import TestClient


def test_project_ids_disambiguate_shared_slugs_and_preserve_bound_aliases(client, admin):
    alice = client.post('/api/v1/auth/register', json={
        'username': 'id-alice', 'password': 'long fixture password', 'display_name': 'Alice',
        'organization_name': 'Alice workspace', 'project_name': 'Alice project',
    }).json()
    alice_headers = {'X-CSRF-Token': alice['csrf_token']}
    invite = client.post(f"/api/v1/organizations/{alice['organization_id']}/invites",
                         headers=alice_headers, json={'role': 'member'}).json()
    with TestClient(client.app) as bob_client:
        bob = bob_client.post('/api/v1/auth/register', json={
            'username': 'id-bob', 'password': 'long fixture password', 'display_name': 'Bob',
            'organization_name': 'Bob workspace', 'project_name': 'Bob project',
        }).json()
        bob_headers = {'X-CSRF-Token': bob['csrf_token']}
        assert bob_client.post('/api/v1/invites/accept', headers=bob_headers,
                               json={'code': invite['code']}).status_code == 200
        assert client.post(f"/api/v1/projects/{alice['project_id']}/grants", headers=alice_headers,
                           json={'user_id': bob['user_id'], 'role': 'editor'}).status_code == 201
        assert bob_client.get('/api/v1/projects/default/tasks', headers=bob_headers).status_code == 409
        for project in (alice['project_id'], bob['project_id']):
            assert bob_client.get(f'/api/v1/projects/{project}/tasks', headers=bob_headers).status_code == 200
        assert client.get('/api/v1/projects/default/tasks', headers=alice_headers).status_code == 200
        assert client.get(f"/api/v1/projects/{bob['project_id']}/tasks", headers=alice_headers).status_code == 404
        issued = bob_client.post('/api/v1/auth/tokens', headers=bob_headers, json={
            'project': bob['project_id'], 'name': 'Bound Bob', 'scopes': ['tasks:read'],
        }).json()
        agent = {'Authorization': 'Bearer ' + issued['token']}
        assert bob_client.get('/api/v1/projects/default/tasks', headers=agent).status_code == 200
        assert bob_client.get(f"/api/v1/projects/{alice['project_id']}/tasks", headers=agent).status_code == 404
        result = bob_client.post('/mcp', headers=agent, json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'task_list', 'arguments': {'project': 'default'}},
        }).json()
        assert 'error' not in result and not result['result'].get('isError')

