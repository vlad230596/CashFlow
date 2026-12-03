from datetime import datetime, timezone

import pytest

import main as main_module
from main import (
    AuthUser,
    Bank,
    BankCard,
    CardUser,
    CashbackCategory,
    _hash_password,
    _utc_now,
    app,
    db,
)


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(main_module, '_utc_now', lambda: datetime(2026, 12, 3, tzinfo=timezone.utc))
    app.config.update(TESTING=True, CASHFLOW_SESSION_TTL_HOURS=12)
    with app.app_context():
        db.create_all()
        now = _utc_now()
        bank = Bank(name='Яндекс', bank_key='yandex')
        owner = CardUser(name='Владелец')
        db.session.add_all([
            AuthUser(
                username='admin',
                password_hash=_hash_password('correct horse battery staple'),
                role='admin',
                auth_enabled=True,
                created_at=now,
                updated_at=now,
            ),
            bank,
            owner,
        ])
        db.session.flush()
        db.session.add(BankCard(
            payment_system='Мир', card_type='virtual', last_four_digits='0796',
            bank_id=bank.id, user_id=owner.id,
        ))
        db.session.commit()
        yield app.test_client(), owner.id
        db.session.remove()
        db.drop_all()


def _login(client):
    response = client.post('/api/auth/login', json={
        'username': 'admin', 'password': 'correct horse battery staple',
    })
    assert response.status_code == 200
    return {'Authorization': f"Bearer {response.get_json()['access_token']}"}


def test_an_over_long_category_name_is_skipped_not_fatal(client):
    test_client, owner_id = client
    glued = 'Яндекс ТаксиЗа поездки в тарифах «Комфорт», «Комфорт+» и Ultima'
    document = {
        'schemaVersion': 1,
        'generatedAt': '2026-12-03T22:17:44.101Z',
        'banks': [{
            'bankId': 'yandex',
            'authenticationStatus': 'authenticated',
            'selection': {},
            'categories': [
                {'name': 'Яндекс Такси', 'percent': 5, 'selected': False},
                {'name': glued, 'percent': 5, 'selected': False},
            ],
        }],
    }

    response = test_client.post(
        '/api/cashback/import', headers=_login(test_client),
        json={'document': document, 'user_id': owner_id},
    )

    assert response.status_code == 200
    body = response.get_json()
    assert body['created'] == 1
    assert body['skipped_categories'] == [{
        'bank_id': 'yandex', 'name': glued, 'reason': 'Name is longer than 50 characters',
    }]
    with app.app_context():
        assert [category.name for category in CashbackCategory.query.all()] == ['Яндекс Такси']


def test_each_category_reports_what_the_import_did(client):
    test_client, owner_id = client
    headers = _login(test_client)

    def run(categories):
        document = {
            'schemaVersion': 1,
            'generatedAt': '2026-12-03T22:17:44.101Z',
            'banks': [{
                'bankId': 'yandex', 'authenticationStatus': 'authenticated',
                'selection': {}, 'categories': categories,
            }],
        }
        response = test_client.post('/api/cashback/import', headers=headers,
                                    json={'document': document, 'user_id': owner_id})
        assert response.status_code == 200
        return {item['name']: item['status'] for item in response.get_json()['category_changes']}

    first = run([
        {'name': 'Аптеки', 'percent': 5, 'selected': True},
        {'name': 'Книги', 'percent': 5, 'selected': False},
    ])
    assert first == {'Аптеки': 'added', 'Книги': 'added'}

    second = run([
        {'name': 'Аптеки', 'percent': 5, 'selected': True, 'confirmed': True},
        {'name': 'Книги', 'percent': 7, 'selected': False},
    ])
    assert second == {'Аптеки': 'confirmed', 'Книги': 'changed'}

    third = run([
        {'name': 'Аптеки', 'percent': 5, 'selected': True, 'confirmed': True},
        {'name': 'Книги', 'percent': 7, 'selected': False},
    ])
    assert third == {'Аптеки': 'unchanged', 'Книги': 'unchanged'}
