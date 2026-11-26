"""Human-owner test checkout. Never grants production entitlements or stores card data."""
from __future__ import annotations

import calendar
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse
from uuid import UUID

import httpx
from fastapi import HTTPException

TABLES = (
    """CREATE TABLE billing_test_orders (
        id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id),
        created_by TEXT NOT NULL REFERENCES users(id), shop_id TEXT NOT NULL,
        plan TEXT NOT NULL CHECK(plan='team'), amount TEXT NOT NULL CHECK(amount='2990.00'),
        currency TEXT NOT NULL CHECK(currency='RUB'),
        status TEXT NOT NULL CHECK(status IN ('creating','pending','waiting_for_capture','succeeded','canceled')),
        provider_id TEXT UNIQUE, confirmation_url TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        period_end TEXT, CHECK(status<>'succeeded' OR period_end IS NOT NULL))""",
    "CREATE UNIQUE INDEX billing_test_open ON billing_test_orders(organization_id) WHERE status IN ('creating','pending','waiting_for_capture')",
    "CREATE INDEX billing_test_history ON billing_test_orders(organization_id,created_at DESC)",
)
POSTGRES = TABLES + (
    """CREATE FUNCTION continuara_can_test_bill(candidate TEXT) RETURNS BOOLEAN
       LANGUAGE SQL STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
       SELECT continuara_valid_human() AND EXISTS (
         SELECT 1 FROM organization_memberships m WHERE m.organization_id=candidate
         AND m.user_id=continuara_current_user_id() AND m.role='owner') $$""",
    "ALTER TABLE billing_test_orders ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE billing_test_orders FORCE ROW LEVEL SECURITY",
    "CREATE POLICY billing_test_owner ON billing_test_orders USING (continuara_can_test_bill(organization_id)) WITH CHECK (continuara_can_test_bill(organization_id))",
)


def now():
    return datetime.now(timezone.utc)


def next_month(value):
    year, month = (value.year + 1, 1) if value.month == 12 else (value.year, value.month + 1)
    return value.replace(year=year, month=month, day=min(value.day, calendar.monthrange(year, month)[1]))


def safe_confirmation(value):
    if not isinstance(value, str) or len(value) > 2000:
        return None
    u = urlparse(value)
    if u.scheme != 'https' or u.hostname not in {'yoomoney.ru', 'yookassa.ru'} or u.username or u.password or u.port not in (None, 443):
        return None
    return value


class YooKassaTest:
    def __init__(self, settings):
        self.settings = settings

    @property
    def ready(self):
        s = self.settings
        # An accidental live key never reaches a charge request.
        return bool(s.yookassa_test_shop_id and s.yookassa_test_secret_key
                    and s.yookassa_test_secret_key.startswith('test_')
                    and s.public_url and s.public_url.startswith('https://'))

    def request(self, method, path, **kwargs):
        if not self.ready:
            raise HTTPException(503, 'Тестовая ЮKassa ещё не настроена. Обратитесь к владельцу сервиса.')
        try:
            with httpx.Client(base_url='https://api.yookassa.ru/v3/',
                              auth=(self.settings.yookassa_test_shop_id, self.settings.yookassa_test_secret_key),
                              timeout=15, follow_redirects=False, trust_env=False) as client:
                response = client.request(method, path, **kwargs)
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError('Invalid payment')
                return data
        except (httpx.HTTPError, ValueError):
            # Never expose provider bodies/headers/credentials to UI or logs.
            raise HTTPException(502, 'ЮKassa не подтвердила операцию. Повторите проверку того же платежа.') from None

    def create(self, order):
        return self.request('POST', 'payments', headers={'Idempotence-Key': order['id']}, json={
            'amount': {'value': order['amount'], 'currency': order['currency']}, 'capture': True,
            'description': 'Continuara Team — тест, один календарный месяц',
            'confirmation': {'type': 'redirect', 'return_url': self.settings.public_url + self.settings.base_path + '/app/pricing'},
            'metadata': {'continuara_order_id': order['id'], 'continuara_organization_id': order['organization_id']},
        })

    def fetch(self, payment_id):
        try:
            UUID(payment_id)
        except (ValueError, TypeError):
            raise HTTPException(502, 'Некорректный идентификатор платежа') from None
        return self.request('GET', 'payments/' + payment_id)


class TestBilling:
    def __init__(self, store, settings):
        self.store, self.db, self.settings = store, store.db, settings
        self.gateway = YooKassaTest(settings)

    def owner(self, current, organization):
        if current.get('auth_type') != 'session':
            raise HTTPException(403, 'Тарифом управляет владелец через личный кабинет, не агент.')
        org = self.store.organization_for(current['user_id'], organization)
        # Exact identity only: no ambiguous billing slugs or operator purchases.
        if not org or org['id'] != organization or org['membership_role'] != 'owner':
            raise HTTPException(404, 'Пространство владельца не найдено')
        return org

    @staticmethod
    def catalog():
        return {'mode': 'test', 'enforcement': False, 'currency': 'RUB', 'plans': [
            {'id': 'free', 'name': 'Бесплатный', 'amount': '0.00', 'personal_projects': None, 'shared_projects': 5, 'people': 10},
            {'id': 'team', 'name': 'Команда', 'amount': '2990.00', 'personal_projects': None, 'shared_projects': None, 'people': 20},
        ], 'notice': 'Тестовый запуск тарифов. Боевых списаний и платных блокировок нет. Лимиты пакетов пока информационные.'}

    @staticmethod
    def public_order(row):
        return {k: row[k] for k in ('id', 'status', 'amount', 'currency', 'created_at', 'period_end', 'confirmation_url')}

    def snapshot(self, current, organization):
        org = self.owner(current, organization)
        with self.db.connect() as con:
            rows = [dict(r) for r in con.execute('SELECT * FROM billing_test_orders WHERE organization_id=? ORDER BY created_at DESC LIMIT 20', (org['id'],)).fetchall()]
            active = con.execute("SELECT MAX(period_end) AS until FROM billing_test_orders WHERE organization_id=? AND status='succeeded'", (org['id'],)).fetchone()['until']
        return {'organization_id': org['id'], 'organization_name': org['name'], 'mode': 'test',
                'checkout_ready': self.gateway.ready, 'effective_plan': 'free', 'enforcement': False,
                'test_plan': 'team' if active and active > now().isoformat() else 'free', 'test_valid_until': active,
                'orders': [self.public_order(r) for r in rows]}

    def checkout(self, current, organization, idempotency_key):
        org = self.owner(current, organization)
        try:
            order_key = str(UUID(idempotency_key))
        except (ValueError, TypeError):
            raise HTTPException(422, 'Требуется UUID Idempotency-Key') from None
        if not self.gateway.ready:
            raise HTTPException(503, 'Добавьте shopId и секретный ключ тестового магазина ЮKassa на сервере.')
        # Serialize reservations across workers before provider I/O; no network transaction.
        with self.db.connect() as con:
            if self.db.backend == 'postgres':
                con.execute('SELECT id FROM organizations WHERE id=? FOR UPDATE', (org['id'],))
            else:
                con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT * FROM billing_test_orders WHERE id=? AND organization_id=?', (order_key, org['id'])).fetchone()
            if not row:
                row = con.execute("SELECT * FROM billing_test_orders WHERE organization_id=? AND status IN ('creating','pending','waiting_for_capture')", (org['id'],)).fetchone()
                if row:
                    raise HTTPException(409, 'Уже есть незавершённый тестовый платёж. Обновите тарифы и продолжите его.')
            if row:
                order = dict(row)
            else:
                stamp = now().isoformat()
                order = {'id': order_key, 'organization_id': org['id'], 'created_by': current['user_id'],
                         'shop_id': self.settings.yookassa_test_shop_id, 'plan': 'team', 'amount': '2990.00',
                         'currency': 'RUB', 'status': 'creating', 'created_at': stamp, 'updated_at': stamp}
                con.execute('INSERT INTO billing_test_orders(id,organization_id,created_by,shop_id,plan,amount,currency,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)', tuple(order.values()))
        return self.refresh(current, org['id'], order['id'])

    def refresh(self, current, organization, order_id):
        self.owner(current, organization)
        with self.db.connect() as con:
            row = con.execute('SELECT * FROM billing_test_orders WHERE id=? AND organization_id=?', (order_id, organization)).fetchone()
        if not row:
            raise HTTPException(404, 'Платёж не найден')
        order = dict(row)
        if order['status'] in ('succeeded', 'canceled'):
            return self.public_order(order)
        if order['shop_id'] != self.settings.yookassa_test_shop_id:
            raise HTTPException(409, 'Платёж относится к другому тестовому магазину; требуется сверка оператором.')
        if not order['provider_id'] and now() - datetime.fromisoformat(order['created_at']) > timedelta(hours=23):
            raise HTTPException(409, 'Истёк безопасный срок повтора создания. Нужна сверка платежа в ЮKassa; новый платёж автоматически не создаётся.')
        data = self.gateway.fetch(order['provider_id']) if order['provider_id'] else self.gateway.create(order)
        meta, amount, recipient = data.get('metadata', {}), data.get('amount', {}), data.get('recipient', {})
        status = data.get('status')
        try:
            provider_id = str(UUID(data.get('id', '')))
            valid = (data.get('test') is True and amount.get('value') == order['amount']
                     and amount.get('currency') == 'RUB' and str(recipient.get('account_id')) == order['shop_id']
                     and meta.get('continuara_order_id') == order['id']
                     and meta.get('continuara_organization_id') == organization
                     and status in ('pending', 'waiting_for_capture', 'succeeded', 'canceled')
                     and (not order['provider_id'] or provider_id == order['provider_id'])
                     and (status != 'succeeded' or data.get('paid') is True))
        except (ValueError, TypeError, AttributeError):
            valid = False
        if not valid:
            raise HTTPException(502, 'Платёж не прошёл проверку тестового магазина, суммы или принадлежности.')
        try:
            url = safe_confirmation((data.get('confirmation') or {}).get('confirmation_url'))
        except (ValueError, TypeError, AttributeError):
            url = None
        if status == 'pending' and not url:
            raise HTTPException(502, 'ЮKassa не вернула безопасную страницу подтверждения.')
        with self.db.connect() as con:
            if self.db.backend == 'postgres':
                con.execute('SELECT id FROM organizations WHERE id=? FOR UPDATE', (organization,))
            else:
                con.execute('BEGIN IMMEDIATE')
            fresh = dict(con.execute('SELECT * FROM billing_test_orders WHERE id=? AND organization_id=?', (order_id, organization)).fetchone())
            if fresh['status'] in ('succeeded', 'canceled'):
                return self.public_order(fresh)
            # An out-of-order pending response cannot regress capture state.
            if fresh['status'] == 'waiting_for_capture' and status == 'pending':
                return self.public_order(fresh)
            end = None
            if status == 'succeeded':
                prior = con.execute("SELECT MAX(period_end) AS until FROM billing_test_orders WHERE organization_id=? AND status='succeeded'", (organization,)).fetchone()['until']
                start = max(now(), datetime.fromisoformat(prior)) if prior else now()
                end = next_month(start).isoformat()
            con.execute('UPDATE billing_test_orders SET provider_id=?,status=?,confirmation_url=?,period_end=?,updated_at=? WHERE id=? AND organization_id=?',
                        (provider_id, status, url if status == 'pending' else None, end, now().isoformat(), order_id, organization))
            result = dict(con.execute('SELECT * FROM billing_test_orders WHERE id=? AND organization_id=?', (order_id, organization)).fetchone())
        return self.public_order(result)
