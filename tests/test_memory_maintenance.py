import json
from datetime import datetime, timedelta, timezone

import pytest

BASE = '/api/v1/projects/default'


def save(client, headers, **fields):
    response = client.post(BASE+'/memories',headers=headers,json={'title':'Recall marker','body':'Verified deployment procedure','kind':'fact','status':'confirmed',**fields})
    assert response.status_code==201,response.text
    return response.json()


def recall(client, headers, query='marker'):
    if not query:
        response=client.post(BASE+'/context-packet',headers=headers,json={})
        assert response.status_code==200,response.text
        return {'memories':response.json()['relevant_knowledge']}
    response = client.post(BASE+'/context',headers=headers,json={'query':query})
    assert response.status_code==200,response.text
    return response.json()


def apply(client, headers, row, action, **fields):
    return client.post(BASE+'/memory-maintenance',headers=headers,json={
        'memory_id':row['id'],'expected_version':row['version'],'action':action,
        'reason':'Checked against repository evidence','evidence':'repo:docs/runbook.md',**fields})


@pytest.mark.parametrize('terminal',['archived','superseded'])
def test_historical_cannot_resurrect_via_unverified(client,admin,terminal):
    _,headers=admin
    row=save(client,headers,status=terminal)
    response=client.patch(BASE+'/memories/'+row['id'],headers=headers,json={'status':'unverified'})
    assert response.status_code==409
    assert apply(client,headers,row,'verify').status_code==409
    assert not recall(client,headers)['memories']


def test_governed_meaning_remains_immutable_during_review(client,admin):
    _,headers=admin
    row=save(client,headers,subject_key='deployment.storage')
    assert apply(client,headers,row,'review').status_code==200
    response=client.patch(BASE+'/memories/'+row['id'],headers=headers,json={'body':'Contradictory new fact'})
    assert response.status_code==409
    response=client.patch(BASE+'/memories/'+row['id'],headers=headers,json={'status':'confirmed'})
    assert response.status_code==409


def test_source_fragments_invalidate_only_same_document(client,admin):
    _,headers=admin
    source=client.post(BASE+'/resources',headers=headers,json={'title':'Source','locator':'repo:docs/source.md','l0_abstract':'Evidence','fingerprint':'a'*64}).json()
    exact=save(client,headers,source_ref='repo:docs/source.md')
    fragment=save(client,headers,source_ref='repo:docs/source.md#section')
    other=save(client,headers,source_ref='repo:docs/source.md.backup#section')
    changed=client.patch(BASE+'/resources/'+source['id'],headers=headers,json={'fingerprint':'b'*64,'expected_version':source['version']})
    assert changed.status_code==200,changed.text
    def get(row):return client.get(BASE+'/memories/'+row['id'],headers=headers).json()
    assert get(exact)['status']==get(fragment)['status']=='unverified'
    assert get(other)['status']=='confirmed'
    assert apply(client,headers,get(fragment),'verify',source_version=source['version']).status_code==409
    assert apply(client,headers,get(fragment),'verify',source_version=changed.json()['version']).status_code==200


def test_cold_stays_searchable_and_protected_stays_warm(client,admin):
    _,headers=admin
    cold=save(client,headers,context_tier='cold')
    protected=save(client,headers,protected=True,context_tier='cold')
    startup=recall(client,headers,'')['memories']
    assert cold['id'] not in {r['id'] for r in startup}
    assert protected['id'] in {r['id'] for r in startup}
    assert cold['id'] in {r['id'] for r in recall(client,headers)['memories']}
    assert apply(client,headers,protected,'archive').status_code==409


def test_age_decay_uses_application_not_semantic_edit_or_read(client,admin):
    _,headers=admin
    row=save(client,headers,cool_after_days=1)
    with client.app.state.store.db.connect() as conn:
        conn.execute("UPDATE memories SET created_at='2000-01-01T00:00:00Z' WHERE id=?",(row['id'],))
    assert not recall(client,headers,'')['memories']
    assert recall(client,headers)['memories']
    read=client.post(BASE+'/memories/read',headers=headers,json={'memory_id':row['id']}).json()
    assert read['eligibility']['context_tier']=='cold'
    assert not recall(client,headers,'')['memories']
    updated=apply(client,headers,row,'applied')
    assert updated.status_code==200,updated.text
    assert recall(client,headers,'')['memories']
    actual=client.get(BASE+'/memories/'+row['id'],headers=headers).json()
    assert actual['updated_at']==row['updated_at']
    assert actual['confidence']==row['confidence'] and actual['last_verified_at'] is None


@pytest.mark.parametrize('field',['valid_until','review_after'])
def test_expired_and_review_due_are_never_current(client,admin,field):
    _,headers=admin
    row=save(client,headers,**{field:'2000-01-01T00:00:00Z'})
    assert not recall(client,headers)['memories']
    packet=client.post(BASE+'/context-packet',headers=headers,json={'query':'marker'}).json()
    assert not packet['relevant_knowledge']
    queue=client.get(BASE+'/memory-maintenance',headers=headers).json()
    assert row['id'] in {r['id'] for r in queue['items']}
    assert apply(client,headers,row,'applied').status_code==409


def test_bounded_recall_and_version_pinned_read(client,admin):
    _,headers=admin
    row=save(client,headers,body='marker '+('large body '*4500))
    packet=recall(client,headers)
    assert len(json.dumps(packet,ensure_ascii=False,separators=(',',':')))<=12000
    assert packet['memories'][0]['truncated']
    assert 'memory_get' in packet['required_reads']
    piece=client.post(BASE+'/memories/read',headers=headers,json={'memory_id':row['id'],'limit':200}).json()
    assert len(piece['body'])==200 and piece['next_offset']==200
    updated=apply(client,headers,row,'cool')
    assert updated.status_code==200
    stale=client.post(BASE+'/memories/read',headers=headers,json={'memory_id':row['id'],'offset':200,'expected_version':row['version']})
    assert stale.status_code==409
    context=client.post(BASE+'/context-packet',headers=headers,json={'query':'marker','max_chars':4000}).json()
    assert context['budget']['actual_chars']<=4000
    if context['relevant_knowledge']:
        assert context['relevant_knowledge'][0]['truncated']
        assert not context['context_complete'] and 'memory_get' in context['required_reads']


def test_maintenance_version_guard_and_cursor(client,admin):
    _,headers=admin
    rows=[save(client,headers,status='unverified') for _ in range(3)]
    first=client.get(BASE+'/memory-maintenance?limit=1',headers=headers).json()
    assert first['next_cursor'] and first['scanned']==1
    second=client.get(BASE+'/memory-maintenance',headers=headers,params={'limit':1,'after':first['next_cursor']}).json()
    assert first['items'][0]['id']!=second['items'][0]['id']
    assert apply(client,headers,rows[0],'verify').status_code==200
    assert apply(client,headers,rows[0],'archive').status_code==409


def test_dependency_change_and_clock_expiry_invalidate_summaries(client,admin):
    _,headers=admin
    base=save(client,headers)
    summary=save(client,headers,title='Derived summary')
    second=save(client,headers,title='Second summary')
    for child,parent in ((summary,base),(second,summary)):
        edge=client.post(BASE+'/memory-edges',headers=headers,json={'from_memory_id':child['id'],'to_memory_id':parent['id'],'relation':'depends_on'})
        assert edge.status_code==201,edge.text
    with client.app.state.store.db.connect() as conn:
        conn.execute("UPDATE memories SET valid_until='2000-01-01T00:00:00Z' WHERE id=?",(base['id'],))
    assert not recall(client,headers,'summary')['memories']
    read=client.get(BASE+'/memories/'+second['id'],headers=headers).json()
    assert read['eligibility']['exclusion_reason']=='dependency_unverified'
    assert apply(client,headers,read,'verify').status_code==409
    assert apply(client,headers,base,'review').status_code==200
    assert client.get(BASE+'/memories/'+second['id'],headers=headers).json()['status']=='unverified'


def test_apply_retry_is_idempotent(client,admin):
    _,headers=admin
    row=save(client,headers)
    first=apply(client,headers,row,'applied',idempotency_key='verified-outcome-001')
    retry=apply(client,headers,row,'applied',idempotency_key='verified-outcome-001')
    assert first.status_code==retry.status_code==200
    assert first.json()==retry.json()
    current=client.get(BASE+'/memories/'+row['id'],headers=headers).json()
    assert current['applied_count']==1


def test_publication_uses_dependency_deadline_without_source_access(client,admin):
    _,headers=admin
    client.post('/api/v1/projects',headers=headers,json={'name':'Target','slug':'target'})
    source=save(client,headers,valid_until='2099-01-01T00:00:00Z')
    summary=save(client,headers,title='Published summary',subject_key='summary.test')
    edge=client.post(BASE+'/memory-edges',headers=headers,json={'from_memory_id':summary['id'],'to_memory_id':source['id'],'relation':'depends_on'})
    assert edge.status_code==201
    rule=client.post(BASE+'/publication-rules',headers=headers,json={'target_project':'target','title':'Test'}).json()[0]
    publication=client.post(BASE+'/knowledge/publish',headers=headers,json={'memory_id':summary['id'],'rule_id':rule['id']})
    assert publication.status_code==200,publication.text
    assert publication.json()['valid_until']=='2099-01-01T00:00:00Z'
    with client.app.state.store.db.connect() as conn:
        conn.execute("UPDATE shared_knowledge SET valid_until='2000-01-01T00:00:00Z' WHERE id=?",(publication.json()['id'],))
    token=client.post('/api/v1/auth/tokens',headers=headers,json={'name':'target','project':'target','scopes':['memory:read']}).json()
    restricted={'Authorization':'Bearer '+token['token']}
    assert client.get('/api/v1/projects/target/knowledge/shared',headers=restricted).json()==[]
    assert client.get(BASE+'/memories/'+source['id'],headers=restricted).status_code==404


@pytest.mark.parametrize('restriction',['read_only','expired','revoked','other_project'])
def test_maintenance_auth_boundaries(client,admin,restriction):
    _,headers=admin
    row=save(client,headers)
    project='default'
    if restriction=='other_project':
        r=client.post('/api/v1/projects',headers=headers,json={'name':'Other','slug':'other'})
        assert r.status_code==201,r.text
        project='other'
    token=client.post('/api/v1/auth/tokens',headers=headers,json={'name':'limited','project':project,'scopes':['memory:read'] if restriction=='read_only' else ['memory:read','memory:write']}).json()
    if restriction in ('expired','revoked'):
        with client.app.state.store.db.connect() as conn:
            field='expires_at' if restriction=='expired' else 'revoked_at'
            conn.execute(f"UPDATE api_tokens SET {field}='2000-01-01T00:00:00Z' WHERE id=?",(token['id'],))
    restricted={'Authorization':'Bearer '+token['token']}
    assert apply(client,restricted,row,'archive').status_code in (401,403,404)
    mcp=client.post('/mcp',headers=restricted,json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'memory_maintenance_apply','arguments':{'project':'default','memory_id':row['id'],'expected_version':row['version'],'action':'archive','reason':'test','evidence':'repo:docs/runbook.md'}}})
    assert mcp.status_code in (401,403) or 'error' in mcp.json() or mcp.json().get('result',{}).get('isError')
