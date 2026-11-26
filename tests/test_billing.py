from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from codex_memory_hub.api import create_app
from codex_memory_hub.config import Settings
from codex_memory_hub.billing import YooKassaTest, next_month, safe_confirmation


def register(client, name):
    r = client.post('/api/v1/auth/register', json={'username': name, 'password': 'Test-only-password-921!', 'display_name': name, 'organization_name': name})
    assert r.status_code == 201, r.text
    org = client.get('/api/v1/organizations').json()[0]['id']
    return org, {'X-CSRF-Token': r.json()['csrf_token']}


class FakeGateway:
    ready = True
    def __init__(self, shop):
        self.shop, self.rows, self.created, self.fetched = shop, {}, 0, 0
        self.mutate = lambda x: x
    def create(self, order):
        self.created += 1
        if order['id'] not in self.rows:
            self.rows[order['id']] = {'id': str(uuid4()), 'test': True, 'status': 'pending', 'paid': False,
                'amount': {'value': '2990.00', 'currency': 'RUB'}, 'recipient': {'account_id': self.shop},
                'metadata': {'continuara_order_id': order['id'], 'continuara_organization_id': order['organization_id']},
                'confirmation': {'confirmation_url': 'https://yoomoney.ru/checkout/test-fixture'}}
        return self.mutate(deepcopy(self.rows[order['id']]))
    def fetch(self, payment_id):
        self.fetched += 1
        return self.mutate(deepcopy(next(v for v in self.rows.values() if v['id'] == payment_id)))


@pytest.fixture
def billing_client(tmp_path):
    app = create_app(Settings(database_path=tmp_path/'billing.db', token_pepper='fixture-pepper', allow_registration=True,
        secure_cookies=False, public_url='https://continuara.example', yookassa_test_shop_id='123456', yookassa_test_secret_key='test_fixture'))
    gateway = FakeGateway('123456')
    app.state.billing.gateway = gateway
    with TestClient(app) as client:
        org, headers = register(client, 'billing-owner')
        yield client, org, headers, gateway


def checkout(client, org, headers, key=None):
    return client.post(f'/api/v1/organizations/{org}/billing/test-checkout', headers={**headers, 'Idempotency-Key': key or str(uuid4())})


def test_billing_lifecycle_idempotency_and_no_live_entitlement(billing_client):
    c, org, headers, gateway = billing_client
    key = str(uuid4())
    first = checkout(c, org, headers, key); assert first.status_code == 200
    assert first.json()['status'] == 'pending'
    assert checkout(c, org, headers, key).json()['id'] == key
    assert checkout(c, org, headers).status_code == 409  # new key cannot bypass open payment
    assert gateway.created == 1
    gateway.rows[key].update(status='succeeded', paid=True)
    refresh = f'/api/v1/organizations/{org}/billing/orders/{key}/refresh'
    done = c.post(refresh, headers=headers); assert done.status_code == 200
    end = done.json()['period_end']; assert end
    assert c.post(refresh, headers=headers).json()['period_end'] == end
    assert checkout(c, org, headers, key).json()['period_end'] == end
    state = c.get(f'/api/v1/organizations/{org}/billing').json()
    assert state['effective_plan'] == 'free' and state['test_plan'] == 'team' and state['enforcement'] is False
    assert len(state['orders']) == 1
    assert 'provider_id' not in state['orders'][0] and 'secret' not in str(state)
    with c.app.state.store.db.principal_context(c.app.state.store.authenticate_session(c.cookies.get('continuara_session'))), c.app.state.store.db.connect() as con:
        con.execute("UPDATE billing_test_orders SET period_end='2000-01-01T00:00:00+00:00' WHERE id=?", (key,))
    assert c.get(f'/api/v1/organizations/{org}/billing').json()['test_plan'] == 'free'


@pytest.mark.parametrize('fault', ['live', 'amount', 'currency', 'shop', 'organization', 'order', 'paid', 'url', 'identifier'])
def test_billing_rejects_mismatched_provider_evidence(billing_client, fault):
    c, org, h, gateway = billing_client
    def mutate(d):
        if fault == 'live': d['test'] = False
        if fault == 'amount': d['amount']['value'] = '1.00'
        if fault == 'currency': d['amount']['currency'] = 'USD'
        if fault == 'shop': d['recipient']['account_id'] = 'other'
        if fault == 'organization': d['metadata']['continuara_organization_id'] = str(uuid4())
        if fault == 'order': d['metadata']['continuara_order_id'] = str(uuid4())
        if fault == 'paid': d.update(status='succeeded', paid=False)
        if fault == 'url': d['confirmation']['confirmation_url'] = 'https://yoomoney.ru.evil.example/pay'
        if fault == 'identifier': d['id'] = '../../me'
        return d
    gateway.mutate = mutate
    assert checkout(c, org, h).status_code == 502
    assert c.get(f'/api/v1/organizations/{org}/billing').json()['test_plan'] == 'free'


def test_billing_auth_csrf_and_cross_workspace(billing_client):
    c, org, h, gateway = billing_client
    assert checkout(c, org, {}).status_code == 403
    created = checkout(c, org, h).json()
    with TestClient(c.app) as other:
        other_org, oh = register(other, 'other-billing-owner')
        assert other.get(f'/api/v1/organizations/{org}/billing').status_code == 404
        assert checkout(other, org, oh).status_code == 404
        assert other.post(f"/api/v1/organizations/{other_org}/billing/orders/{created['id']}/refresh", headers=oh).status_code == 404
    project = c.get('/api/v1/projects').json()[0]['id']
    token = c.post('/api/v1/auth/tokens', headers=h, json={'name':'billing-agent','project':project,'scopes':['memory:read','tasks:write']}).json()['token']
    ah = {'Authorization': 'Bearer '+token, 'Idempotency-Key':str(uuid4())}
    assert c.get(f'/api/v1/organizations/{org}/billing', headers=ah).status_code == 403
    assert checkout(c, org, ah).status_code == 403
    with c.app.state.store.db.principal_context(c.app.state.store.authenticate_session(c.cookies.get('continuara_session'))), c.app.state.store.db.connect() as con:
        con.execute('UPDATE api_tokens SET revoked_at=? WHERE name=?', ('2000-01-01T00:00:00Z','billing-agent'))
    assert c.get(f'/api/v1/organizations/{org}/billing', headers=ah).status_code == 401


def test_billing_missing_keys_and_no_public_success_backdoor(tmp_path):
    settings = Settings(database_path=tmp_path/'no-keys.db',token_pepper='fixture-pepper',allow_registration=True,secure_cookies=False)
    with TestClient(create_app(settings)) as c:
        assert c.get('/api/v1/billing/plans').json()['enforcement'] is False
        assert c.get('/app/pricing?success=true').status_code == 200
        assert c.post('/api/v1/billing/webhook', json={'event':'payment.succeeded'}).status_code == 404
        assert c.get('/api/v1/organizations/unknown/billing').status_code == 401
        org, h = register(c, 'unconfigured-owner')
        assert checkout(c, org, h).status_code == 503
        assert c.get(f'/api/v1/organizations/{org}/billing').json()['orders'] == []
    assert not YooKassaTest(Settings(database_path=tmp_path/'unused', public_url='https://example.com', yookassa_test_shop_id='123', yookassa_test_secret_key='live_fixture')).ready


def test_billing_cancellation_timeout_and_calendar(billing_client):
    c, org, h, gateway = billing_client
    first = checkout(c, org, h).json(); key = first['id']
    gateway.rows[key]['status'] = 'canceled'
    assert c.post(f'/api/v1/organizations/{org}/billing/orders/{key}/refresh',headers=h).json()['status'] == 'canceled'
    second = checkout(c, org, h).json()['id']
    assert second != key
    assert next_month(datetime(2028,1,31,tzinfo=timezone.utc)).day == 29
    assert safe_confirmation('http://yoomoney.ru/pay') is None
    assert safe_confirmation('https://a:b@yoomoney.ru/pay') is None
    with c.app.state.store.db.principal_context(c.app.state.store.authenticate_session(c.cookies.get('continuara_session'))), c.app.state.store.db.connect() as con:
        con.execute("UPDATE billing_test_orders SET status='creating',provider_id=NULL,created_at='2000-01-01T00:00:00+00:00' WHERE status='pending'")
    calls = gateway.created
    assert c.post(f'/api/v1/organizations/{org}/billing/orders/{second}/refresh', headers=h).status_code == 409
    assert gateway.created == calls


def test_gateway_uses_fixed_origin_basic_auth_and_stable_idempotency(tmp_path, monkeypatch):
    from codex_memory_hub import billing
    settings = Settings(database_path=tmp_path/'unused', public_url='https://continuara.example', yookassa_test_shop_id='123', yookassa_test_secret_key='test_fixture')
    original = httpx.Client
    def handler(request):
        assert str(request.url) == 'https://api.yookassa.ru/v3/payments'
        assert request.headers['authorization'].startswith('Basic ')
        assert request.headers['idempotence-key'] == 'fixed-key'
        import json
        body = json.loads(request.content)
        assert body['capture'] is True and 'save_payment_method' not in body
        assert body['confirmation']['return_url'] == 'https://continuara.example/app/pricing'
        return httpx.Response(200, json={'test': True})
    monkeypatch.setattr(billing.httpx,'Client',lambda **kw: original(**kw, transport=httpx.MockTransport(handler)))
    assert YooKassaTest(settings).create({'id':'fixed-key','amount':'2990.00','currency':'RUB','organization_id':'org'}) == {'test':True}


def test_billing_concurrent_confirmation_does_not_extend_twice(billing_client):
    c, org, h, gateway = billing_client
    first = checkout(c, org, h).json(); key = first['id']
    gateway.rows[key].update(status='succeeded',paid=True)
    path = f'/api/v1/organizations/{org}/billing/orders/{key}/refresh'
    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(lambda _: c.post(path,headers=h), range(2)))
    assert all(r.status_code == 200 for r in rows)
    assert rows[0].json()['period_end'] == rows[1].json()['period_end']


def test_billing_nonowner_expired_and_revoked_human(billing_client):
    c, org, h, gateway = billing_client
    with c.app.state.store.db.connect() as con:
        con.execute("UPDATE organization_memberships SET role='admin' WHERE organization_id=?", (org,))
    assert c.get(f'/api/v1/organizations/{org}/billing').status_code == 404
    assert checkout(c, org, h).status_code == 404
    with c.app.state.store.db.connect() as con:
        con.execute("UPDATE organization_memberships SET role='owner' WHERE organization_id=?", (org,))
        con.execute("UPDATE web_sessions SET expires_at='2000-01-01T00:00:00Z'")
    assert c.get(f'/api/v1/organizations/{org}/billing').status_code == 401
    with c.app.state.store.db.connect() as con:
        con.execute("UPDATE web_sessions SET expires_at='2099-01-01T00:00:00Z',revoked_at='2000-01-01T00:00:00Z'")
    assert c.get(f'/api/v1/organizations/{org}/billing').status_code == 401


def test_billing_gateway_failure_preserves_retry_identity(billing_client):
    from fastapi import HTTPException
    c, org, h, gateway = billing_client
    key = str(uuid4())
    original = gateway.create
    def lost_response(order):
        original(order)
        raise HTTPException(502,'Temporary provider failure')
    gateway.create = lost_response
    assert checkout(c, org, h, key).status_code == 502
    gateway.create = original
    assert checkout(c, org, h, key).json()['id'] == key
    assert len(gateway.rows) == 1
