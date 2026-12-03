import base64
import calendar
import hashlib
import hmac
import json
import os
import re
import secrets
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from threading import RLock
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import click
from flask import Flask, Response, g, has_request_context, jsonify, request, url_for
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import or_, select, text, update
from sqlalchemy.exc import IntegrityError
from werkzeug.middleware.proxy_fix import ProxyFix

import payment_schedule
import promo_parser
import zenmoney
from bank_identity import BANK_IMPORT_NAMES, bank_key_for_name, validated_bank_key
from business_time import MOSCOW, utc_naive_now
from business_time import as_utc as _as_utc
from business_time import business_today as _business_today_moscow
from business_time import iso_datetime as _iso_datetime
from business_time import utc_now as _utc_now
from canonical_categories import (
    compute_canonical_links,
    fold_latin_lookalikes,
    normalize_category_name,
    resolve_canonical_by_name,
)
from cashback_validation import validate_cashback_payload
from mcc_evaluation import _evaluate_mcc_in_revision, _offer_mcc_payload, _offers_earning_mcc
from mcc_preview import snapshot_diff
from mcc_routes import create_mcc_blueprint
from mcc_snapshot import compact_snapshot
from mcc_snapshot_v3 import build_offer_bindings, build_rule_content
from partner_validity import offer_deadline, parse_offer_date

app = Flask(__name__)
# Local-development fallback only. Deployed environments must always provide
# CASHFLOW_DATABASE_URL; a nearby cards.db is never a production replica.
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get(
    'CASHFLOW_DATABASE_URL',
    'sqlite:///cards.db',
)
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['CASHFLOW_ENVIRONMENT'] = os.environ.get('CASHFLOW_ENVIRONMENT', 'development')
# Fernet key for secrets stored at rest (the ZenMoney token). Without it the
# balance integration reports "not configured"; nothing else depends on it.
app.config['CASHFLOW_SECRETS_KEY'] = os.environ.get('CASHFLOW_SECRETS_KEY')
app.config['CASHFLOW_SESSION_TTL_HOURS'] = min(
    max(int(os.environ.get('CASHFLOW_SESSION_TTL_HOURS', '8760')), 1),
    8760,
)
trusted_hosts = [
    host.strip()
    for host in os.environ.get('CASHFLOW_TRUSTED_HOSTS', '').split(',')
    if host.strip()
]
if app.config['CASHFLOW_ENVIRONMENT'] == 'production' and not trusted_hosts:
    raise RuntimeError('CASHFLOW_TRUSTED_HOSTS is required in production')
if trusted_hosts:
    app.config['TRUSTED_HOSTS'] = trusted_hosts

db = SQLAlchemy(app)

allowed_origins = [
    origin.strip()
    for origin in os.environ.get('CASHFLOW_CORS_ORIGINS', '').split(',')
    if origin.strip()
]
CORS(
    app,
    origins=allowed_origins or [],
    allow_headers=['Authorization', 'Content-Type', 'If-None-Match'],
    expose_headers=['X-CashFlow-Session-Expires-At', 'ETag'],
)
if app.config['CASHFLOW_ENVIRONMENT'] == 'production':
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

# Модель для банка
class Bank(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)
    bank_key = db.Column(db.String(24), unique=True, index=True, nullable=True)
    description = db.Column(db.Text)
    icon_key = db.Column(db.String(24), nullable=False, default='generic')

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'description': self.description,
            'bank_key': self.bank_key,
            'icon_key': self.icon_key,
        }


# Модель для владельца карты (только имя)
class CardUser(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    icon_key = db.Column(db.String(24), nullable=False, default='boy')

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'icon_key': self.icon_key,
        }


# Модель для банковской карты
class BankCard(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    payment_system = db.Column(db.String(20), nullable=False)  # Visa/MasterCard/Мир
    card_type = db.Column(db.String(10), nullable=False)  # physical/virtual
    last_four_digits = db.Column(db.String(4), nullable=False)

    bank_id = db.Column(db.Integer, db.ForeignKey('bank.id'), nullable=False)

    user_id = db.Column(db.Integer, db.ForeignKey('card_user.id'), nullable=False)

    created_at = db.Column(db.DateTime, default=utc_naive_now)
    is_active = db.Column(db.Boolean, default=True)
    max_cashback_categories = db.Column(db.Integer, default=4)

    def to_dict(self):
        return {
            'id': self.id,
            'payment_system': self.payment_system,
            'card_type': self.card_type,
            'last_four_digits': self.last_four_digits,
            'bank_id': self.bank_id,
            'user_id': self.user_id,
            'created_at': self.created_at.isoformat(),
            'is_active': self.is_active,
            'max_cashback_categories': self.max_cashback_categories
        }


# Модель для категорий кешбека
class CashbackCategory(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False)
    start_date = db.Column(db.DateTime, nullable=False)
    end_date = db.Column(db.DateTime, nullable=False)
    is_selected = db.Column(db.Boolean, default=False)
    cashback_percent = db.Column(db.Float, nullable=False)
    description = db.Column(db.Text)
    category_type = db.Column(db.String(32), nullable=False, default='standard')
    is_selection_locked = db.Column(db.Boolean, nullable=False, default=False)
    is_bank_confirmed = db.Column(db.Boolean, nullable=False, default=False)
    max_cashback_amount = db.Column(db.Float)
    min_purchase_amount = db.Column(db.Float)

    card_id = db.Column(db.Integer, db.ForeignKey('bank_card.id'), nullable=False)
    card = db.relationship('BankCard', backref=db.backref('cashback_categories', lazy=True))

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'start_date': self.start_date.isoformat(),
            'end_date': self.end_date.isoformat(),
            'is_selected': self.is_selected,
            'cashback_percent': self.cashback_percent,
            'description': self.description,
            'category_type': self.category_type,
            'is_selection_locked': self.is_selection_locked,
            'is_bank_confirmed': self.is_bank_confirmed,
            'max_cashback_amount': self.max_cashback_amount,
            'min_purchase_amount': self.min_purchase_amount,
            'card_id': self.card_id,
            'canonical_keys': _offer_canonical_keys(self),
        }


class MccCode(db.Model):
    __tablename__ = 'mcc_code'
    __table_args__ = (db.CheckConstraint('length(code) = 4', name='ck_mcc_code_length'),)

    code = db.Column(db.String(4), primary_key=True)
    title = db.Column(db.String(255))
    description = db.Column(db.Text)
    reference_source = db.Column(db.Text)

    def to_dict(self):
        return {
            'code': self.code,
            'title': self.title,
            'description': self.description,
            'reference_source': self.reference_source,
        }


class BankCashbackProgram(db.Model):
    __tablename__ = 'bank_cashback_program'
    __table_args__ = (
        db.UniqueConstraint('bank_id', 'source_key', name='uq_program_bank_source_key'),
    )

    id = db.Column(db.Integer, primary_key=True)
    bank_id = db.Column(db.Integer, db.ForeignKey('bank.id'), nullable=False)
    source_key = db.Column(db.String(128), nullable=False)
    name = db.Column(db.String(255), nullable=False)
    product_scope = db.Column(db.String(255))


class RuleSourceSnapshot(db.Model):
    __tablename__ = 'rule_source_snapshot'

    id = db.Column(db.Integer, primary_key=True)
    source_type = db.Column(db.String(32), nullable=False)
    source_url = db.Column(db.Text)
    fetched_at = db.Column(db.DateTime(timezone=True), nullable=False)
    published_at = db.Column(db.DateTime(timezone=True))
    content_hash = db.Column(db.String(64), unique=True, nullable=False)
    raw_content = db.Column(db.Text, nullable=False)
    parser_name = db.Column(db.String(128))
    parser_version = db.Column(db.String(64))


class BankRuleRevision(db.Model):
    __tablename__ = 'bank_rule_revision'
    __table_args__ = (
        db.UniqueConstraint(
            'program_id',
            'normalized_hash',
            name='uq_revision_program_hash',
        ),
        db.Index('ix_bank_rule_revision_period', 'program_id', 'valid_from', 'valid_to'),
    )

    id = db.Column(db.Integer, primary_key=True)
    program_id = db.Column(
        db.Integer,
        db.ForeignKey('bank_cashback_program.id'),
        nullable=False,
    )
    valid_from = db.Column(db.DateTime(timezone=True), nullable=False)
    valid_to = db.Column(db.DateTime(timezone=True))
    validity_confidence = db.Column(db.String(16), nullable=False)
    recorded_at = db.Column(db.DateTime(timezone=True), nullable=False)
    last_seen_at = db.Column(db.DateTime(timezone=True), nullable=False)
    published_recorded_at = db.Column(db.DateTime(timezone=True))
    superseded_at = db.Column(db.DateTime(timezone=True))
    source_snapshot_id = db.Column(
        db.Integer,
        db.ForeignKey('rule_source_snapshot.id'),
        nullable=False,
    )
    completeness = db.Column(db.String(16), nullable=False)
    status = db.Column(db.String(16), nullable=False)
    normalized_hash = db.Column(db.String(64), nullable=False)


class BankCategory(db.Model):
    __tablename__ = 'bank_category'
    __table_args__ = (
        db.UniqueConstraint(
            'program_id',
            'source_key',
            name='uq_category_program_source_key',
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    program_id = db.Column(
        db.Integer,
        db.ForeignKey('bank_cashback_program.id'),
        nullable=False,
    )
    source_external_id = db.Column(db.String(255))
    source_key = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)


class BankCategoryRevision(db.Model):
    __tablename__ = 'bank_category_revision'
    __table_args__ = (
        db.UniqueConstraint(
            'rule_revision_id',
            'bank_category_id',
            name='uq_category_revision_rule_category',
        ),
        db.CheckConstraint(
            "kind IN ('mcc', 'all_purchases', 'payment_method', 'bank_service', 'partner', "
            "'other')",
            name='ck_category_revision_kind',
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    rule_revision_id = db.Column(
        db.Integer,
        db.ForeignKey('bank_rule_revision.id'),
        nullable=False,
    )
    bank_category_id = db.Column(
        db.Integer,
        db.ForeignKey('bank_category.id'),
        nullable=False,
    )
    original_name = db.Column(db.String(255), nullable=False)
    original_description = db.Column(db.Text)
    source_payload = db.Column(db.JSON)
    # mcc: defined by MCC lists; the other kinds describe offers selected by payment method,
    # a bank's own service, a partner brand or "all purchases" rather than by MCC alone.
    kind = db.Column(db.String(24), nullable=False, default='mcc', server_default='mcc')


class BankCategoryMccRule(db.Model):
    __tablename__ = 'bank_category_mcc_rule'
    __table_args__ = (
        db.CheckConstraint("effect IN ('include', 'exclude')", name='ck_category_mcc_effect'),
        db.Index('ix_bank_category_mcc_rule_mcc', 'mcc_code'),
    )

    category_revision_id = db.Column(
        db.Integer,
        db.ForeignKey('bank_category_revision.id'),
        primary_key=True,
    )
    mcc_code = db.Column(
        db.String(4),
        db.ForeignKey('mcc_code.code'),
        primary_key=True,
    )
    effect = db.Column(db.String(16), primary_key=True)


class BankProgramExclusion(db.Model):
    __tablename__ = 'bank_program_exclusion'
    __table_args__ = (
        db.Index('ix_bank_program_exclusion_mcc', 'mcc_code'),
        db.CheckConstraint(
            "kind IN ('always', 'unless_category', 'conditional')",
            name='ck_program_exclusion_kind',
        ),
    )

    rule_revision_id = db.Column(
        db.Integer,
        db.ForeignKey('bank_rule_revision.id'),
        primary_key=True,
    )
    mcc_code = db.Column(
        db.String(4),
        db.ForeignKey('mcc_code.code'),
        primary_key=True,
    )
    reason = db.Column(db.Text)
    # always: never earns; unless_category: earns only inside a selected category that lists
    # the code; conditional: earns only under the stated condition (merchant, channel, amount).
    kind = db.Column(db.String(24), nullable=False, default='always', server_default='always')


class CanonicalCategory(db.Model):
    __tablename__ = 'canonical_category'

    key = db.Column(db.String(64), primary_key=True)
    group_key = db.Column(db.String(64), nullable=False)
    group_title = db.Column(db.String(128), nullable=False)
    title = db.Column(db.String(128), nullable=False)
    aliases = db.Column(db.JSON, nullable=False, default=list)
    default_priority = db.Column(db.Integer, nullable=False)
    sort_order = db.Column(db.Integer, nullable=False)


class CanonicalCategoryMcc(db.Model):
    __tablename__ = 'canonical_category_mcc'
    __table_args__ = (db.Index('ix_canonical_category_mcc_mcc', 'mcc_code'),)

    canonical_key = db.Column(
        db.String(64),
        db.ForeignKey('canonical_category.key'),
        primary_key=True,
    )
    mcc_code = db.Column(db.String(4), db.ForeignKey('mcc_code.code'), primary_key=True)


class BankCategoryCanonicalLink(db.Model):
    __tablename__ = 'bank_category_canonical_link'
    __table_args__ = (
        db.CheckConstraint(
            "relation IN ('exact', 'broader', 'narrower')",
            name='ck_canonical_link_relation',
        ),
        db.CheckConstraint("source IN ('auto', 'manual')", name='ck_canonical_link_source'),
        db.Index('ix_bank_category_canonical_link_key', 'canonical_key'),
    )

    category_revision_id = db.Column(
        db.Integer,
        db.ForeignKey('bank_category_revision.id'),
        primary_key=True,
    )
    canonical_key = db.Column(
        db.String(64),
        db.ForeignKey('canonical_category.key'),
        primary_key=True,
    )
    relation = db.Column(db.String(16), nullable=False)
    coverage = db.Column(db.Float)
    source = db.Column(db.String(16), nullable=False)


class BankRuleCondition(db.Model):
    __tablename__ = 'bank_rule_condition'

    id = db.Column(db.Integer, primary_key=True)
    rule_revision_id = db.Column(
        db.Integer,
        db.ForeignKey('bank_rule_revision.id'),
        nullable=False,
    )
    category_revision_id = db.Column(
        db.Integer,
        db.ForeignKey('bank_category_revision.id'),
    )
    kind = db.Column(db.String(32), nullable=False)
    operator = db.Column(db.String(32))
    value = db.Column(db.Text)
    original_text = db.Column(db.Text, nullable=False)


class AuthUser(db.Model):
    __tablename__ = 'auth_user'

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False)
    password_hash = db.Column(db.Text, nullable=False)
    role = db.Column(db.String(16), nullable=False, default='viewer')
    auth_enabled = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False)

    def to_dict(self):
        return {
            'id': self.id,
            'username': self.username,
            'role': self.role,
            'auth_enabled': self.auth_enabled,
        }


class AuthSession(db.Model):
    __tablename__ = 'auth_session'

    id = db.Column(db.Integer, primary_key=True)
    token_digest = db.Column(db.String(64), unique=True, nullable=False)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey('auth_user.id', ondelete='CASCADE'),
        nullable=False,
    )
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)


class Subscription(db.Model):
    __tablename__ = 'subscription'
    __table_args__ = (
        db.CheckConstraint(
            "kind IN ('subscription', 'trial')",
            name='ck_subscription_kind',
        ),
        db.CheckConstraint(
            "billing_interval_unit IN ('day', 'week', 'month', 'year')",
            name='ck_subscription_interval_unit',
        ),
        db.CheckConstraint(
            'billing_interval_count > 0',
            name='ck_subscription_interval_count',
        ),
        db.CheckConstraint('expected_amount > 0', name='ck_subscription_amount'),
        db.Index('ix_subscription_owner_archived', 'auth_user_id', 'archived_at'),
        db.Index('ix_subscription_owner_next_payment', 'auth_user_id', 'next_payment_date'),
    )

    id = db.Column(db.Integer, primary_key=True)
    auth_user_id = db.Column(
        db.Integer,
        db.ForeignKey('auth_user.id', ondelete='CASCADE'),
        nullable=False,
    )
    name = db.Column(db.String(200), nullable=False)
    kind = db.Column(db.String(16), nullable=False, default='subscription')
    expected_amount = db.Column(db.Numeric(18, 2), nullable=False)
    currency = db.Column(db.String(3), nullable=False)
    card_id = db.Column(db.Integer, db.ForeignKey('bank_card.id'), nullable=False)
    billing_interval_count = db.Column(db.Integer, nullable=False)
    billing_interval_unit = db.Column(db.String(8), nullable=False)
    next_payment_date = db.Column(db.Date, nullable=False)
    reminder_days_json = db.Column(db.Text, nullable=False, default='[]')
    archived_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False)


class SubscriptionPayment(db.Model):
    __tablename__ = 'subscription_payment'
    __table_args__ = (
        db.UniqueConstraint(
            'subscription_id',
            'paid_at',
            name='uq_subscription_payment_subscription_paid',
        ),
        db.CheckConstraint('amount > 0', name='ck_subscription_payment_amount'),
        db.Index(
            'ix_subscription_payment_subscription_paid',
            'subscription_id',
            'paid_at',
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    subscription_id = db.Column(
        db.Integer,
        db.ForeignKey('subscription.id', ondelete='CASCADE'),
        nullable=False,
    )
    amount = db.Column(db.Numeric(18, 2), nullable=False)
    currency = db.Column(db.String(3), nullable=False)
    card_id = db.Column(db.Integer, db.ForeignKey('bank_card.id'), nullable=False)
    paid_at = db.Column(db.Date, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)


class SubscriptionActivePeriod(db.Model):
    __tablename__ = 'subscription_active_period'
    __table_args__ = (
        db.CheckConstraint(
            'ended_at IS NULL OR ended_at >= started_at',
            name='ck_subscription_active_period_order',
        ),
        db.Index(
            'ix_subscription_active_period_subscription_started',
            'subscription_id',
            'started_at',
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    subscription_id = db.Column(
        db.Integer,
        db.ForeignKey('subscription.id', ondelete='CASCADE'),
        nullable=False,
    )
    started_at = db.Column(db.DateTime(timezone=True), nullable=False)
    ended_at = db.Column(db.DateTime(timezone=True))


class PlannedPayment(db.Model):
    """A personal payment obligation: recurring (anchored) or one-off."""

    __tablename__ = 'planned_payment'
    __table_args__ = (
        db.CheckConstraint(
            "kind IN ('recurring', 'one_off')",
            name='ck_planned_payment_kind',
        ),
        db.CheckConstraint(
            "(kind = 'one_off' AND interval_count IS NULL AND interval_unit IS NULL)"
            " OR (kind = 'recurring' AND interval_count > 0"
            " AND interval_unit IN ('day', 'week', 'month', 'year'))",
            name='ck_planned_payment_interval',
        ),
        db.CheckConstraint('expected_amount > 0', name='ck_planned_payment_amount'),
        db.CheckConstraint(
            'anchor_date <= next_due_date',
            name='ck_planned_payment_anchor_order',
        ),
        db.Index('ix_planned_payment_owner_archived', 'auth_user_id', 'archived_at'),
        db.Index('ix_planned_payment_owner_next_due', 'auth_user_id', 'next_due_date'),
    )

    id = db.Column(db.Integer, primary_key=True)
    auth_user_id = db.Column(
        db.Integer,
        db.ForeignKey('auth_user.id', ondelete='CASCADE'),
        nullable=False,
    )
    name = db.Column(db.String(200), nullable=False)
    kind = db.Column(db.String(16), nullable=False)
    expected_amount = db.Column(db.Numeric(18, 2), nullable=False)
    currency = db.Column(db.String(3), nullable=False)
    card_id = db.Column(
        db.Integer,
        db.ForeignKey('bank_card.id', ondelete='SET NULL'),
    )
    note = db.Column(db.Text)
    # Merchant category code the payment is charged with; drives the card hint.
    mcc_code = db.Column(db.String(4))
    interval_count = db.Column(db.Integer)
    interval_unit = db.Column(db.String(8))
    anchor_date = db.Column(db.Date, nullable=False)
    next_due_date = db.Column(db.Date, nullable=False)
    reminder_days_json = db.Column(db.Text, nullable=False, default='[1]')
    completed_at = db.Column(db.DateTime(timezone=True))
    archived_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False)


class PlannedPaymentRecord(db.Model):
    """A confirmed payment covering one due date of a planned payment."""

    __tablename__ = 'planned_payment_record'
    __table_args__ = (
        db.UniqueConstraint(
            'payment_id',
            'due_date',
            name='uq_planned_payment_record_payment_due',
        ),
        db.CheckConstraint('amount > 0', name='ck_planned_payment_record_amount'),
        db.Index('ix_planned_payment_record_payment_paid', 'payment_id', 'paid_at'),
    )

    id = db.Column(db.Integer, primary_key=True)
    payment_id = db.Column(
        db.Integer,
        db.ForeignKey('planned_payment.id', ondelete='CASCADE'),
        nullable=False,
    )
    due_date = db.Column(db.Date, nullable=False)
    paid_at = db.Column(db.Date, nullable=False)
    amount = db.Column(db.Numeric(18, 2), nullable=False)
    currency = db.Column(db.String(3), nullable=False)
    card_id = db.Column(
        db.Integer,
        db.ForeignKey('bank_card.id', ondelete='SET NULL'),
    )
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)


class PromoItem(db.Model):
    """A saved promo code / offer or an expiring points balance."""

    __tablename__ = 'promo_item'
    __table_args__ = (
        db.CheckConstraint("kind IN ('promo', 'points')", name='ck_promo_item_kind'),
        db.CheckConstraint(
            'points_amount IS NULL OR points_amount >= 0',
            name='ck_promo_item_points_amount',
        ),
        db.CheckConstraint(
            'starts_at IS NULL OR expires_at IS NULL OR starts_at <= expires_at',
            name='ck_promo_item_period',
        ),
        db.UniqueConstraint('auth_user_id', 'client_id', name='uq_promo_item_owner_client'),
        db.Index('ix_promo_item_owner_expires', 'auth_user_id', 'expires_at'),
    )

    id = db.Column(db.Integer, primary_key=True)
    auth_user_id = db.Column(
        db.Integer,
        db.ForeignKey('auth_user.id', ondelete='CASCADE'),
        nullable=False,
    )
    client_id = db.Column(db.String(64))
    kind = db.Column(db.String(16), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    merchant = db.Column(db.String(200))
    promo_code = db.Column(db.String(100))
    discount = db.Column(db.String(100))
    points_amount = db.Column(db.Numeric(18, 2))
    points_unit = db.Column(db.String(40))
    description = db.Column(db.Text)
    source_text = db.Column(db.Text)
    starts_at = db.Column(db.Date)
    expires_at = db.Column(db.Date)
    reminder_days_json = db.Column(db.Text, nullable=False, default='[3, 1]')
    used_at = db.Column(db.DateTime(timezone=True))
    archived_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False)


class ZenmoneyIntegration(db.Model):
    """The single integration-wide ZenMoney connection (row id 1).

    `token_ciphertext` is Fernet-encrypted with CASHFLOW_SECRETS_KEY and is never
    returned by the API. `refresh_started_at` is a lease that serializes refreshes
    across threads and processes.
    """

    __tablename__ = 'zenmoney_integration'

    id = db.Column(db.Integer, primary_key=True)
    token_ciphertext = db.Column(db.Text)
    token_set_at = db.Column(db.DateTime(timezone=True))
    token_set_by_id = db.Column(
        db.Integer,
        db.ForeignKey('auth_user.id', ondelete='SET NULL'),
    )
    server_timestamp = db.Column(db.BigInteger)
    last_attempt_at = db.Column(db.DateTime(timezone=True))
    last_success_at = db.Column(db.DateTime(timezone=True))
    last_error_at = db.Column(db.DateTime(timezone=True))
    last_error_kind = db.Column(db.String(32))
    last_error_message = db.Column(db.String(200))
    refresh_started_at = db.Column(db.DateTime(timezone=True))
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False)


class ZenmoneyAccount(db.Model):
    """Latest known balance of one ZenMoney account (no transaction data)."""

    __tablename__ = 'zenmoney_account'

    id = db.Column(db.String(64), primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    account_type = db.Column(db.String(16), nullable=False)
    company_id = db.Column(db.Integer)
    company_title = db.Column(db.String(200))
    instrument_id = db.Column(db.Integer)
    currency = db.Column(db.String(8))
    sync_ids_json = db.Column(db.Text, nullable=False, default='[]')
    balance = db.Column(db.Numeric(18, 2), nullable=False)
    credit_limit = db.Column(db.Numeric(18, 2), nullable=False, default=0)
    archived = db.Column(db.Boolean, nullable=False, default=False)
    fetched_at = db.Column(db.DateTime(timezone=True), nullable=False)
    missing_since = db.Column(db.DateTime(timezone=True))


class CardZenmoneyLink(db.Model):
    """Confirmed (or automatically applied) card → ZenMoney account mapping.

    A NULL account id records an explicit "no account" choice so automatic
    matching never relinks a card the editor deliberately unlinked.
    """

    __tablename__ = 'card_zenmoney_link'
    __table_args__ = (
        db.CheckConstraint("source IN ('auto', 'manual')", name='ck_card_zenmoney_link_source'),
    )

    card_id = db.Column(
        db.Integer,
        db.ForeignKey('bank_card.id', ondelete='CASCADE'),
        primary_key=True,
    )
    account_id = db.Column(db.String(64))
    source = db.Column(db.String(8), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False)
    updated_by_id = db.Column(
        db.Integer,
        db.ForeignKey('auth_user.id', ondelete='SET NULL'),
    )


class AuthLoginAttempt(db.Model):
    __tablename__ = 'auth_login_attempt'

    id = db.Column(db.Integer, primary_key=True)
    key_digest = db.Column(db.String(64), unique=True, nullable=False)
    failed_count = db.Column(db.Integer, nullable=False, default=0)
    window_started_at = db.Column(db.DateTime(timezone=True), nullable=False)
    blocked_until = db.Column(db.DateTime(timezone=True))


class PartnerMerchant(db.Model):
    __tablename__ = 'partner_merchant'

    id = db.Column(db.Integer, primary_key=True)
    canonical_key = db.Column(db.String(255), unique=True, nullable=False)
    display_name = db.Column(db.String(255), nullable=False)
    domain = db.Column(db.String(255))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)


class PartnerMerchantAlias(db.Model):
    __tablename__ = 'partner_merchant_alias'
    __table_args__ = (
        db.UniqueConstraint(
            'bank_id',
            'source_key',
            name='uq_partner_merchant_alias_bank_source',
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    merchant_id = db.Column(
        db.Integer,
        db.ForeignKey('partner_merchant.id', ondelete='CASCADE'),
        nullable=False,
    )
    bank_id = db.Column(db.Integer, db.ForeignKey('bank.id'), nullable=False)
    source_key = db.Column(db.String(255), nullable=False)
    source_name = db.Column(db.String(255))


class PartnerOffer(db.Model):
    __tablename__ = 'partner_offer'
    __table_args__ = (
        db.UniqueConstraint(
            'bank_id',
            'card_user_id',
            'source_key',
            name='uq_partner_offer_profile_source',
        ),
        db.Index('ix_partner_offer_profile_available', 'card_user_id', 'is_available'),
        db.Index('ix_partner_offer_bank_available', 'bank_id', 'is_available'),
    )

    id = db.Column(db.Integer, primary_key=True)
    bank_id = db.Column(db.Integer, db.ForeignKey('bank.id'), nullable=False)
    card_user_id = db.Column(db.Integer, db.ForeignKey('card_user.id'), nullable=False)
    merchant_id = db.Column(db.Integer, db.ForeignKey('partner_merchant.id'))
    source_key = db.Column(db.String(255), nullable=False)
    source_external_id = db.Column(db.String(255))
    # Kept as an application-managed reference so the same migration works on
    # PostgreSQL and SQLite despite the offer/snapshot creation cycle.
    current_snapshot_id = db.Column(db.Integer)
    first_seen_at = db.Column(db.DateTime(timezone=True), nullable=False)
    last_seen_at = db.Column(db.DateTime(timezone=True), nullable=False)
    is_available = db.Column(db.Boolean, nullable=False, default=True)
    unavailable_at = db.Column(db.DateTime(timezone=True))


class PartnerOfferSnapshot(db.Model):
    __tablename__ = 'partner_offer_snapshot'
    __table_args__ = (
        db.UniqueConstraint(
            'offer_id',
            'content_hash',
            name='uq_partner_offer_snapshot_content',
        ),
        db.CheckConstraint(
            "benefit_kind IN ('cashback', 'discount', 'other')",
            name='ck_partner_offer_snapshot_benefit_kind',
        ),
        db.CheckConstraint(
            "rate_qualifier IN ('exact', 'up_to', 'from', 'unknown')",
            name='ck_partner_offer_snapshot_rate_qualifier',
        ),
        db.CheckConstraint(
            "details_status IN ('complete', 'preview_only', 'error')",
            name='ck_partner_offer_snapshot_details_status',
        ),
        db.Index('ix_partner_offer_snapshot_ends_at', 'ends_at'),
    )

    id = db.Column(db.Integer, primary_key=True)
    offer_id = db.Column(
        db.Integer,
        db.ForeignKey('partner_offer.id', ondelete='CASCADE'),
        nullable=False,
    )
    collected_at = db.Column(db.DateTime(timezone=True), nullable=False)
    details_collected_at = db.Column(db.DateTime(timezone=True))
    title = db.Column(db.String(500), nullable=False)
    description = db.Column(db.Text)
    benefit_kind = db.Column(db.String(16), nullable=False)
    rate_value = db.Column(db.Numeric(12, 4))
    rate_qualifier = db.Column(db.String(16), nullable=False)
    rate_label = db.Column(db.String(255))
    starts_at = db.Column(db.DateTime(timezone=True))
    ends_at = db.Column(db.DateTime(timezone=True))
    validity_label = db.Column(db.String(255))
    validity_precision = db.Column(db.String(16), nullable=False, default='unknown')
    preview_text = db.Column(db.Text)
    conditions = db.Column(db.Text)
    steps_json = db.Column(db.Text, nullable=False, default='[]')
    links_json = db.Column(db.Text, nullable=False, default='[]')
    requirements_json = db.Column(db.Text, nullable=False, default='[]')
    details_status = db.Column(db.String(16), nullable=False)
    details_error = db.Column(db.Text)
    source_url = db.Column(db.Text)
    icon_url = db.Column(db.Text)
    artwork_url = db.Column(db.Text)
    raw_json = db.Column(db.Text, nullable=False)
    content_hash = db.Column(db.String(64), nullable=False)


class PartnerOfferLimit(db.Model):
    __tablename__ = 'partner_offer_limit'
    __table_args__ = (
        db.CheckConstraint(
            "unit IN ('RUB', 'bonus', 'points', 'unknown')",
            name='ck_partner_offer_limit_unit',
        ),
        db.CheckConstraint(
            "scope IN ('purchase', 'month', 'campaign', 'unknown')",
            name='ck_partner_offer_limit_scope',
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    snapshot_id = db.Column(
        db.Integer,
        db.ForeignKey('partner_offer_snapshot.id', ondelete='CASCADE'),
        nullable=False,
    )
    limit_type = db.Column(db.String(32), nullable=False)
    value = db.Column(db.Numeric(14, 4))
    unit = db.Column(db.String(16), nullable=False)
    scope = db.Column(db.String(16), nullable=False)
    original_text = db.Column(db.Text, nullable=False)


class PartnerOfferPreference(db.Model):
    __tablename__ = 'partner_offer_preference'
    __table_args__ = (
        db.UniqueConstraint(
            'auth_user_id',
            'offer_id',
            name='uq_partner_offer_preference_user_offer',
        ),
        db.CheckConstraint(
            "rating IN ('interesting', 'undecided', 'hidden')",
            name='ck_partner_offer_preference_rating',
        ),
        db.Index('ix_partner_offer_preference_user_rating', 'auth_user_id', 'rating'),
    )

    id = db.Column(db.Integer, primary_key=True)
    auth_user_id = db.Column(
        db.Integer,
        db.ForeignKey('auth_user.id', ondelete='CASCADE'),
        nullable=False,
    )
    offer_id = db.Column(
        db.Integer,
        db.ForeignKey('partner_offer.id', ondelete='CASCADE'),
        nullable=False,
    )
    rating = db.Column(db.String(16), nullable=False, default='undecided')
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False)


class PartnerOfferHideRule(db.Model):
    __tablename__ = 'partner_offer_hide_rule'
    __table_args__ = (
        db.CheckConstraint(
            "scope IN ('offer', 'campaign', 'merchant_bank', 'merchant_all_banks')",
            name='ck_partner_offer_hide_rule_scope',
        ),
        db.Index('ix_partner_offer_hide_rule_user_active', 'auth_user_id', 'revoked_at'),
    )

    id = db.Column(db.Integer, primary_key=True)
    auth_user_id = db.Column(
        db.Integer,
        db.ForeignKey('auth_user.id', ondelete='CASCADE'),
        nullable=False,
    )
    scope = db.Column(db.String(32), nullable=False)
    offer_id = db.Column(db.Integer, db.ForeignKey('partner_offer.id', ondelete='CASCADE'))
    merchant_id = db.Column(db.Integer, db.ForeignKey('partner_merchant.id'))
    bank_id = db.Column(db.Integer, db.ForeignKey('bank.id'))
    campaign_key = db.Column(db.String(255))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    revoked_at = db.Column(db.DateTime(timezone=True))


class PartnerOfferAsset(db.Model):
    __tablename__ = 'partner_offer_asset'

    id = db.Column(db.Integer, primary_key=True)
    content_hash = db.Column(db.String(64), unique=True, nullable=False)
    mime_type = db.Column(db.String(127), nullable=False)
    storage_path = db.Column(db.Text, nullable=False)
    source_url = db.Column(db.Text)
    status = db.Column(db.String(32), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)


class PartnerOfferImportRun(db.Model):
    __tablename__ = 'partner_offer_import_run'
    __table_args__ = (
        db.CheckConstraint(
            "completeness IN ('complete', 'partial', 'unknown')",
            name='ck_partner_offer_import_run_completeness',
        ),
        db.Index(
            'ix_partner_offer_import_run_profile_collected',
            'card_user_id',
            'collected_at',
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    bank_id = db.Column(db.Integer, db.ForeignKey('bank.id'), nullable=False)
    card_user_id = db.Column(db.Integer, db.ForeignKey('card_user.id'), nullable=False)
    imported_by_id = db.Column(db.Integer, db.ForeignKey('auth_user.id'), nullable=False)
    collected_at = db.Column(db.DateTime(timezone=True), nullable=False)
    imported_at = db.Column(db.DateTime(timezone=True), nullable=False)
    preview_count = db.Column(db.Integer, nullable=False, default=0)
    details_count = db.Column(db.Integer, nullable=False, default=0)
    completeness = db.Column(db.String(16), nullable=False)
    errors_json = db.Column(db.Text, nullable=False, default='[]')
    collector_version = db.Column(db.String(64))
    source_hash = db.Column(db.String(64), nullable=False)


ROLE_LEVELS = {'viewer': 10, 'editor': 20, 'admin': 30}
PUBLIC_ENDPOINTS = {'health', 'ready', 'version', 'login', 'partner_offer_icon'}
AUTH_TOKEN_BYTES = 32
LOGIN_WINDOW = timedelta(minutes=15)
LOGIN_MAX_FAILURES = 5
PARTNER_ICON_HOSTS = {
    'alfaonline.servicecdn.ru',
    'avatars.mds.yandex.net',
    'cdn1.ozone.ru',
    'cdnweb.sberbank.ru',
    'fintech-frontend.s3.yandex.net',
    'h2.sbpvtb.ru',
    'imgproxy.cdn-tinkoff.ru',
    'storage-vtb.seller-hub.ru',
}
PARTNER_ICON_MAX_BYTES = 5 * 1024 * 1024
USERNAME_PATTERN = re.compile(r'^[a-z0-9][a-z0-9._-]{2,63}$')


def _normalize_username(value):
    username = str(value or '').strip().lower()
    if not USERNAME_PATTERN.fullmatch(username):
        raise ValueError(
            'Username must be 3-64 characters: a-z, 0-9, dot, dash or underscore'
        )
    return username


def _hash_password(password):
    if len(password) < 12:
        raise ValueError('Password must contain at least 12 characters')
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode('utf-8'),
        salt=salt,
        n=16384,
        r=8,
        p=1,
        dklen=32,
        maxmem=64 * 1024 * 1024,
    )
    return 'scrypt$16384$8$1${}${}'.format(
        base64.urlsafe_b64encode(salt).decode('ascii'),
        base64.urlsafe_b64encode(digest).decode('ascii'),
    )


def _verify_password(password, encoded):
    try:
        algorithm, n, r, p, salt_text, digest_text = encoded.split('$')
        if algorithm != 'scrypt':
            return False
        expected = base64.urlsafe_b64decode(digest_text.encode('ascii'))
        actual = hashlib.scrypt(
            password.encode('utf-8'),
            salt=base64.urlsafe_b64decode(salt_text.encode('ascii')),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
            maxmem=64 * 1024 * 1024,
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def _token_digest(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _login_attempt_key(username):
    remote_address = request.remote_addr or 'unknown'
    return hashlib.sha256(f'{username}\0{remote_address}'.encode('utf-8')).hexdigest()


def _required_role():
    if request.path.startswith(('/api/auth/users', '/api/admin/')):
        return 'admin'
    if request.path in ('/api/auth/me', '/api/auth/logout'):
        return 'viewer'
    if request.path.startswith('/api/partner-offers/') and (
        request.path.endswith('/preference')
        or request.path.startswith('/api/partner-offers/hide-rules')
    ):
        return 'viewer'
    if request.path.startswith(('/api/subscriptions', '/api/payments', '/api/promos')):
        # Subscriptions, planned payments and promo codes are personal
        # resources and every query below is scoped to the authenticated
        # user, so viewers may manage their own records.
        return 'viewer'
    if request.path.startswith('/api/card-balances/'):
        # Mapping lists every ZenMoney account and changes links; refresh calls
        # ZenMoney on demand. Plain GET /api/card-balances stays viewer.
        return 'editor'
    if request.method in ('GET', 'HEAD'):
        return 'viewer'
    if request.path.startswith(('/api/banks', '/api/users', '/api/cards')):
        return 'admin'
    return 'editor'


@app.before_request
def authenticate_request():
    if request.method == 'OPTIONS' or request.endpoint in PUBLIC_ENDPOINTS:
        return None

    header = request.headers.get('Authorization', '')
    scheme, separator, token = header.partition(' ')
    if not separator or scheme.lower() != 'bearer' or not token:
        return jsonify({'error': 'Authentication required'}), 401

    session = AuthSession.query.filter_by(token_digest=_token_digest(token)).first()
    now = _utc_now()
    if session is None or _as_utc(session.expires_at) <= now:
        if session is not None:
            db.session.delete(session)
            db.session.commit()
        return jsonify({'error': 'Session expired'}), 401

    user = db.session.get(AuthUser, session.user_id)
    if user is None or not user.auth_enabled or user.role not in ROLE_LEVELS:
        return jsonify({'error': 'Authentication required'}), 401

    required_role = _required_role()
    if ROLE_LEVELS[user.role] < ROLE_LEVELS[required_role]:
        return jsonify({'error': 'Insufficient permissions'}), 403

    g.auth_user = user
    g.auth_session = session

    # Sliding expiration keeps regularly used installations signed in without
    # keeping abandoned sessions alive forever. Refresh at most twice per TTL.
    session_ttl = timedelta(hours=app.config['CASHFLOW_SESSION_TTL_HOURS'])
    if _as_utc(session.expires_at) - now < session_ttl / 2:
        session.expires_at = now + session_ttl
        db.session.commit()
    return None


@app.after_request
def expose_session_expiration(response):
    session = getattr(g, 'auth_session', None)
    if session is not None:
        response.headers['X-CashFlow-Session-Expires-At'] = (
            _as_utc(session.expires_at).isoformat()
        )
    return response


@app.get('/health')
def health():
    return jsonify({'status': 'healthy'})


@app.get('/ready')
def ready():
    db.session.execute(text('SELECT 1'))
    return jsonify({'status': 'ready'})


@app.get('/version')
def version():
    return jsonify({
        'version': os.environ.get('APP_VERSION', 'dev'),
        'build_date': os.environ.get('BUILD_DATE', 'unknown'),
    })


@app.post('/api/auth/login')
def login():
    if not request.is_json:
        return jsonify({'error': 'JSON request required'}), 415
    payload = request.get_json(silent=True) or {}
    try:
        username = _normalize_username(payload.get('username'))
    except ValueError:
        username = str(payload.get('username') or '').strip().lower()[:64]
    password = payload.get('password')
    if not isinstance(password, str):
        password = ''

    attempt_key = _login_attempt_key(username)
    attempt = AuthLoginAttempt.query.filter_by(key_digest=attempt_key).first()
    now = _utc_now()
    if attempt is not None and attempt.blocked_until is not None:
        if _as_utc(attempt.blocked_until) > now:
            return jsonify({'error': 'Too many login attempts. Try again later'}), 429
        db.session.delete(attempt)
        db.session.flush()
        attempt = None

    user = AuthUser.query.filter_by(username=username).first()
    password_matches = False
    if user is not None:
        password_matches = _verify_password(password, user.password_hash)
    else:
        hashlib.scrypt(
            password.encode('utf-8'),
            salt=b'cashflow-invalid',
            n=16384,
            r=8,
            p=1,
            dklen=32,
            maxmem=64 * 1024 * 1024,
        )

    if user is None or not password_matches or not user.auth_enabled:
        if attempt is None:
            attempt = AuthLoginAttempt(
                key_digest=attempt_key,
                failed_count=0,
                window_started_at=now,
            )
            db.session.add(attempt)
        elif now - _as_utc(attempt.window_started_at) >= LOGIN_WINDOW:
            attempt.failed_count = 0
            attempt.window_started_at = now
        attempt.failed_count += 1
        if attempt.failed_count >= LOGIN_MAX_FAILURES:
            attempt.blocked_until = now + LOGIN_WINDOW
        db.session.commit()
        return jsonify({'error': 'Invalid username or password'}), 401

    if attempt is not None:
        db.session.delete(attempt)
    token = secrets.token_urlsafe(AUTH_TOKEN_BYTES)
    expires_at = now + timedelta(hours=app.config['CASHFLOW_SESSION_TTL_HOURS'])
    session = AuthSession(
        token_digest=_token_digest(token),
        user_id=user.id,
        created_at=now,
        expires_at=expires_at,
    )
    db.session.add(session)
    db.session.commit()
    return jsonify({
        'access_token': token,
        'token_type': 'Bearer',
        'expires_at': expires_at.isoformat(),
        'user': user.to_dict(),
    })


@app.get('/api/auth/me')
def current_auth_user():
    return jsonify(g.auth_user.to_dict())


@app.post('/api/auth/logout')
def logout():
    db.session.delete(g.auth_session)
    db.session.commit()
    return '', 204


@app.route('/api/auth/users', methods=['GET', 'POST'])
def auth_users():
    if request.method == 'GET':
        users = AuthUser.query.order_by(AuthUser.username).all()
        return jsonify([user.to_dict() for user in users])

    payload = request.get_json(silent=True) or {}
    try:
        username = _normalize_username(payload.get('username'))
        role = payload.get('role', 'viewer')
        if role not in ROLE_LEVELS:
            raise ValueError('Invalid role')
        password_hash = _hash_password(str(payload.get('password') or ''))
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    if AuthUser.query.filter_by(username=username).first() is not None:
        return jsonify({'error': 'Username already exists'}), 409
    now = _utc_now()
    user = AuthUser(
        username=username,
        password_hash=password_hash,
        role=role,
        auth_enabled=bool(payload.get('auth_enabled', True)),
        created_at=now,
        updated_at=now,
    )
    db.session.add(user)
    db.session.commit()
    return jsonify(user.to_dict()), 201


@app.put('/api/auth/users/<int:user_id>')
def update_auth_user(user_id):
    user = db.session.get(AuthUser, user_id)
    if user is None:
        return jsonify({'error': 'Authentication user not found'}), 404
    payload = request.get_json(silent=True) or {}
    try:
        if 'username' in payload:
            username = _normalize_username(payload['username'])
            duplicate = AuthUser.query.filter(
                AuthUser.username == username,
                AuthUser.id != user.id,
            ).first()
            if duplicate is not None:
                return jsonify({'error': 'Username already exists'}), 409
            user.username = username
        if 'role' in payload:
            if payload['role'] not in ROLE_LEVELS:
                raise ValueError('Invalid role')
            user.role = payload['role']
        if 'password' in payload and payload['password']:
            user.password_hash = _hash_password(str(payload['password']))
        if 'auth_enabled' in payload:
            user.auth_enabled = bool(payload['auth_enabled'])
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    user.updated_at = _utc_now()
    AuthSession.query.filter_by(user_id=user.id).delete()
    db.session.commit()
    return jsonify(user.to_dict())


@app.cli.command('list-auth-users')
def list_auth_users_command():
    for user in AuthUser.query.order_by(AuthUser.username):
        click.echo(f'{user.id}\t{user.username}\t{user.role}\t{user.auth_enabled}')


@app.cli.command('set-auth-user')
@click.argument('username')
@click.option('--role', type=click.Choice(tuple(ROLE_LEVELS)), default='admin')
@click.password_option(confirmation_prompt=True)
def set_auth_user_command(username, role, password):
    normalized = _normalize_username(username)
    password_hash = _hash_password(password)
    now = _utc_now()
    user = AuthUser.query.filter_by(username=normalized).first()
    if user is None:
        user = AuthUser(
            username=normalized,
            created_at=now,
        )
        db.session.add(user)
    user.password_hash = password_hash
    user.role = role
    user.auth_enabled = True
    user.updated_at = now
    db.session.flush()
    AuthSession.query.filter_by(user_id=user.id).delete()
    db.session.commit()
    click.echo(f'Authentication enabled for {normalized} with role {role}.')


@app.cli.command('seed-development')
@click.option('--admin-username', default='devadmin', show_default=True)
@click.option(
    '--reset',
    is_flag=True,
    help='Delete all existing DEV data before creating the canonical dataset.',
)
@click.option(
    '--reference-date',
    type=click.DateTime(formats=['%Y-%m-%d']),
    help='Date used to choose the initial cashback month (YYYY-MM-DD).',
)
def seed_development_command(admin_username, reset, reference_date):
    database_name = db.engine.url.database
    if database_name != 'cashflow_dev':
        raise click.ClickException(
            f'Refusing to seed database {database_name!r}; expected "cashflow_dev".'
        )

    password = None
    if db.session.query(AuthUser).count() == 0:
        password = os.environ.get('CASHFLOW_DEV_ADMIN_PASSWORD')
        if password is None:
            password = click.prompt(
                'DEV admin password',
                hide_input=True,
                confirmation_prompt=True,
            )

    from development_seed import SeedDataExistsError, seed_development_data

    try:
        counts = seed_development_data(
            admin_username,
            password,
            reset=reset,
            reference_date=reference_date.date() if reference_date else None,
        )
    except (SeedDataExistsError, ValueError) as error:
        raise click.ClickException(str(error)) from error

    click.echo(
        'Development dataset created: '
        + ', '.join(f'{name}={value}' for name, value in counts.items())
    )

# Роуты для банков
BANK_ICON_KEYS = {'generic', 'tbank', 'alfa', 'vtb', 'sber', 'yandex', 'ozon'}
USER_ICON_KEYS = {'boy', 'girl', 'person', 'family'}
with open(os.path.join(os.path.dirname(__file__), 'data', 'user_emoji_keys.json'),
          encoding='utf-8') as _emoji_catalogue:
    USER_ICON_KEYS.update(json.load(_emoji_catalogue))


def _icon_key(payload, allowed, default):
    value = payload.get('icon_key', default)
    if not isinstance(value, str) or value not in allowed:
        raise ValueError('Unsupported icon_key')
    return value


@app.route('/api/banks', methods=['GET', 'POST'])
def banks():
    if request.method == 'POST':
        data = request.json
        if 'name' not in data:
            return jsonify({'error': 'Bank name is required'}), 400

        try:
            icon_key = _icon_key(data, BANK_ICON_KEYS, 'generic')
            bank_key = validated_bank_key(data.get('bank_key', bank_key_for_name(data['name'])))
        except ValueError as error:
            return jsonify({'error': str(error)}), 400
        if bank_key and Bank.query.filter_by(bank_key=bank_key).first():
            return jsonify({'error': 'Bank integration key is already configured'}), 409
        bank = Bank(
            bank_key=bank_key,
            name=data['name'],
            description=data.get('description'),
            icon_key=icon_key,
        )
        db.session.add(bank)
        db.session.commit()
        return jsonify(bank.to_dict()), 201

    banks = Bank.query.all()
    return jsonify([bank.to_dict() for bank in banks])


@app.route('/api/banks/<int:bank_id>', methods=['GET', 'PUT', 'DELETE'])
def bank_detail(bank_id):
    bank = db.session.get(Bank, bank_id)
    if bank is None:
        return jsonify({'error': 'Bank not found'}), 404
    if request.method == 'GET':
        return jsonify(bank.to_dict())
    if request.method == 'DELETE':
        db.session.delete(bank)
        db.session.commit()
        return '', 204

    data = request.get_json(silent=True) or {}
    try:
        bank_key = validated_bank_key(data.get('bank_key', bank.bank_key))
        if bank_key and Bank.query.filter(Bank.bank_key == bank_key, Bank.id != bank.id).first():
            return jsonify({'error': 'Bank integration key is already configured'}), 409
        if 'icon_key' in data:
            bank.icon_key = _icon_key(data, BANK_ICON_KEYS, bank.icon_key)
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    bank.bank_key = bank_key
    if 'name' in data:
        bank.name = data['name']
    if 'description' in data:
        bank.description = data['description']
    db.session.commit()
    return jsonify(bank.to_dict())


# Роуты для владельцев карт
@app.route('/api/users', methods=['GET', 'POST'])
def users():
    if request.method == 'POST':
        data = request.json
        if 'name' not in data:
            return jsonify({'error': 'Name is required'}), 400

        try:
            icon_key = _icon_key(data, USER_ICON_KEYS, 'boy')
        except ValueError as error:
            return jsonify({'error': str(error)}), 400
        user = CardUser(name=data['name'], icon_key=icon_key)
        db.session.add(user)
        db.session.commit()
        return jsonify(user.to_dict()), 201

    users = CardUser.query.all()
    return jsonify([user.to_dict() for user in users])


@app.route('/api/users/<int:user_id>', methods=['GET', 'PUT', 'DELETE'])
def user_detail(user_id):
    user = db.session.get(CardUser, user_id)
    if user is None:
        return jsonify({'error': 'User not found'}), 404
    if request.method == 'GET':
        return jsonify(user.to_dict())
    if request.method == 'DELETE':
        db.session.delete(user)
        db.session.commit()
        return '', 204

    data = request.get_json(silent=True) or {}
    try:
        if 'icon_key' in data:
            user.icon_key = _icon_key(data, USER_ICON_KEYS, user.icon_key)
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    if 'name' in data:
        user.name = data['name']
    db.session.commit()
    return jsonify(user.to_dict())


# Роуты для банковских карт
@app.route('/api/cards', methods=['GET', 'POST'])
def cards():
    if request.method == 'POST':
        data = request.json

        # Валидация обязательных полей
        required_fields = ['payment_system', 'card_type', 'last_four_digits', 'bank_id', 'user_id']
        if not all(field in data for field in required_fields):
            return jsonify({'error': 'Missing required fields'}), 400

        # Проверка формата последних 4 цифр
        if len(data['last_four_digits']) != 4 or not data['last_four_digits'].isdigit():
            return jsonify({'error': 'Last four digits must be exactly 4 digits'}), 400

        # Проверка существования банка и пользователя
        if not db.session.get(Bank, data['bank_id']):
            return jsonify({'error': 'Bank not found'}), 404
        if not db.session.get(CardUser, data['user_id']):
            return jsonify({'error': 'User not found'}), 404

        # Создание новой карты
        new_card = BankCard(
            payment_system=data['payment_system'],
            card_type=data['card_type'],
            last_four_digits=data['last_four_digits'],
            bank_id=data['bank_id'],
            user_id=data['user_id'],
            is_active=data.get('is_active', True),
            max_cashback_categories=data.get('max_cashback_categories', 4)
        )

        db.session.add(new_card)
        db.session.commit()
        return jsonify(new_card.to_dict()), 201

    # GET запрос - список всех карт
    cards = db.session.execute(select(BankCard)).scalars().all()
    return jsonify([card.to_dict() for card in cards])


@app.route('/api/cards/<int:card_id>', methods=['GET', 'PUT', 'DELETE'])
def card_detail(card_id):
    card = db.session.get(BankCard, card_id)
    if not card:
        return jsonify({'error': 'Card not found'}), 404

    if request.method == 'GET':
        return jsonify(card.to_dict())

    elif request.method == 'PUT':
        data = request.json

        # Валидация обновляемых полей
        if 'last_four_digits' in data:
            if len(data['last_four_digits']) != 4 or not data['last_four_digits'].isdigit():
                return jsonify({'error': 'Last four digits must be exactly 4 digits'}), 400
            card.last_four_digits = data['last_four_digits']

        if 'bank_id' in data:
            if not db.session.get(Bank, data['bank_id']):
                return jsonify({'error': 'Bank not found'}), 404
            card.bank_id = data['bank_id']

        if 'user_id' in data:
            if not db.session.get(CardUser, data['user_id']):
                return jsonify({'error': 'User not found'}), 404
            card.user_id = data['user_id']

        if 'payment_system' in data:
            card.payment_system = data['payment_system']

        if 'card_type' in data:
            card.card_type = data['card_type']

        if 'is_active' in data:
            card.is_active = data['is_active']

        if 'max_cashback_categories' in data:
            card.max_cashback_categories = data['max_cashback_categories']

        db.session.commit()
        return jsonify(card.to_dict())

    elif request.method == 'DELETE':
        CardZenmoneyLink.query.filter_by(card_id=card.id).delete()
        db.session.delete(card)
        db.session.commit()
        return '', 204


# Роуты для категорий кешбека
@app.route('/api/cashback', methods=['GET', 'POST'])
def cashback_categories():
    if request.method == 'POST':
        try:
            values = validate_cashback_payload(request.get_json(silent=True))
        except ValueError as error:
            return jsonify({'error': str(error)}), 400
        if not db.session.get(BankCard, values['card_id']):
            return jsonify({'error': 'Card not found'}), 404
        new_category = CashbackCategory(**values)

        db.session.add(new_category)
        db.session.commit()
        return jsonify(new_category.to_dict()), 201

    categories = CashbackCategory.query.all()
    return jsonify([category.to_dict() for category in categories])


@app.route('/api/cashback/<int:category_id>', methods=['GET', 'PUT', 'DELETE'])
def cashback_category_detail(category_id):
    category = db.session.get(CashbackCategory, category_id)
    if category is None:
        return jsonify({'error': 'Cashback category not found'}), 404

    if request.method == 'GET':
        return jsonify(category.to_dict())

    elif request.method == 'PUT':
        try:
            values = validate_cashback_payload(request.get_json(silent=True), category)
        except ValueError as error:
            return jsonify({'error': str(error)}), 400
        if 'card_id' in values and not db.session.get(BankCard, values['card_id']):
            return jsonify({'error': 'Card not found'}), 404
        # Validate before changing ORM state or invalidating bank evidence.
        if any(key in values and values[key] != getattr(category, key) for key in (
            'name', 'start_date', 'end_date', 'cashback_percent', 'card_id',
            'category_type', 'is_selected',
        )):
            category.is_bank_confirmed = False
        for key, value in values.items():
            setattr(category, key, value)

        db.session.commit()
        return jsonify(category.to_dict())

    elif request.method == 'DELETE':
        db.session.delete(category)
        db.session.commit()
        return jsonify({'message': 'Cashback category deleted successfully'}), 200


def _business_today():
    """Today's civil date in Europe/Moscow; tests replace this hook."""
    return _business_today_moscow()


SUBSCRIPTION_KINDS = {'subscription', 'trial'}
SUBSCRIPTION_INTERVAL_UNITS = {'day', 'week', 'month', 'year'}


def _subscription_date(value, field_name):
    if not isinstance(value, str):
        raise ValueError(f'{field_name} must be a date in YYYY-MM-DD format')
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f'{field_name} must be a date in YYYY-MM-DD format') from error
    if value != parsed.isoformat():
        raise ValueError(f'{field_name} must be a date in YYYY-MM-DD format')
    return parsed


def _subscription_amount(value, field_name='expected_amount'):
    if isinstance(value, bool) or value is None:
        raise ValueError(f'{field_name} must be a positive amount with at most 2 decimals')
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise ValueError(
            f'{field_name} must be a positive amount with at most 2 decimals'
        ) from error
    if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -2:
        raise ValueError(f'{field_name} must be a positive amount with at most 2 decimals')
    if amount > Decimal('9999999999999999.99'):
        raise ValueError(f'{field_name} is too large')
    return amount.quantize(Decimal('0.01'))


def _subscription_currency(value, field_name='currency'):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z]{3}', value.strip()):
        raise ValueError(f'{field_name} must be a 3-letter currency code')
    return value.strip().upper()


def _subscription_interval(value):
    if not isinstance(value, dict):
        raise ValueError('billing_interval must contain count and unit')
    count = value.get('count')
    unit = value.get('unit')
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 1000:
        raise ValueError('billing_interval.count must be an integer from 1 to 1000')
    if unit not in SUBSCRIPTION_INTERVAL_UNITS:
        raise ValueError('billing_interval.unit must be day, week, month, or year')
    return count, unit


def _subscription_reminder_days(value, *, kind, interval_count, interval_unit):
    if value is None:
        if kind == 'trial':
            return [3, 1]
        if interval_unit == 'year' or (
            interval_unit == 'month' and interval_count >= 12
        ):
            return [30, 7, 1]
        return [7, 1]
    if not isinstance(value, list) or any(
        isinstance(day, bool) or not isinstance(day, int) or not 0 <= day <= 3650
        for day in value
    ):
        raise ValueError('reminder_days must be a list of integers from 0 to 3650')
    if len(value) > 20:
        raise ValueError('reminder_days cannot contain more than 20 values')
    return sorted(set(value), reverse=True)


def _subscription_card(card_id, field_name='card_id'):
    if isinstance(card_id, bool) or not isinstance(card_id, int):
        raise ValueError(f'{field_name} must be an integer')
    card = db.session.get(BankCard, card_id)
    if card is None:
        raise LookupError('Card not found')
    return card


def _add_subscription_interval(start, count, unit):
    if unit == 'day':
        return start + timedelta(days=count)
    if unit == 'week':
        return start + timedelta(weeks=count)
    months = count if unit == 'month' else count * 12
    month_index = start.month - 1 + months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _money_json(value):
    return format(Decimal(value), '.2f')


def _subscription_payment_to_dict(payment):
    return {
        'id': payment.id,
        'amount': _money_json(payment.amount),
        'currency': payment.currency,
        'card_id': payment.card_id,
        'paid_at': payment.paid_at.isoformat(),
        'created_at': _iso_datetime(payment.created_at),
    }


def _subscription_period_to_dict(period):
    return {
        'id': period.id,
        'started_at': _iso_datetime(period.started_at),
        'ended_at': _iso_datetime(period.ended_at),
    }


def _subscription_to_dict(subscription, *, include_history=False):
    last_payment = SubscriptionPayment.query.filter_by(
        subscription_id=subscription.id
    ).order_by(
        SubscriptionPayment.paid_at.desc(),
        SubscriptionPayment.id.desc(),
    ).first()
    result = {
        'id': subscription.id,
        'name': subscription.name,
        'kind': subscription.kind,
        'expected_amount': _money_json(subscription.expected_amount),
        'currency': subscription.currency,
        'card_id': subscription.card_id,
        'billing_interval': {
            'count': subscription.billing_interval_count,
            'unit': subscription.billing_interval_unit,
        },
        'next_payment_date': subscription.next_payment_date.isoformat(),
        'reminder_days': json.loads(subscription.reminder_days_json),
        'is_archived': subscription.archived_at is not None,
        'archived_at': _iso_datetime(subscription.archived_at),
        'created_at': _iso_datetime(subscription.created_at),
        'updated_at': _iso_datetime(subscription.updated_at),
        'last_payment': (
            _subscription_payment_to_dict(last_payment) if last_payment else None
        ),
    }
    if include_history:
        payments = SubscriptionPayment.query.filter_by(
            subscription_id=subscription.id
        ).order_by(
            SubscriptionPayment.paid_at.desc(),
            SubscriptionPayment.id.desc(),
        ).all()
        periods = SubscriptionActivePeriod.query.filter_by(
            subscription_id=subscription.id
        ).order_by(SubscriptionActivePeriod.started_at).all()
        result['payments'] = [
            _subscription_payment_to_dict(payment) for payment in payments
        ]
        result['active_periods'] = [
            _subscription_period_to_dict(period) for period in periods
        ]
    return result


def _owned_subscription(subscription_id):
    return Subscription.query.filter_by(
        id=subscription_id,
        auth_user_id=g.auth_user.id,
    ).first()


def _subscription_json_payload():
    if not request.is_json:
        return None, (jsonify({'error': 'JSON request required'}), 415)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return None, (jsonify({'error': 'JSON object required'}), 400)
    return payload, None


@app.route('/api/subscriptions', methods=['GET', 'POST'])
def subscriptions():
    if request.method == 'GET':
        status = request.args.get('status', 'active')
        if status not in {'active', 'archived', 'all'}:
            return jsonify({'error': 'status must be active, archived, or all'}), 400
        query = Subscription.query.filter_by(auth_user_id=g.auth_user.id)
        if status == 'active':
            query = query.filter(Subscription.archived_at.is_(None))
        elif status == 'archived':
            query = query.filter(Subscription.archived_at.is_not(None))
        items = query.order_by(
            Subscription.next_payment_date,
            Subscription.name,
        ).all()
        return jsonify({
            'items': [_subscription_to_dict(item) for item in items],
            'total': len(items),
        })

    payload, error_response = _subscription_json_payload()
    if error_response:
        return error_response
    try:
        name = payload.get('name')
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
            raise ValueError('name must contain 1 to 200 characters')
        kind = payload.get('kind', 'subscription')
        if kind not in SUBSCRIPTION_KINDS:
            raise ValueError('kind must be subscription or trial')
        amount = _subscription_amount(payload.get('expected_amount'))
        currency = _subscription_currency(payload.get('currency'))
        card = _subscription_card(payload.get('card_id'))
        interval_count, interval_unit = _subscription_interval(
            payload.get('billing_interval')
        )
        reminders = _subscription_reminder_days(
            payload.get('reminder_days'),
            kind=kind,
            interval_count=interval_count,
            interval_unit=interval_unit,
        )
        last_payload = payload.get('last_payment')
        if last_payload is not None and not isinstance(last_payload, dict):
            raise ValueError('last_payment must be an object')
        last_paid_at = None
        last_amount = None
        last_currency = None
        last_card = None
        if last_payload is not None:
            last_paid_at = _subscription_date(last_payload.get('paid_at'), 'last_payment.paid_at')
            if last_paid_at > _business_today():
                raise ValueError('last_payment.paid_at cannot be in the future')
            last_amount = _subscription_amount(
                last_payload.get('amount', amount),
                'last_payment.amount',
            )
            last_currency = _subscription_currency(
                last_payload.get('currency', currency),
                'last_payment.currency',
            )
            last_card = _subscription_card(
                last_payload.get('card_id', card.id),
                'last_payment.card_id',
            )
        explicit_next = payload.get('next_payment_date')
        if explicit_next is not None:
            next_payment_date = _subscription_date(
                explicit_next,
                'next_payment_date',
            )
        elif last_paid_at is not None:
            next_payment_date = _add_subscription_interval(
                last_paid_at,
                interval_count,
                interval_unit,
            )
        else:
            raise ValueError('next_payment_date or last_payment is required')
    except LookupError as error:
        return jsonify({'error': str(error)}), 404
    except ValueError as error:
        return jsonify({'error': str(error)}), 400

    now = _utc_now()
    subscription = Subscription(
        auth_user_id=g.auth_user.id,
        name=name.strip(),
        kind=kind,
        expected_amount=amount,
        currency=currency,
        card_id=card.id,
        billing_interval_count=interval_count,
        billing_interval_unit=interval_unit,
        next_payment_date=next_payment_date,
        reminder_days_json=json.dumps(reminders),
        created_at=now,
        updated_at=now,
    )
    db.session.add(subscription)
    db.session.flush()
    db.session.add(SubscriptionActivePeriod(subscription_id=subscription.id, started_at=now))
    if last_paid_at is not None:
        db.session.add(SubscriptionPayment(
            subscription_id=subscription.id,
            amount=last_amount,
            currency=last_currency,
            card_id=last_card.id,
            paid_at=last_paid_at,
            created_at=now,
        ))
    db.session.commit()
    return jsonify(_subscription_to_dict(subscription, include_history=True)), 201


@app.route('/api/subscriptions/<int:subscription_id>', methods=['GET', 'PUT'])
def subscription_detail(subscription_id):
    subscription = _owned_subscription(subscription_id)
    if subscription is None:
        return jsonify({'error': 'Subscription not found'}), 404
    if request.method == 'GET':
        return jsonify(_subscription_to_dict(subscription, include_history=True))

    payload, error_response = _subscription_json_payload()
    if error_response:
        return error_response
    try:
        if 'name' in payload:
            name = payload['name']
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
                raise ValueError('name must contain 1 to 200 characters')
            subscription.name = name.strip()
        if 'kind' in payload:
            if payload['kind'] not in SUBSCRIPTION_KINDS:
                raise ValueError('kind must be subscription or trial')
            subscription.kind = payload['kind']
        if 'expected_amount' in payload:
            subscription.expected_amount = _subscription_amount(payload['expected_amount'])
        if 'currency' in payload:
            subscription.currency = _subscription_currency(payload['currency'])
        if 'card_id' in payload:
            subscription.card_id = _subscription_card(payload['card_id']).id
        if 'billing_interval' in payload:
            count, unit = _subscription_interval(payload['billing_interval'])
            subscription.billing_interval_count = count
            subscription.billing_interval_unit = unit
        if 'next_payment_date' in payload:
            subscription.next_payment_date = _subscription_date(
                payload['next_payment_date'],
                'next_payment_date',
            )
        if 'reminder_days' in payload:
            reminders = _subscription_reminder_days(
                payload['reminder_days'],
                kind=subscription.kind,
                interval_count=subscription.billing_interval_count,
                interval_unit=subscription.billing_interval_unit,
            )
            subscription.reminder_days_json = json.dumps(reminders)
    except LookupError as error:
        return jsonify({'error': str(error)}), 404
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    subscription.updated_at = _utc_now()
    db.session.commit()
    return jsonify(_subscription_to_dict(subscription, include_history=True))


@app.post('/api/subscriptions/<int:subscription_id>/archive')
def archive_subscription(subscription_id):
    subscription = _owned_subscription(subscription_id)
    if subscription is None:
        return jsonify({'error': 'Subscription not found'}), 404
    if subscription.archived_at is not None:
        return jsonify({'error': 'Subscription is already archived'}), 409
    now = _utc_now()
    current_period = SubscriptionActivePeriod.query.filter_by(
        subscription_id=subscription.id,
        ended_at=None,
    ).order_by(SubscriptionActivePeriod.started_at.desc()).first()
    if current_period is not None:
        current_period.ended_at = now
    subscription.archived_at = now
    subscription.updated_at = now
    db.session.commit()
    return jsonify(_subscription_to_dict(subscription, include_history=True))


@app.post('/api/subscriptions/<int:subscription_id>/restore')
def restore_subscription(subscription_id):
    subscription = _owned_subscription(subscription_id)
    if subscription is None:
        return jsonify({'error': 'Subscription not found'}), 404
    if subscription.archived_at is None:
        return jsonify({'error': 'Subscription is already active'}), 409
    payload, error_response = _subscription_json_payload()
    if error_response:
        return error_response
    try:
        subscription.next_payment_date = _subscription_date(
            payload.get('next_payment_date'),
            'next_payment_date',
        )
        if 'card_id' in payload:
            subscription.card_id = _subscription_card(payload['card_id']).id
        if 'expected_amount' in payload:
            subscription.expected_amount = _subscription_amount(payload['expected_amount'])
        if 'currency' in payload:
            subscription.currency = _subscription_currency(payload['currency'])
    except LookupError as error:
        return jsonify({'error': str(error)}), 404
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    now = _utc_now()
    subscription.archived_at = None
    subscription.updated_at = now
    db.session.add(SubscriptionActivePeriod(subscription_id=subscription.id, started_at=now))
    db.session.commit()
    return jsonify(_subscription_to_dict(subscription, include_history=True))


@app.post('/api/subscriptions/<int:subscription_id>/payments')
def confirm_subscription_payment(subscription_id):
    subscription = _owned_subscription(subscription_id)
    if subscription is None:
        return jsonify({'error': 'Subscription not found'}), 404
    if subscription.archived_at is not None:
        return jsonify({'error': 'Archived subscription cannot accept payments'}), 409
    payload, error_response = _subscription_json_payload()
    if error_response:
        return error_response
    try:
        paid_at = _subscription_date(payload.get('paid_at'), 'paid_at')
        if paid_at > _business_today():
            raise ValueError('paid_at cannot be in the future')
        amount = _subscription_amount(
            payload.get('amount', subscription.expected_amount),
            'amount',
        )
        currency = _subscription_currency(
            payload.get('currency', subscription.currency),
        )
        card = _subscription_card(payload.get('card_id', subscription.card_id))
    except LookupError as error:
        return jsonify({'error': str(error)}), 404
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    duplicate = SubscriptionPayment.query.filter_by(
        subscription_id=subscription.id,
        paid_at=paid_at,
    ).first()
    if duplicate is not None:
        return jsonify({'error': 'Payment for this date already exists'}), 409
    now = _utc_now()
    payment = SubscriptionPayment(
        subscription_id=subscription.id,
        amount=amount,
        currency=currency,
        card_id=card.id,
        paid_at=paid_at,
        created_at=now,
    )
    subscription.expected_amount = amount
    subscription.currency = currency
    subscription.card_id = card.id
    subscription.next_payment_date = _add_subscription_interval(
        paid_at,
        subscription.billing_interval_count,
        subscription.billing_interval_unit,
    )
    subscription.updated_at = now
    db.session.add(payment)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        duplicate = SubscriptionPayment.query.filter_by(
            subscription_id=subscription.id,
            paid_at=paid_at,
        ).first()
        if duplicate is not None:
            return jsonify({'error': 'Payment for this date already exists'}), 409
        raise
    return jsonify(_subscription_to_dict(subscription, include_history=True)), 201


# Planned payments: recurring obligations anchored to a due day ("by the 25th
# every month") and one-off obligations ("once, by 13 November").

PLANNED_PAYMENT_KINDS = {'recurring', 'one_off'}
PLANNED_PAYMENT_DEFAULT_REMINDERS = [1]
PLANNED_PAYMENT_UPCOMING_MAX_DAYS = 732
PLANNED_PAYMENT_UPCOMING_LIMIT = 5000


def _planned_payment_name(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 200:
        raise ValueError('name must contain 1 to 200 characters')
    return value.strip()


def _planned_payment_note(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('note must be a string or null')
    value = value.strip()
    if len(value) > 2000:
        raise ValueError('note cannot exceed 2000 characters')
    return value or None


def _planned_payment_mcc(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or not MCC_PATTERN.fullmatch(value.strip()):
        raise ValueError('mcc_code must contain exactly four digits or be null')
    return value.strip()


def _planned_payment_card(card_id, field_name='card_id'):
    if card_id is None:
        return None
    return _subscription_card(card_id, field_name).id


def _planned_payment_interval(kind, value):
    if kind == 'one_off':
        if value is not None:
            raise ValueError('one-off payments cannot have an interval')
        return None, None
    if not isinstance(value, dict):
        raise ValueError('interval must contain count and unit')
    count = value.get('count')
    unit = value.get('unit')
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 1000:
        raise ValueError('interval.count must be an integer from 1 to 1000')
    if unit not in payment_schedule.INTERVAL_UNITS:
        raise ValueError('interval.unit must be day, week, month, or year')
    return count, unit


def _planned_payment_reminders(value):
    if value is None:
        return list(PLANNED_PAYMENT_DEFAULT_REMINDERS)
    # Validation is shared with subscriptions; defaults never apply here.
    return _subscription_reminder_days(
        value, kind='payment', interval_count=1, interval_unit='month',
    )


def _planned_payment_anchor(kind, count, unit, next_due, anchor, *, explicit):
    """Resolve the schedule anchor for a (possibly changed) next due date.

    An explicit anchor must precede next_due and next_due must lie on its
    schedule. An inherited anchor that no longer fits is replaced by next_due.
    """
    if kind == 'one_off' or anchor is None:
        return next_due
    if anchor > next_due:
        if explicit:
            raise ValueError('anchor_date cannot be later than next_due_date')
        return next_due
    if payment_schedule.is_occurrence(anchor, count, unit, next_due):
        return anchor
    if explicit:
        raise ValueError('next_due_date must fall on the schedule anchored at anchor_date')
    return next_due


def _planned_payment_record_to_dict(record):
    return {
        'id': record.id,
        'payment_id': record.payment_id,
        'due_date': record.due_date.isoformat(),
        'paid_at': record.paid_at.isoformat(),
        'amount': _money_json(record.amount),
        'currency': record.currency,
        'card_id': record.card_id,
        'created_at': _iso_datetime(record.created_at),
    }


def _planned_payment_records(payment):
    return PlannedPaymentRecord.query.filter_by(payment_id=payment.id).order_by(
        PlannedPaymentRecord.due_date.desc(),
        PlannedPaymentRecord.id.desc(),
    )


def _planned_payment_card_suggestion(payment):
    """Best card for an open payment with an MCC on its due date (today if overdue).

    Memoized per request: a list of payments sharing a code and date resolves once.
    """
    if payment.mcc_code is None or payment.archived_at is not None:
        return None
    if payment.completed_at is not None:
        return None
    day = max(payment.next_due_date, _business_today())
    key = (payment.mcc_code, day)
    cache = g.setdefault('_payment_card_suggestions', {}) if has_request_context() else {}
    if key not in cache:
        cache[key] = _mcc_card_suggestion(payment.mcc_code, day)
    return cache[key]


def _planned_payment_to_dict(payment, *, include_history=False):
    last_record = _planned_payment_records(payment).first()
    result = {
        'id': payment.id,
        'name': payment.name,
        'kind': payment.kind,
        'expected_amount': _money_json(payment.expected_amount),
        'currency': payment.currency,
        'card_id': payment.card_id,
        'note': payment.note,
        'mcc_code': payment.mcc_code,
        'card_suggestion': _planned_payment_card_suggestion(payment),
        'interval': (
            None if payment.kind == 'one_off' else {
                'count': payment.interval_count,
                'unit': payment.interval_unit,
            }
        ),
        'anchor_date': payment.anchor_date.isoformat(),
        'next_due_date': payment.next_due_date.isoformat(),
        'reminder_days': json.loads(payment.reminder_days_json),
        'is_completed': payment.completed_at is not None,
        'completed_at': _iso_datetime(payment.completed_at),
        'is_archived': payment.archived_at is not None,
        'archived_at': _iso_datetime(payment.archived_at),
        'created_at': _iso_datetime(payment.created_at),
        'updated_at': _iso_datetime(payment.updated_at),
        'last_record': (
            _planned_payment_record_to_dict(last_record) if last_record else None
        ),
    }
    if include_history:
        result['records'] = [
            _planned_payment_record_to_dict(record)
            for record in _planned_payment_records(payment).all()
        ]
    return result


def _owned_planned_payment(payment_id):
    return PlannedPayment.query.filter_by(
        id=payment_id,
        auth_user_id=g.auth_user.id,
    ).first()


def _planned_payment_not_found():
    return jsonify({'error': 'Payment not found'}), 404


@app.route('/api/payments', methods=['GET', 'POST'])
def planned_payments():
    if request.method == 'GET':
        status = request.args.get('status', 'active')
        if status not in {'active', 'archived', 'completed', 'all'}:
            return jsonify({
                'error': 'status must be active, archived, completed, or all',
            }), 400
        kind = request.args.get('kind')
        if kind is not None and kind not in PLANNED_PAYMENT_KINDS:
            return jsonify({'error': 'kind must be recurring or one_off'}), 400
        query = PlannedPayment.query.filter_by(auth_user_id=g.auth_user.id)
        if kind is not None:
            query = query.filter(PlannedPayment.kind == kind)
        if status == 'active':
            query = query.filter(
                PlannedPayment.archived_at.is_(None),
                PlannedPayment.completed_at.is_(None),
            )
        elif status == 'archived':
            query = query.filter(PlannedPayment.archived_at.is_not(None))
        elif status == 'completed':
            query = query.filter(PlannedPayment.completed_at.is_not(None))
        items = query.order_by(PlannedPayment.next_due_date, PlannedPayment.name).all()
        return jsonify({
            'items': [_planned_payment_to_dict(item) for item in items],
            'total': len(items),
        })

    payload, error_response = _subscription_json_payload()
    if error_response:
        return error_response
    try:
        name = _planned_payment_name(payload.get('name'))
        kind = payload.get('kind')
        if kind not in PLANNED_PAYMENT_KINDS:
            raise ValueError('kind must be recurring or one_off')
        amount = _subscription_amount(payload.get('expected_amount'))
        currency = _subscription_currency(payload.get('currency', 'RUB'))
        card_id = _planned_payment_card(payload.get('card_id'))
        note = _planned_payment_note(payload.get('note'))
        mcc_code = _planned_payment_mcc(payload.get('mcc_code'))
        count, unit = _planned_payment_interval(kind, payload.get('interval'))
        next_due = _subscription_date(payload.get('next_due_date'), 'next_due_date')
        explicit_anchor = payload.get('anchor_date') is not None
        anchor = (
            _subscription_date(payload['anchor_date'], 'anchor_date')
            if explicit_anchor else None
        )
        anchor = _planned_payment_anchor(
            kind, count, unit, next_due, anchor, explicit=explicit_anchor,
        )
        reminders = _planned_payment_reminders(payload.get('reminder_days'))
    except LookupError as error:
        return jsonify({'error': str(error)}), 404
    except ValueError as error:
        return jsonify({'error': str(error)}), 400

    now = _utc_now()
    payment = PlannedPayment(
        auth_user_id=g.auth_user.id,
        name=name,
        kind=kind,
        expected_amount=amount,
        currency=currency,
        card_id=card_id,
        note=note,
        mcc_code=mcc_code,
        interval_count=count,
        interval_unit=unit,
        anchor_date=anchor,
        next_due_date=next_due,
        reminder_days_json=json.dumps(reminders),
        created_at=now,
        updated_at=now,
    )
    db.session.add(payment)
    db.session.commit()
    return jsonify(_planned_payment_to_dict(payment, include_history=True)), 201


@app.get('/api/payments/upcoming')
def upcoming_planned_payments():
    """Expanded unpaid due dates of active payments up to `until` (inclusive).

    Overdue obligations are included from their current due date, so the
    result is the outstanding schedule a spending forecast can sum up.
    """
    today = _business_today()
    try:
        until_value = request.args.get('until')
        until = (
            _subscription_date(until_value, 'until')
            if until_value is not None else today + timedelta(days=30)
        )
        if until < today:
            raise ValueError('until cannot be earlier than today')
        if (until - today).days > PLANNED_PAYMENT_UPCOMING_MAX_DAYS:
            raise ValueError(
                f'until cannot be more than {PLANNED_PAYMENT_UPCOMING_MAX_DAYS} days ahead'
            )
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    payments = PlannedPayment.query.filter(
        PlannedPayment.auth_user_id == g.auth_user.id,
        PlannedPayment.archived_at.is_(None),
        PlannedPayment.completed_at.is_(None),
        PlannedPayment.next_due_date <= until,
    ).all()
    items = []
    for payment in payments:
        if payment.kind == 'one_off':
            due_dates = [payment.next_due_date]
        else:
            due_dates = payment_schedule.occurrences_between(
                payment.anchor_date,
                payment.interval_count,
                payment.interval_unit,
                payment.next_due_date,
                until,
                limit=PLANNED_PAYMENT_UPCOMING_LIMIT,
            )
        for due_date in due_dates:
            items.append({
                'payment_id': payment.id,
                'name': payment.name,
                'kind': payment.kind,
                'due_date': due_date.isoformat(),
                'expected_amount': _money_json(payment.expected_amount),
                'currency': payment.currency,
                'card_id': payment.card_id,
                'is_overdue': due_date < today,
            })
    items.sort(key=lambda item: (item['due_date'], item['name'], item['payment_id']))
    items = items[:PLANNED_PAYMENT_UPCOMING_LIMIT]
    return jsonify({
        'items': items,
        'total': len(items),
        'today': today.isoformat(),
        'until': until.isoformat(),
    })


@app.route('/api/payments/<int:payment_id>', methods=['GET', 'PUT', 'DELETE'])
def planned_payment_detail(payment_id):
    payment = _owned_planned_payment(payment_id)
    if payment is None:
        return _planned_payment_not_found()
    if request.method == 'GET':
        return jsonify(_planned_payment_to_dict(payment, include_history=True))
    if request.method == 'DELETE':
        PlannedPaymentRecord.query.filter_by(payment_id=payment.id).delete()
        db.session.delete(payment)
        db.session.commit()
        return '', 204

    payload, error_response = _subscription_json_payload()
    if error_response:
        return error_response
    try:
        if 'kind' in payload and payload['kind'] != payment.kind:
            raise ValueError('kind cannot be changed')
        if 'name' in payload:
            payment.name = _planned_payment_name(payload['name'])
        if 'expected_amount' in payload:
            payment.expected_amount = _subscription_amount(payload['expected_amount'])
        if 'currency' in payload:
            payment.currency = _subscription_currency(payload['currency'])
        if 'card_id' in payload:
            payment.card_id = _planned_payment_card(payload['card_id'])
        if 'note' in payload:
            payment.note = _planned_payment_note(payload['note'])
        if 'mcc_code' in payload:
            payment.mcc_code = _planned_payment_mcc(payload['mcc_code'])
        if 'reminder_days' in payload:
            payment.reminder_days_json = json.dumps(
                _planned_payment_reminders(payload['reminder_days'])
            )
        count, unit = payment.interval_count, payment.interval_unit
        if 'interval' in payload:
            count, unit = _planned_payment_interval(payment.kind, payload['interval'])
        next_due = payment.next_due_date
        if 'next_due_date' in payload:
            next_due = _subscription_date(payload['next_due_date'], 'next_due_date')
        explicit_anchor = payload.get('anchor_date') is not None
        if explicit_anchor:
            anchor = _subscription_date(payload['anchor_date'], 'anchor_date')
        elif next_due != payment.next_due_date:
            # A new due date re-anchors the schedule ("now by the 10th").
            anchor = next_due
        else:
            anchor = payment.anchor_date
        payment.anchor_date = _planned_payment_anchor(
            payment.kind, count, unit, next_due, anchor, explicit=explicit_anchor,
        )
        payment.interval_count, payment.interval_unit = count, unit
        payment.next_due_date = next_due
    except LookupError as error:
        db.session.rollback()
        return jsonify({'error': str(error)}), 404
    except ValueError as error:
        db.session.rollback()
        return jsonify({'error': str(error)}), 400
    payment.updated_at = _utc_now()
    db.session.commit()
    return jsonify(_planned_payment_to_dict(payment, include_history=True))


@app.post('/api/payments/<int:payment_id>/archive')
def archive_planned_payment(payment_id):
    payment = _owned_planned_payment(payment_id)
    if payment is None:
        return _planned_payment_not_found()
    if payment.archived_at is not None:
        return jsonify({'error': 'Payment is already archived'}), 409
    now = _utc_now()
    payment.archived_at = now
    payment.updated_at = now
    db.session.commit()
    return jsonify(_planned_payment_to_dict(payment, include_history=True))


@app.post('/api/payments/<int:payment_id>/restore')
def restore_planned_payment(payment_id):
    payment = _owned_planned_payment(payment_id)
    if payment is None:
        return _planned_payment_not_found()
    if payment.archived_at is None:
        return jsonify({'error': 'Payment is already active'}), 409
    payload, error_response = _subscription_json_payload()
    if error_response:
        return error_response
    try:
        if payload.get('next_due_date') is not None:
            next_due = _subscription_date(payload['next_due_date'], 'next_due_date')
            payment.anchor_date = _planned_payment_anchor(
                payment.kind,
                payment.interval_count,
                payment.interval_unit,
                next_due,
                payment.anchor_date,
                explicit=False,
            )
            payment.next_due_date = next_due
    except ValueError as error:
        db.session.rollback()
        return jsonify({'error': str(error)}), 400
    now = _utc_now()
    payment.archived_at = None
    payment.updated_at = now
    db.session.commit()
    return jsonify(_planned_payment_to_dict(payment, include_history=True))


@app.post('/api/payments/<int:payment_id>/records')
def confirm_planned_payment(payment_id):
    """Mark the current due date paid and advance to the next anchored date."""
    payment = _owned_planned_payment(payment_id)
    if payment is None:
        return _planned_payment_not_found()
    if payment.archived_at is not None:
        return jsonify({'error': 'Archived payment cannot be marked paid'}), 409
    if payment.completed_at is not None:
        return jsonify({'error': 'Payment is already completed'}), 409
    payload, error_response = _subscription_json_payload()
    if error_response:
        return error_response
    try:
        today = _business_today()
        paid_at = (
            _subscription_date(payload['paid_at'], 'paid_at')
            if payload.get('paid_at') is not None else today
        )
        if paid_at > today:
            raise ValueError('paid_at cannot be in the future')
        amount = _subscription_amount(
            payload.get('amount', payment.expected_amount), 'amount',
        )
        currency = _subscription_currency(payload.get('currency', payment.currency))
        card_id = _planned_payment_card(payload.get('card_id', payment.card_id))
    except LookupError as error:
        return jsonify({'error': str(error)}), 404
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    due_date = payment.next_due_date
    if PlannedPaymentRecord.query.filter_by(
        payment_id=payment.id, due_date=due_date,
    ).first() is not None:
        return jsonify({'error': 'This due date is already paid'}), 409
    now = _utc_now()
    db.session.add(PlannedPaymentRecord(
        payment_id=payment.id,
        due_date=due_date,
        paid_at=paid_at,
        amount=amount,
        currency=currency,
        card_id=card_id,
        created_at=now,
    ))
    if payment.kind == 'one_off':
        payment.completed_at = now
    else:
        payment.next_due_date = payment_schedule.next_occurrence_after(
            payment.anchor_date,
            payment.interval_count,
            payment.interval_unit,
            due_date,
        )
    payment.updated_at = now
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({'error': 'This due date is already paid'}), 409
    return jsonify(_planned_payment_to_dict(payment, include_history=True)), 201


@app.delete('/api/payments/<int:payment_id>/records/<int:record_id>')
def undo_planned_payment_record(payment_id, record_id):
    """Undo the latest confirmation, returning to the due date it covered."""
    payment = _owned_planned_payment(payment_id)
    if payment is None:
        return _planned_payment_not_found()
    if payment.archived_at is not None:
        return jsonify({'error': 'Archived payment cannot be changed'}), 409
    latest = _planned_payment_records(payment).first()
    if latest is None or latest.id != record_id:
        record = PlannedPaymentRecord.query.filter_by(
            id=record_id, payment_id=payment.id,
        ).first()
        if record is None:
            return jsonify({'error': 'Payment record not found'}), 404
        return jsonify({'error': 'Only the latest payment record can be undone'}), 409
    payment.next_due_date = latest.due_date
    if latest.due_date < payment.anchor_date:
        # The schedule was re-anchored after this record; keep it consistent.
        payment.anchor_date = latest.due_date
    payment.completed_at = None
    payment.updated_at = _utc_now()
    db.session.delete(latest)
    db.session.commit()
    return jsonify(_planned_payment_to_dict(payment, include_history=True))


# Promo codes, offers and expiring points («Промокоды и баллы»).

PROMO_KINDS = {'promo', 'points'}
PROMO_STATUSES = {'active', 'used', 'expired', 'archived', 'all'}
PROMO_DEFAULT_REMINDERS = [3, 1]
PROMO_TEXT_LIMITS = {
    'title': 200,
    'merchant': 200,
    'promo_code': 100,
    'discount': 100,
    'points_unit': 40,
    'description': 4000,
    'source_text': promo_parser.MAX_TEXT_LENGTH,
}
PROMO_CLIENT_ID = re.compile(r'^[A-Za-z0-9_-]{8,64}$')


def _promo_text(payload, field_name, *, required=False):
    value = payload.get(field_name)
    if value is None:
        if required:
            raise ValueError(f'{field_name} is required')
        return None
    if not isinstance(value, str):
        raise ValueError(f'{field_name} must be a string or null')
    # The pasted message is kept verbatim; other fields are trimmed.
    if field_name != 'source_text':
        value = value.strip()
    limit = PROMO_TEXT_LIMITS[field_name]
    if len(value) > limit:
        raise ValueError(f'{field_name} cannot exceed {limit} characters')
    if not value.strip():
        if required:
            raise ValueError(f'{field_name} must contain 1 to {limit} characters')
        return None
    return value


def _promo_points_amount(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError('points_amount must be a decimal number or null')
    try:
        amount = Decimal(str(value).replace(' ', '').replace(',', '.'))
    except InvalidOperation:
        raise ValueError('points_amount must be a decimal number or null') from None
    if not amount.is_finite() or amount < 0 or amount >= Decimal('1e16'):
        raise ValueError('points_amount must be a non-negative number')
    return amount.quantize(Decimal('0.01'))


def _promo_date(payload, field_name):
    value = payload.get(field_name)
    return None if value is None else _subscription_date(value, field_name)


def _promo_reminders(value):
    if value is None:
        return list(PROMO_DEFAULT_REMINDERS)
    return _subscription_reminder_days(
        value, kind='promo', interval_count=1, interval_unit='month',
    )


def _promo_status(item, today):
    if item.archived_at is not None:
        return 'archived'
    if item.used_at is not None:
        return 'used'
    if item.expires_at is not None and item.expires_at < today:
        return 'expired'
    return 'active'


def _promo_to_dict(item, today):
    return {
        'id': item.id,
        'client_id': item.client_id,
        'kind': item.kind,
        'title': item.title,
        'merchant': item.merchant,
        'promo_code': item.promo_code,
        'discount': item.discount,
        'points_amount': (
            _money_json(item.points_amount) if item.points_amount is not None else None
        ),
        'points_unit': item.points_unit,
        'description': item.description,
        'source_text': item.source_text,
        'starts_at': item.starts_at.isoformat() if item.starts_at else None,
        'expires_at': item.expires_at.isoformat() if item.expires_at else None,
        'reminder_days': json.loads(item.reminder_days_json),
        'status': _promo_status(item, today),
        'days_left': (item.expires_at - today).days if item.expires_at else None,
        'is_used': item.used_at is not None,
        'used_at': _iso_datetime(item.used_at),
        'is_archived': item.archived_at is not None,
        'archived_at': _iso_datetime(item.archived_at),
        'created_at': _iso_datetime(item.created_at),
        'updated_at': _iso_datetime(item.updated_at),
    }


def _apply_promo_fields(item, payload, *, creating):
    """Validate and copy mutable fields; PUT may send any subset."""
    if creating or 'kind' in payload:
        kind = payload.get('kind', 'promo')
        if kind not in PROMO_KINDS:
            raise ValueError('kind must be promo or points')
        item.kind = kind
    if creating or 'title' in payload:
        item.title = _promo_text(payload, 'title', required=True)
    for field_name in (
        'merchant', 'promo_code', 'discount', 'points_unit', 'description', 'source_text',
    ):
        if field_name in payload:
            setattr(item, field_name, _promo_text(payload, field_name))
    if 'points_amount' in payload:
        item.points_amount = _promo_points_amount(payload['points_amount'])
    if 'starts_at' in payload:
        item.starts_at = _promo_date(payload, 'starts_at')
    if 'expires_at' in payload:
        item.expires_at = _promo_date(payload, 'expires_at')
    if creating or 'reminder_days' in payload:
        item.reminder_days_json = json.dumps(_promo_reminders(payload.get('reminder_days')))
    if item.starts_at and item.expires_at and item.starts_at > item.expires_at:
        raise ValueError('starts_at cannot be later than expires_at')


def _promo_client_id(value):
    if value is None:
        return None
    if not isinstance(value, str) or not PROMO_CLIENT_ID.match(value):
        raise ValueError('client_id must be 8 to 64 letters, digits, hyphens or underscores')
    return value


def _owned_promo(promo_id):
    return PromoItem.query.filter_by(id=promo_id, auth_user_id=g.auth_user.id).first()


def _owned_promo_by_client_id(client_id):
    return PromoItem.query.filter_by(
        auth_user_id=g.auth_user.id, client_id=client_id,
    ).first()


def _promo_not_found():
    return jsonify({'error': 'Promo not found'}), 404


def _promo_sort_key(item):
    # Soonest expiry first; items without an expiry date go last.
    return (item.expires_at is None, item.expires_at or date.max, item.title.lower(), item.id)


@app.route('/api/promos', methods=['GET', 'POST'])
def promos():
    today = _business_today()
    if request.method == 'GET':
        status = request.args.get('status', 'all')
        if status not in PROMO_STATUSES:
            return jsonify({
                'error': 'status must be active, used, expired, archived, or all',
            }), 400
        items = PromoItem.query.filter_by(auth_user_id=g.auth_user.id).all()
        if status != 'all':
            items = [item for item in items if _promo_status(item, today) == status]
        items.sort(key=_promo_sort_key)
        return jsonify({
            'items': [_promo_to_dict(item, today) for item in items],
            'total': len(items),
            'today': today.isoformat(),
        })

    payload, error_response = _subscription_json_payload()
    if error_response:
        return error_response
    try:
        client_id = _promo_client_id(payload.get('client_id'))
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    if client_id is not None:
        # An item created offline may be retried after a lost response.
        existing = _owned_promo_by_client_id(client_id)
        if existing is not None:
            return jsonify(_promo_to_dict(existing, today)), 200
    now = _utc_now()
    item = PromoItem(
        auth_user_id=g.auth_user.id,
        client_id=client_id,
        created_at=now,
        updated_at=now,
    )
    try:
        _apply_promo_fields(item, payload, creating=True)
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    db.session.add(item)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = _owned_promo_by_client_id(client_id) if client_id else None
        if existing is None:
            raise
        return jsonify(_promo_to_dict(existing, today)), 200
    return jsonify(_promo_to_dict(item, today)), 201


@app.post('/api/promos/parse')
def parse_promo():
    """Pre-fill fields from a pasted message; nothing is stored."""
    payload, error_response = _subscription_json_payload()
    if error_response:
        return error_response
    text = payload.get('text')
    if not isinstance(text, str) or not text.strip():
        return jsonify({'error': 'text must be a non-empty string'}), 400
    if len(text) > promo_parser.MAX_TEXT_LENGTH:
        return jsonify({
            'error': f'text cannot exceed {promo_parser.MAX_TEXT_LENGTH} characters',
        }), 400
    today = _business_today()
    result = promo_parser.parse_promo_text(text, today)
    result['today'] = today.isoformat()
    return jsonify(result)


@app.route('/api/promos/<int:promo_id>', methods=['GET', 'PUT', 'DELETE'])
def promo_detail(promo_id):
    item = _owned_promo(promo_id)
    if item is None:
        return _promo_not_found()
    today = _business_today()
    if request.method == 'GET':
        return jsonify(_promo_to_dict(item, today))
    if request.method == 'DELETE':
        db.session.delete(item)
        db.session.commit()
        return '', 204
    payload, error_response = _subscription_json_payload()
    if error_response:
        return error_response
    try:
        _apply_promo_fields(item, payload, creating=False)
    except ValueError as error:
        db.session.rollback()
        return jsonify({'error': str(error)}), 400
    item.updated_at = _utc_now()
    db.session.commit()
    return jsonify(_promo_to_dict(item, today))


def _promo_transition(promo_id, field_name, *, set_value, conflict):
    item = _owned_promo(promo_id)
    if item is None:
        return _promo_not_found()
    if (getattr(item, field_name) is not None) == set_value:
        return jsonify({'error': conflict}), 409
    now = _utc_now()
    setattr(item, field_name, now if set_value else None)
    item.updated_at = now
    db.session.commit()
    return jsonify(_promo_to_dict(item, _business_today()))


@app.post('/api/promos/<int:promo_id>/use')
def use_promo(promo_id):
    return _promo_transition(
        promo_id, 'used_at', set_value=True, conflict='Promo is already used',
    )


@app.post('/api/promos/<int:promo_id>/unuse')
def unuse_promo(promo_id):
    return _promo_transition(
        promo_id, 'used_at', set_value=False, conflict='Promo is not marked used',
    )


@app.post('/api/promos/<int:promo_id>/archive')
def archive_promo(promo_id):
    return _promo_transition(
        promo_id, 'archived_at', set_value=True, conflict='Promo is already archived',
    )


@app.post('/api/promos/<int:promo_id>/restore')
def restore_promo(promo_id):
    return _promo_transition(
        promo_id, 'archived_at', set_value=False, conflict='Promo is not archived',
    )


# ---------------------------------------------------------------------------
# Card balances from ZenMoney
# ---------------------------------------------------------------------------

ZENMONEY_ROW_ID = 1
# A snapshot older than this is refreshed automatically when a client reads it.
ZENMONEY_AUTO_REFRESH_AFTER = timedelta(minutes=15)
# After a failed attempt, automatic reads wait this long before calling again.
ZENMONEY_ERROR_RETRY_AFTER = timedelta(minutes=5)
# No two calls to ZenMoney closer than this, whoever asks.
ZENMONEY_MIN_INTERVAL = timedelta(seconds=30)
# A refresh lease older than this belongs to a crashed worker and may be taken over.
ZENMONEY_LEASE = timedelta(minutes=2)
ZENMONEY_TOKEN_ERRORS = {'token_invalid', 'token_unreadable'}

# Indirection so tests replace the network call; production uses urllib.
_zenmoney_fetch_diff = zenmoney.fetch_diff


def _zenmoney_secrets_key():
    return app.config.get('CASHFLOW_SECRETS_KEY')


def _zenmoney_configured():
    try:
        zenmoney.secret_box(_zenmoney_secrets_key())
    except zenmoney.SecretsUnavailable:
        return False
    return True


def _zenmoney_integration(create=False):
    integration = db.session.get(ZenmoneyIntegration, ZENMONEY_ROW_ID)
    if integration is None and create:
        integration = ZenmoneyIntegration(id=ZENMONEY_ROW_ID, updated_at=_utc_now())
        db.session.add(integration)
        db.session.flush()
    return integration


def _zenmoney_status(integration):
    if not _zenmoney_configured():
        return 'not_configured'
    if integration is None or not integration.token_ciphertext:
        return 'no_token'
    if integration.last_error_kind in ZENMONEY_TOKEN_ERRORS:
        return 'token_invalid'
    if integration.last_success_at is None:
        return 'error' if integration.last_error_at is not None else 'pending'
    if integration.last_error_at is not None and (
        _as_utc(integration.last_error_at) >= _as_utc(integration.last_success_at)
    ):
        return 'error'
    return 'ok'


def _zenmoney_status_dict(integration):
    now = _utc_now()
    lease = integration.refresh_started_at if integration is not None else None
    last_error = None
    if integration is not None and integration.last_error_kind:
        last_error = {
            'kind': integration.last_error_kind,
            'message': integration.last_error_message,
            'at': _iso_datetime(integration.last_error_at),
        }
    return {
        'status': _zenmoney_status(integration),
        'configured': _zenmoney_configured(),
        'token_set': bool(integration is not None and integration.token_ciphertext),
        'token_set_at': _iso_datetime(integration.token_set_at) if integration else None,
        'last_attempt_at': _iso_datetime(integration.last_attempt_at) if integration else None,
        'last_success_at': _iso_datetime(integration.last_success_at) if integration else None,
        'last_error': last_error,
        'refreshing': bool(lease is not None and _as_utc(lease) > now - ZENMONEY_LEASE),
        'auto_refresh_after_seconds': int(ZENMONEY_AUTO_REFRESH_AFTER.total_seconds()),
        'server_time': now.isoformat(),
    }


def _zenmoney_refresh_due(integration, now, *, force):
    """Whether this read/request should call ZenMoney (the lease is checked separately)."""
    last_attempt = integration.last_attempt_at
    if last_attempt is not None and now - _as_utc(last_attempt) < ZENMONEY_MIN_INTERVAL:
        return False
    if force:
        return True
    if integration.last_error_kind in ZENMONEY_TOKEN_ERRORS:
        # Only a new token (or an explicit refresh) retries a rejected token.
        return False
    last_success = integration.last_success_at
    if last_success is not None and now - _as_utc(last_success) < ZENMONEY_AUTO_REFRESH_AFTER:
        return False
    failed_last = integration.last_error_at is not None and (
        last_success is None or _as_utc(integration.last_error_at) >= _as_utc(last_success)
    )
    if failed_last and last_attempt is not None and (
        now - _as_utc(last_attempt) < ZENMONEY_ERROR_RETRY_AFTER
    ):
        return False
    return True


def _zenmoney_fetch_accounts(token, server_timestamp, known_accounts):
    payload = _zenmoney_fetch_diff(
        token,
        server_timestamp=server_timestamp or 0,
        force_fetch=('account',),
    )
    parsed = zenmoney.parse_diff(payload)
    companies = {
        account.company_id: account.company_title
        for account in known_accounts.values()
        if account.company_id is not None and account.company_title
    }
    instruments = {
        account.instrument_id: account.currency
        for account in known_accounts.values()
        if account.instrument_id is not None and account.currency
    }
    companies.update(parsed['companies'])
    instruments.update(parsed['instruments'])
    unresolved = any(
        (item['company_id'] is not None and item['company_id'] not in companies)
        or (item['instrument_id'] is not None and item['instrument_id'] not in instruments)
        for item in parsed['accounts']
    )
    if unresolved:
        # An incremental diff only carries changed reference rows; force them once.
        references = zenmoney.parse_diff(_zenmoney_fetch_diff(
            token,
            server_timestamp=parsed['server_timestamp'] or server_timestamp or 0,
            force_fetch=('instrument', 'company'),
        ))
        companies.update(references['companies'])
        instruments.update(references['instruments'])
    parsed['companies'] = companies
    parsed['instruments'] = instruments
    return parsed


def _apply_zenmoney_snapshot(parsed, fetched_at):
    known = {account.id: account for account in ZenmoneyAccount.query.all()}
    seen = set()
    for item in parsed['accounts']:
        seen.add(item['id'])
        account = known.get(item['id'])
        if account is None:
            account = ZenmoneyAccount(id=item['id'])
            db.session.add(account)
        account.title = item['title']
        account.account_type = item['type']
        account.company_id = item['company_id']
        account.company_title = parsed['companies'].get(item['company_id'])
        account.instrument_id = item['instrument_id']
        account.currency = parsed['instruments'].get(item['instrument_id'])
        account.sync_ids_json = json.dumps(item['sync_ids'])
        account.balance = item['balance']
        account.credit_limit = item['credit_limit']
        account.archived = item['archived']
        account.fetched_at = fetched_at
        account.missing_since = None
    # forceFetch returns every account, so an absent one was deleted in ZenMoney.
    for account_id, account in known.items():
        if account_id not in seen and account.missing_since is None:
            account.missing_since = fetched_at
    db.session.flush()


def _card_bank_keys():
    keys = {}
    for bank in Bank.query.all():
        keys[bank.id] = bank.bank_key or bank_key_for_name(bank.name)
    return keys


def _zenmoney_match_accounts():
    return [
        {
            'id': account.id,
            'sync_ids': json.loads(account.sync_ids_json or '[]'),
            'company_bank_key': zenmoney.bank_key_for_company(account.company_title),
            'archived': bool(account.archived),
            'missing': account.missing_since is not None,
        }
        for account in ZenmoneyAccount.query.order_by(ZenmoneyAccount.id).all()
    ]


def _card_suggestions(card, bank_keys, accounts):
    return zenmoney.suggest_accounts(
        {'last_four_digits': card.last_four_digits, 'bank_key': bank_keys.get(card.bank_id)},
        accounts,
    )


def _auto_link_cards(now):
    linked = {link.card_id for link in CardZenmoneyLink.query.all()}
    bank_keys = _card_bank_keys()
    accounts = _zenmoney_match_accounts()
    for card in BankCard.query.order_by(BankCard.id).all():
        if card.id in linked:
            continue
        account_id = zenmoney.unambiguous_match(_card_suggestions(card, bank_keys, accounts))
        if account_id is not None:
            db.session.add(CardZenmoneyLink(
                card_id=card.id,
                account_id=account_id,
                source='auto',
                updated_at=now,
            ))
    db.session.flush()


def _record_zenmoney_failure(kind, message):
    integration = _zenmoney_integration()
    now = _utc_now()
    integration.last_error_kind = kind
    integration.last_error_message = (message or '')[:200]
    integration.last_error_at = now
    integration.refresh_started_at = None
    integration.updated_at = now
    db.session.commit()
    app.logger.warning('ZenMoney refresh failed: %s', kind)


def _refresh_zenmoney(*, force=False):
    """Refresh the ZenMoney snapshot when due.

    Returns one of: 'refreshed', 'failed', 'not_due', 'busy', 'unavailable'.
    The conditional UPDATE is the lock: only one caller (thread or process) wins
    the lease, and its WHERE clause repeats the minimum interval so a caller that
    checked "due" before another refresh finished cannot call ZenMoney again.
    """
    key = _zenmoney_secrets_key()
    if not _zenmoney_configured():
        return 'unavailable'
    integration = _zenmoney_integration()
    if integration is None or not integration.token_ciphertext:
        return 'unavailable'
    now = _utc_now()
    if not _zenmoney_refresh_due(integration, now, force=force):
        return 'not_due'
    claimed = db.session.execute(
        update(ZenmoneyIntegration)
        .where(
            ZenmoneyIntegration.id == ZENMONEY_ROW_ID,
            ZenmoneyIntegration.token_ciphertext.is_not(None),
            or_(
                ZenmoneyIntegration.refresh_started_at.is_(None),
                ZenmoneyIntegration.refresh_started_at < now - ZENMONEY_LEASE,
            ),
            or_(
                ZenmoneyIntegration.last_attempt_at.is_(None),
                ZenmoneyIntegration.last_attempt_at < now - ZENMONEY_MIN_INTERVAL,
            ),
        )
        .values(refresh_started_at=now, last_attempt_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    db.session.commit()
    if claimed.rowcount != 1:
        return 'busy'

    integration = _zenmoney_integration()
    db.session.refresh(integration)
    try:
        token = zenmoney.decrypt_secret(key, integration.token_ciphertext)
    except zenmoney.SecretUnreadable:
        _record_zenmoney_failure(
            'token_unreadable',
            'The stored token cannot be decrypted with CASHFLOW_SECRETS_KEY; re-enter it',
        )
        return 'failed'
    known = {account.id: account for account in ZenmoneyAccount.query.all()}
    try:
        parsed = _zenmoney_fetch_accounts(token, integration.server_timestamp, known)
    except zenmoney.ZenMoneyError as error:
        db.session.rollback()
        _record_zenmoney_failure(error.kind, str(error))
        return 'failed'
    except Exception:
        db.session.rollback()
        _record_zenmoney_failure('internal', 'Unexpected error while reading ZenMoney')
        raise
    finally:
        del token
    fetched_at = _utc_now()
    try:
        _apply_zenmoney_snapshot(parsed, fetched_at)
        _auto_link_cards(fetched_at)
        integration = _zenmoney_integration()
        if parsed['server_timestamp']:
            integration.server_timestamp = parsed['server_timestamp']
        integration.last_success_at = fetched_at
        integration.last_error_kind = None
        integration.last_error_message = None
        integration.last_error_at = None
        integration.refresh_started_at = None
        integration.updated_at = fetched_at
        db.session.commit()
    except Exception:
        db.session.rollback()
        _record_zenmoney_failure('internal', 'Unexpected error while saving balances')
        raise
    return 'refreshed'


def _money_or_none(value):
    return _money_json(value) if value is not None else None


def _zenmoney_account_dict(account):
    return {
        'id': account.id,
        'title': account.title,
        'type': account.account_type,
        'company_title': account.company_title,
        'currency': account.currency,
        'sync_ids': json.loads(account.sync_ids_json or '[]'),
        'balance': _money_json(account.balance),
        'credit_limit': _money_json(account.credit_limit or 0),
        'available': _money_json(zenmoney.available_amount(
            account.account_type, Decimal(account.balance), Decimal(account.credit_limit or 0),
        )),
        'archived': bool(account.archived),
        'missing': account.missing_since is not None,
        'fetched_at': _iso_datetime(account.fetched_at),
    }


def _card_balances_payload(outcome=None):
    integration = _zenmoney_integration()
    status = _zenmoney_status_dict(integration)
    if outcome is not None:
        status['refresh_outcome'] = outcome
    balances = []
    if status['status'] not in ('not_configured', 'no_token'):
        rows = db.session.execute(
            select(CardZenmoneyLink, ZenmoneyAccount)
            .join(ZenmoneyAccount, ZenmoneyAccount.id == CardZenmoneyLink.account_id)
            .where(ZenmoneyAccount.missing_since.is_(None))
            .order_by(CardZenmoneyLink.card_id)
        ).all()
        for link, account in rows:
            balance = Decimal(account.balance)
            credit_limit = Decimal(account.credit_limit or 0)
            balances.append({
                'card_id': link.card_id,
                'account_id': account.id,
                'account_title': account.title,
                'account_type': account.account_type,
                'balance': _money_json(balance),
                'credit_limit': _money_json(credit_limit),
                'available': _money_json(
                    zenmoney.available_amount(account.account_type, balance, credit_limit)
                ),
                'currency': account.currency,
                'fetched_at': _iso_datetime(account.fetched_at),
                'link_source': link.source,
            })
    return {'integration': status, 'balances': balances}


@app.get('/api/card-balances')
def card_balances():
    """Card balances with their ZenMoney fetch time; stale snapshots refresh first."""
    outcome = None
    if request.args.get('refresh', 'auto') != 'never':
        outcome = _refresh_zenmoney(force=False)
    return jsonify(_card_balances_payload(outcome))


@app.post('/api/card-balances/refresh')
def refresh_card_balances():
    outcome = _refresh_zenmoney(force=True)
    return jsonify(_card_balances_payload(outcome))


def _card_mapping_entry(card, link, bank_keys, accounts):
    suggestions = _card_suggestions(card, bank_keys, accounts)
    return {
        'card_id': card.id,
        'link': None if link is None else {
            'account_id': link.account_id,
            'source': link.source,
            'updated_at': _iso_datetime(link.updated_at),
        },
        'suggestions': suggestions,
        'ambiguous': len(suggestions) > 1 and zenmoney.unambiguous_match(suggestions) is None,
    }


@app.get('/api/card-balances/mapping')
def card_balance_mapping():
    links = {link.card_id: link for link in CardZenmoneyLink.query.all()}
    bank_keys = _card_bank_keys()
    match_accounts = _zenmoney_match_accounts()
    accounts = ZenmoneyAccount.query.order_by(
        ZenmoneyAccount.archived, ZenmoneyAccount.title, ZenmoneyAccount.id,
    ).all()
    cards = BankCard.query.order_by(BankCard.id).all()
    return jsonify({
        'integration': _zenmoney_status_dict(_zenmoney_integration()),
        'accounts': [_zenmoney_account_dict(account) for account in accounts],
        'cards': [
            _card_mapping_entry(card, links.get(card.id), bank_keys, match_accounts)
            for card in cards
        ],
    })


@app.route('/api/card-balances/mapping/<int:card_id>', methods=['PUT', 'DELETE'])
def card_balance_mapping_detail(card_id):
    card = db.session.get(BankCard, card_id)
    if card is None:
        return jsonify({'error': 'Card not found'}), 404
    link = db.session.get(CardZenmoneyLink, card_id)
    if request.method == 'DELETE':
        # Back to automatic matching on the next refresh.
        if link is not None:
            db.session.delete(link)
            db.session.commit()
        return '', 204
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or 'account_id' not in payload:
        return jsonify({'error': 'account_id is required (null means no account)'}), 400
    account_id = payload['account_id']
    if account_id is not None:
        if not isinstance(account_id, str) or db.session.get(ZenmoneyAccount, account_id) is None:
            return jsonify({'error': 'ZenMoney account not found'}), 404
    now = _utc_now()
    if link is None:
        link = CardZenmoneyLink(card_id=card_id)
        db.session.add(link)
    link.account_id = account_id
    link.source = 'manual'
    link.updated_at = now
    link.updated_by_id = g.auth_user.id
    db.session.commit()
    return jsonify(_card_mapping_entry(
        card, link, _card_bank_keys(), _zenmoney_match_accounts(),
    ))


@app.get('/api/admin/zenmoney')
def zenmoney_settings():
    return jsonify(_zenmoney_status_dict(_zenmoney_integration()))


@app.route('/api/admin/zenmoney/token', methods=['PUT', 'DELETE'])
def zenmoney_token():
    if request.method == 'DELETE':
        integration = _zenmoney_integration()
        if integration is not None:
            integration.token_ciphertext = None
            integration.token_set_at = None
            integration.token_set_by_id = None
            integration.server_timestamp = None
            integration.last_error_kind = None
            integration.last_error_message = None
            integration.last_error_at = None
            integration.last_success_at = None
            integration.updated_at = _utc_now()
            # Balances without a connection would only age; links stay for a new token.
            ZenmoneyAccount.query.delete()
            db.session.commit()
        return jsonify(_zenmoney_status_dict(_zenmoney_integration()))

    if not _zenmoney_configured():
        return jsonify({
            'error': 'secrets_not_configured',
            'message': 'CASHFLOW_SECRETS_KEY is not configured on the server',
        }), 503
    payload = request.get_json(silent=True) or {}
    try:
        token = zenmoney.validated_token(payload.get('token'))
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    now = _utc_now()
    integration = _zenmoney_integration(create=True)
    integration.token_ciphertext = zenmoney.encrypt_secret(_zenmoney_secrets_key(), token)
    del token
    integration.token_set_at = now
    integration.token_set_by_id = g.auth_user.id
    # A full diff re-reads every account, also when the token belongs to someone else.
    integration.server_timestamp = None
    integration.last_attempt_at = None
    integration.last_error_kind = None
    integration.last_error_message = None
    integration.last_error_at = None
    integration.updated_at = now
    db.session.commit()
    outcome = _refresh_zenmoney(force=True)
    status = _zenmoney_status_dict(_zenmoney_integration())
    status['refresh_outcome'] = outcome
    return jsonify(status)


MCC_PATTERN = re.compile(r'^\d{4}$')
MCC_VALIDITY_CONFIDENCE = {'exact', 'inferred', 'unknown'}
MCC_COMPLETENESS = {'exact_mcc', 'partial_mcc', 'text_only', 'unknown'}
MCC_SOURCE_TYPES = {'public_page', 'pdf', 'api', 'browser', 'manual_verified'}
# Ordered from strongest to weakest: when one code is listed under several exclusion groups,
# the strongest kind wins and the reasons are kept together.
MCC_EXCLUSION_KINDS = ('always', 'unless_category', 'conditional')
BANK_CATEGORY_KINDS = {
    'mcc', 'all_purchases', 'payment_method', 'bank_service', 'partner', 'other',
}


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def _sha256_json(value):
    return hashlib.sha256(_canonical_json(value).encode('utf-8')).hexdigest()


def _parse_rule_datetime(value, field_name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field_name} must be an ISO date or datetime')
    candidate = value.strip()
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', candidate):
        candidate += 'T00:00:00+00:00'
    try:
        parsed = datetime.fromisoformat(candidate.replace('Z', '+00:00'))
    except ValueError as error:
        raise ValueError(f'{field_name} must be an ISO date or datetime') from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _validate_mcc_list(value, field_name):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f'{field_name} must be an array')
    result = []
    for item in value:
        code = str(item)
        if not MCC_PATTERN.fullmatch(code):
            raise ValueError(f'{field_name} contains invalid MCC: {item!r}')
        if code not in result:
            result.append(code)
    return sorted(result)


def _normalize_rule_conditions(value, field_name):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f'{field_name} must be an array')
    result = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError(f'{field_name} entries must be objects')
        kind = str(item.get('kind') or '').strip()
        original_text = str(item.get('originalText') or '').strip()
        if not kind or not original_text:
            raise ValueError(f'{field_name} entries require kind and originalText')
        result.append({
            'kind': kind,
            'operator': item.get('operator'),
            'value': item.get('value'),
            'originalText': original_text,
        })
    return result


def _normalize_exclusions(global_excluded, value):
    """Merge plain global exclusions and typed exclusion groups into one entry per MCC."""
    if not isinstance(value, list):
        raise ValueError('exclusions must be an array')
    merged = {code: {'kind': 'always', 'reasons': []} for code in global_excluded}
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f'exclusions[{index}] must be an object')
        kind = item.get('kind', 'always')
        if kind not in MCC_EXCLUSION_KINDS:
            raise ValueError(f'exclusions[{index}].kind is invalid')
        reason = str(item.get('reason') or '').strip() or None
        codes = _validate_mcc_list(item.get('mcc'), f'exclusions[{index}].mcc')
        if not codes:
            raise ValueError(f'exclusions[{index}].mcc must not be empty')
        for code in codes:
            entry = merged.setdefault(code, {'kind': kind, 'reasons': []})
            if MCC_EXCLUSION_KINDS.index(kind) < MCC_EXCLUSION_KINDS.index(entry['kind']):
                entry['kind'] = kind
            if reason and reason not in entry['reasons']:
                entry['reasons'].append(reason)
    return [
        {
            'mcc': code,
            'kind': entry['kind'],
            'reason': '; '.join(entry['reasons']) or None,
        }
        for code, entry in sorted(merged.items())
    ]


def _validate_canonical_keys(value, field_name):
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f'{field_name} must be an array of strings')
    keys = sorted(set(item.strip() for item in value if item.strip()))
    known = {
        row.key
        for row in CanonicalCategory.query.filter(CanonicalCategory.key.in_(keys)).all()
    } if keys else set()
    unknown = [key for key in keys if key not in known]
    if unknown:
        raise ValueError(f'{field_name} contains unknown canonical category: {unknown[0]}')
    return keys


def _resolve_rules_bank(bank_id):
    if isinstance(bank_id, int) and not isinstance(bank_id, bool):
        return db.session.get(Bank, bank_id)
    if not isinstance(bank_id, str):
        return None
    if bank_id in BANK_IMPORT_NAMES:
        bank = Bank.query.filter_by(bank_key=bank_id).first()
        if bank is not None:
            return bank
        # Legacy cache/fixtures may not have keys. Match known names only;
        # user-selected icons do not establish bank identity.
        candidates = [bank for bank in Bank.query.filter(Bank.bank_key.is_(None)).all()
                      if bank_key_for_name(bank.name) == bank_id]
        return candidates[0] if len(candidates) == 1 else None
    return Bank.query.filter_by(name=bank_id).first()


def _normalize_mcc_snapshot(document):
    if not isinstance(document, dict):
        raise ValueError('A bank MCC rules snapshot is required')
    if document.get('schemaVersion') != 1 or document.get('kind') != 'bank_mcc_rules_snapshot':
        raise ValueError('Unsupported bank MCC rules snapshot')

    bank = _resolve_rules_bank(document.get('bankId'))
    if bank is None:
        raise LookupError('Bank not found')

    program_key = str(document.get('programKey') or '').strip()
    program_name = str(document.get('programName') or program_key).strip()
    if not program_key or not program_name:
        raise ValueError('programKey is required')

    validity = document.get('validity') or {}
    valid_from = _parse_rule_datetime(validity.get('from'), 'validity.from')
    valid_to_value = validity.get('to')
    valid_to = (
        _parse_rule_datetime(valid_to_value, 'validity.to')
        if valid_to_value is not None
        else None
    )
    if valid_to is not None and valid_to <= valid_from:
        raise ValueError('validity.to must be after validity.from')
    confidence = validity.get('confidence', 'unknown')
    if confidence not in MCC_VALIDITY_CONFIDENCE:
        raise ValueError('Invalid validity.confidence')

    completeness = document.get('completeness', 'unknown')
    if completeness not in MCC_COMPLETENESS:
        raise ValueError('Invalid completeness')

    source = document.get('source') or {}
    source_type = source.get('type')
    if source_type not in MCC_SOURCE_TYPES:
        raise ValueError('Invalid source.type')
    collected_at = _parse_rule_datetime(document.get('collectedAt'), 'collectedAt')
    published_at = source.get('publishedAt')
    if published_at is not None:
        published_at = _parse_rule_datetime(published_at, 'source.publishedAt')

    global_excluded = _validate_mcc_list(
        document.get('globalExcludedMcc'),
        'globalExcludedMcc',
    )
    categories = document.get('categories')
    if not isinstance(categories, list):
        raise ValueError('categories must be an array')
    normalized_categories = []
    seen_keys = set()
    for index, item in enumerate(categories):
        if not isinstance(item, dict):
            raise ValueError(f'categories[{index}] must be an object')
        source_external_id = item.get('sourceId')
        source_key = str(item.get('sourceKey') or source_external_id or '').strip()
        name = str(item.get('name') or '').strip()
        if not source_key or not name:
            raise ValueError(f'categories[{index}] requires sourceKey/sourceId and name')
        if source_key in seen_keys:
            raise ValueError(f'Duplicate category source key: {source_key}')
        seen_keys.add(source_key)
        included = _validate_mcc_list(item.get('includedMcc'), f'categories[{index}].includedMcc')
        excluded = _validate_mcc_list(item.get('excludedMcc'), f'categories[{index}].excludedMcc')
        overlap = sorted(set(included) & set(excluded))
        if overlap:
            raise ValueError(f'Category {source_key} both includes and excludes MCC {overlap[0]}')
        category_completeness = item.get('completeness', completeness)
        if category_completeness not in MCC_COMPLETENESS:
            raise ValueError(f'Invalid completeness for category {source_key}')
        normalized_category = {
            'sourceExternalId': str(source_external_id) if source_external_id is not None else None,
            'sourceKey': source_key,
            'name': name,
            'description': item.get('description'),
            'includedMcc': included,
            'excludedMcc': excluded,
            'conditions': _normalize_rule_conditions(
                item.get('conditions'),
                f'categories[{index}].conditions',
            ),
            'completeness': category_completeness,
        }
        # Optional fields are added only when present so that older snapshots keep their
        # normalized hash and stay idempotent.
        category_kind = item.get('kind', 'mcc')
        if category_kind not in BANK_CATEGORY_KINDS:
            raise ValueError(f'Invalid kind for category {source_key}')
        if category_kind != 'mcc':
            normalized_category['kind'] = category_kind
        if item.get('canonicalKeys') is not None:
            normalized_category['canonicalKeys'] = _validate_canonical_keys(
                item.get('canonicalKeys'),
                f'categories[{index}].canonicalKeys',
            )
        normalized_categories.append(normalized_category)

    normalized = {
        'bankId': bank.id,
        'programKey': program_key,
        'programName': program_name,
        'productScope': document.get('productScope'),
        'validity': {
            'from': _iso_datetime(valid_from),
            'to': _iso_datetime(valid_to),
            'confidence': confidence,
        },
        'completeness': completeness,
        'globalExcludedMcc': global_excluded,
        'conditions': _normalize_rule_conditions(document.get('conditions'), 'conditions'),
        'categories': sorted(normalized_categories, key=lambda item: item['sourceKey']),
    }
    if document.get('exclusions') is not None:
        normalized['exclusions'] = _normalize_exclusions(global_excluded, document['exclusions'])
    return {
        'bank': bank,
        'normalized': normalized,
        'valid_from': valid_from,
        'valid_to': valid_to,
        'collected_at': collected_at,
        'source': source,
        'source_type': source_type,
        'source_published_at': published_at,
    }


def _ensure_mcc_codes(codes):
    for code in sorted(set(codes)):
        if db.session.get(MccCode, code) is None:
            db.session.add(MccCode(code=code))


def _revision_to_dict(revision, include_rules=True):
    program = db.session.get(BankCashbackProgram, revision.program_id)
    snapshot = db.session.get(RuleSourceSnapshot, revision.source_snapshot_id)
    result = {
        'id': revision.id,
        'bank_id': program.bank_id,
        'program': {
            'id': program.id,
            'source_key': program.source_key,
            'name': program.name,
            'product_scope': program.product_scope,
        },
        'valid_from': _iso_datetime(revision.valid_from),
        'valid_to': _iso_datetime(revision.valid_to),
        'validity_confidence': revision.validity_confidence,
        'recorded_at': _iso_datetime(revision.recorded_at),
        'last_seen_at': _iso_datetime(revision.last_seen_at),
        'published_recorded_at': _iso_datetime(revision.published_recorded_at),
        'superseded_at': _iso_datetime(revision.superseded_at),
        'completeness': revision.completeness,
        'status': revision.status,
        'source': {
            'type': snapshot.source_type,
            'url': snapshot.source_url,
            'fetched_at': _iso_datetime(snapshot.fetched_at),
            'published_at': _iso_datetime(snapshot.published_at),
            'content_hash': snapshot.content_hash,
            'parser_name': snapshot.parser_name,
            'parser_version': snapshot.parser_version,
        },
    }
    if not include_rules:
        return result

    global_exclusions = BankProgramExclusion.query.filter_by(
        rule_revision_id=revision.id,
    ).order_by(BankProgramExclusion.mcc_code).all()
    program_conditions = BankRuleCondition.query.filter_by(
        rule_revision_id=revision.id,
        category_revision_id=None,
    ).order_by(BankRuleCondition.id).all()
    category_revisions = (
        db.session.query(BankCategoryRevision, BankCategory)
        .join(BankCategory, BankCategory.id == BankCategoryRevision.bank_category_id)
        .filter(BankCategoryRevision.rule_revision_id == revision.id)
        .order_by(BankCategoryRevision.original_name, BankCategory.id)
        .all()
    )
    category_ids = [item.id for item, _ in category_revisions]
    rules_by_category = {key: [] for key in category_ids}
    conditions_by_category = {key: [] for key in category_ids}
    links_by_category = {key: [] for key in category_ids}
    if category_ids:
        for rule in BankCategoryMccRule.query.filter(
            BankCategoryMccRule.category_revision_id.in_(category_ids),
        ).order_by(BankCategoryMccRule.mcc_code).all():
            rules_by_category[rule.category_revision_id].append(rule)
        for condition in BankRuleCondition.query.filter(
            BankRuleCondition.category_revision_id.in_(category_ids),
        ).order_by(BankRuleCondition.id).all():
            conditions_by_category[condition.category_revision_id].append(condition)
        for link, canonical in (
            db.session.query(BankCategoryCanonicalLink, CanonicalCategory)
            .join(CanonicalCategory,
                  CanonicalCategory.key == BankCategoryCanonicalLink.canonical_key)
            .filter(BankCategoryCanonicalLink.category_revision_id.in_(category_ids))
            .order_by(CanonicalCategory.sort_order).all()
        ):
            links_by_category[link.category_revision_id].append((link, canonical))
    categories = []
    for category_revision, category in category_revisions:
        mcc_rules = rules_by_category[category_revision.id]
        conditions = conditions_by_category[category_revision.id]
        links = links_by_category[category_revision.id]
        source_payload = category_revision.source_payload or {}
        categories.append({
            'id': category.id,
            'source_key': category.source_key,
            'source_external_id': category.source_external_id,
            'name': category_revision.original_name,
            'description': category_revision.original_description,
            'kind': category_revision.kind,
            'canonical': [
                {
                    'key': canonical.key,
                    'title': canonical.title,
                    'relation': link.relation,
                    'coverage': link.coverage,
                    'source': link.source,
                }
                for link, canonical in links
            ],
            'completeness': source_payload.get('completeness', revision.completeness),
            'included_mcc': [rule.mcc_code for rule in mcc_rules if rule.effect == 'include'],
            'excluded_mcc': [rule.mcc_code for rule in mcc_rules if rule.effect == 'exclude'],
            'conditions': [
                {
                    'kind': condition.kind,
                    'operator': condition.operator,
                    'value': condition.value,
                    'original_text': condition.original_text,
                }
                for condition in conditions
            ],
        })
    result.update({
        # Unconditional exclusions only, as before; typed ones are listed in ``exclusions``.
        'global_excluded_mcc': [
            item.mcc_code for item in global_exclusions if item.kind == 'always'
        ],
        'exclusions': [
            {'mcc': item.mcc_code, 'kind': item.kind, 'reason': item.reason}
            for item in global_exclusions
        ],
        'conditions': [
            {
                'kind': condition.kind,
                'operator': condition.operator,
                'value': condition.value,
                'original_text': condition.original_text,
            }
            for condition in program_conditions
        ],
        'categories': categories,
    })
    return result


def _import_mcc_snapshot(document):
    """Validate a snapshot and store it as a draft revision.

    Returns ``(revision, created)``. Identical normalized content is idempotent: the existing
    revision is returned and only ``last_seen_at`` moves forward. The caller commits.
    """
    parsed = _normalize_mcc_snapshot(document)
    normalized = parsed['normalized']
    bank = parsed['bank']
    program = BankCashbackProgram.query.filter_by(
        bank_id=bank.id,
        source_key=normalized['programKey'],
    ).first()
    if program is None:
        program = BankCashbackProgram(
            bank_id=bank.id,
            source_key=normalized['programKey'],
            name=normalized['programName'],
            product_scope=normalized['productScope'],
        )
        db.session.add(program)
        db.session.flush()
    else:
        program.name = normalized['programName']
        program.product_scope = normalized['productScope']

    normalized_hash = _sha256_json(normalized)
    existing = BankRuleRevision.query.filter_by(
        program_id=program.id,
        normalized_hash=normalized_hash,
    ).first()
    if existing is not None:
        if _as_utc(parsed['collected_at']) > _as_utc(existing.last_seen_at):
            existing.last_seen_at = parsed['collected_at']
        return existing, False

    raw_content = _canonical_json(document)
    snapshot_hash = hashlib.sha256(raw_content.encode('utf-8')).hexdigest()
    snapshot = RuleSourceSnapshot.query.filter_by(content_hash=snapshot_hash).first()
    if snapshot is None:
        source = parsed['source']
        snapshot = RuleSourceSnapshot(
            source_type=parsed['source_type'],
            source_url=source.get('url'),
            fetched_at=parsed['collected_at'],
            published_at=parsed['source_published_at'],
            content_hash=snapshot_hash,
            raw_content=raw_content,
            parser_name=source.get('parserName'),
            parser_version=source.get('parserVersion'),
        )
        db.session.add(snapshot)
        db.session.flush()

    now = _utc_now()
    revision = BankRuleRevision(
        program_id=program.id,
        valid_from=parsed['valid_from'],
        valid_to=parsed['valid_to'],
        validity_confidence=normalized['validity']['confidence'],
        recorded_at=now,
        last_seen_at=parsed['collected_at'],
        source_snapshot_id=snapshot.id,
        completeness=normalized['completeness'],
        status='draft',
        normalized_hash=normalized_hash,
    )
    db.session.add(revision)
    db.session.flush()

    exclusions = normalized.get('exclusions') or [
        {'mcc': code, 'kind': 'always', 'reason': None}
        for code in normalized['globalExcludedMcc']
    ]
    all_mcc = [item['mcc'] for item in exclusions]
    for item in normalized['categories']:
        all_mcc.extend(item['includedMcc'])
        all_mcc.extend(item['excludedMcc'])
    _ensure_mcc_codes(all_mcc)
    db.session.flush()

    for item in exclusions:
        db.session.add(BankProgramExclusion(
            rule_revision_id=revision.id,
            mcc_code=item['mcc'],
            kind=item['kind'],
            reason=item['reason'],
        ))
    for condition in normalized['conditions']:
        db.session.add(BankRuleCondition(
            rule_revision_id=revision.id,
            kind=condition['kind'],
            operator=condition['operator'],
            value=None if condition['value'] is None else str(condition['value']),
            original_text=condition['originalText'],
        ))
    canonical_cores = _canonical_cores()
    for item in normalized['categories']:
        category = BankCategory.query.filter_by(
            program_id=program.id,
            source_key=item['sourceKey'],
        ).first()
        if category is None:
            category = BankCategory(
                program_id=program.id,
                source_external_id=item['sourceExternalId'],
                source_key=item['sourceKey'],
                created_at=now,
            )
            db.session.add(category)
            db.session.flush()
        category_kind = item.get('kind', 'mcc')
        category_revision = BankCategoryRevision(
            rule_revision_id=revision.id,
            bank_category_id=category.id,
            original_name=item['name'],
            original_description=item['description'],
            source_payload={'completeness': item['completeness']},
            kind=category_kind,
        )
        db.session.add(category_revision)
        db.session.flush()
        for effect, codes in (
            ('include', item['includedMcc']),
            ('exclude', item['excludedMcc']),
        ):
            for code in codes:
                db.session.add(BankCategoryMccRule(
                    category_revision_id=category_revision.id,
                    mcc_code=code,
                    effect=effect,
                ))
        for condition in item['conditions']:
            db.session.add(BankRuleCondition(
                rule_revision_id=revision.id,
                category_revision_id=category_revision.id,
                kind=condition['kind'],
                operator=condition['operator'],
                value=None if condition['value'] is None else str(condition['value']),
                original_text=condition['originalText'],
            ))
        for link in _category_canonical_links(item, category_kind, canonical_cores):
            db.session.add(BankCategoryCanonicalLink(
                category_revision_id=category_revision.id,
                **link,
            ))
    return revision, True


def _canonical_cores():
    cores = {}
    for row in CanonicalCategoryMcc.query.all():
        cores.setdefault(row.canonical_key, []).append(row.mcc_code)
    return [{'key': key, 'core_mcc': codes} for key, codes in cores.items()]


def _category_canonical_links(item, category_kind, canonical_cores):
    """Manual canonicalKeys win; otherwise MCC lists are linked automatically.

    "All purchases" offers span every category, so they are never linked automatically.
    """
    manual = item.get('canonicalKeys')
    if manual is not None:
        relation = 'exact' if len(manual) == 1 else 'broader'
        return [
            {'canonical_key': key, 'relation': relation, 'coverage': None, 'source': 'manual'}
            for key in manual
        ]
    if category_kind == 'all_purchases':
        return []
    included = set(item['includedMcc']) - set(item['excludedMcc'])
    return [
        {
            'canonical_key': link['key'],
            'relation': link['relation'],
            'coverage': link['coverage'],
            'source': 'auto',
        }
        for link in compute_canonical_links(included, canonical_cores)
    ]


def _publish_mcc_revision(revision):
    """Publish a draft and supersede open revisions with the same start. Caller commits."""
    now = _utc_now()
    same_start_revisions = BankRuleRevision.query.filter(
        BankRuleRevision.program_id == revision.program_id,
        BankRuleRevision.status == 'published',
        BankRuleRevision.superseded_at.is_(None),
        BankRuleRevision.valid_from == revision.valid_from,
    ).all()
    for previous in same_start_revisions:
        previous.superseded_at = now
    revision.status = 'published'
    revision.published_recorded_at = now


def _mcc_preview_base(parsed, explicit_id=None):
    program = BankCashbackProgram.query.filter_by(
        bank_id=parsed['bank'].id, source_key=parsed['normalized']['programKey'],
    ).first()
    if explicit_id is not None:
        if isinstance(explicit_id, bool) or not isinstance(explicit_id, int):
            raise ValueError('base_revision_id must be an integer')
        revision = db.session.get(BankRuleRevision, explicit_id)
        if revision is None or program is None or revision.program_id != program.id:
            raise LookupError('MCC base revision not found for this program')
        return revision
    if program is None:
        return None
    query = BankRuleRevision.query.filter_by(program_id=program.id)
    published = query.filter_by(status='published', superseded_at=None).order_by(
        BankRuleRevision.valid_from.desc(), BankRuleRevision.id.desc(),
    ).first()
    return published or query.order_by(BankRuleRevision.id.desc()).first()


def _preview_mcc_snapshot(document, base_revision_id=None):
    parsed = _normalize_mcc_snapshot(document)
    normalized = parsed['normalized']
    base = _mcc_preview_base(parsed, base_revision_id)
    old = None
    if base is not None:
        source = db.session.get(RuleSourceSnapshot, base.source_snapshot_id)
        old = _normalize_mcc_snapshot(json.loads(source.raw_content))['normalized']
        old_payload = _revision_to_dict(base)
        links = {item['source_key']: item['canonical'] for item in old_payload['categories']}
        old = {**old, 'categories': [
            {**item, 'canonicalLinks': sorted([
                {'canonical_key': link['key'], 'relation': link['relation'],
                 'coverage': link['coverage'], 'source': link['source']}
                for link in links.get(item['sourceKey'], [])
            ], key=lambda link: link['canonical_key'])} for item in old['categories']
        ]}
    cores = _canonical_cores()
    proposed = {**normalized, 'categories': [
        {**item, 'canonicalLinks': sorted(
            _category_canonical_links(item, item.get('kind', 'mcc'), cores),
            key=lambda link: link['canonical_key'])}
        for item in normalized['categories']
    ]}
    # Return a valid import document, retaining provenance independently of terms.
    accepted = {
        **normalized, 'schemaVersion': 1, 'kind': 'bank_mcc_rules_snapshot',
        'collectedAt': _iso_datetime(parsed['collected_at']), 'source': parsed['source'],
        'categories': [
            {**{key: value for key, value in item.items() if key != 'sourceExternalId'},
             **({'sourceId': item['sourceExternalId']}
                if item['sourceExternalId'] is not None else {})}
            for item in normalized['categories']
        ],
    }
    if 'exclusions' in normalized:
        accepted['exclusions'] = [{**item, 'mcc': [item['mcc']]}
                                  for item in normalized['exclusions']]
    return {
        'normalized_document': accepted, 'normalized_hash': _sha256_json(normalized),
        'base_revision_id': base.id if base else None,
        'base_hash': base.normalized_hash if base else None,
        'diff': snapshot_diff(old, proposed), 'diagnostics': [],
    }


@app.post('/api/admin/mcc-rule-snapshots/preview')
def preview_mcc_rule_snapshot():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'error': 'JSON body must be an object'}), 400
    try:
        result = _preview_mcc_snapshot(payload.get('document'), payload.get('base_revision_id'))
        return jsonify(result)
    except LookupError as error:
        return jsonify({'error': str(error), 'code': 'mcc_preview_base_not_found'}), 404
    except ValueError as error:
        return jsonify({'error': str(error)}), 400


@app.post('/api/admin/mcc-rule-snapshots')
def create_mcc_rule_snapshot():
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({'error': 'JSON body must be an object'}), 400
    document = payload.get('document')
    try:
        preview = payload.get('preview')
        if preview is not None:
            if not isinstance(preview, dict):
                raise ValueError('preview must be an object')
            current = _preview_mcc_snapshot(document)
            if any(preview.get(key) != current[key] for key in (
                'base_revision_id', 'base_hash', 'normalized_hash',
            )):
                return jsonify({'error': 'MCC preview is stale; review the snapshot again',
                                'code': 'mcc_preview_stale'}), 409
        revision, created = _import_mcc_snapshot(document)
        db.session.commit()
        return jsonify(_revision_to_dict(revision)), 201 if created else 200
    except LookupError as error:
        db.session.rollback()
        return jsonify({'error': str(error)}), 404
    except ValueError as error:
        db.session.rollback()
        return jsonify({'error': str(error)}), 400
    except Exception:
        db.session.rollback()
        raise


@app.post('/api/admin/mcc-rule-revisions/<int:revision_id>/publish')
def publish_mcc_rule_revision(revision_id):
    revision = db.session.get(BankRuleRevision, revision_id)
    if revision is None:
        return jsonify({'error': 'MCC rule revision not found'}), 404
    if revision.status == 'published':
        return jsonify(_revision_to_dict(revision))
    if revision.status != 'draft':
        return jsonify({'error': 'Only draft revisions can be published'}), 409
    _publish_mcc_revision(revision)
    db.session.commit()
    return jsonify(_revision_to_dict(revision))


@app.get('/api/admin/mcc-rule-revisions')
def list_mcc_rule_revisions():
    query = BankRuleRevision.query.join(
        BankCashbackProgram,
        BankCashbackProgram.id == BankRuleRevision.program_id,
    )
    bank_id = request.args.get('bank_id', type=int)
    if bank_id is not None:
        if db.session.get(Bank, bank_id) is None:
            return jsonify({'error': 'Bank not found'}), 404
        query = query.filter(BankCashbackProgram.bank_id == bank_id)
    program_key = request.args.get('program_key')
    if program_key:
        query = query.filter(BankCashbackProgram.source_key == program_key)
    revisions = query.order_by(
        BankRuleRevision.recorded_at.desc(),
        BankRuleRevision.id.desc(),
    ).all()
    return jsonify([_revision_to_dict(revision) for revision in revisions])


@app.post('/api/admin/banks/<int:bank_id>/mcc-rules/auto-import')
def auto_import_bank_mcc_rules(bank_id):
    if db.session.get(Bank, bank_id) is None:
        return jsonify({'error': 'Bank not found'}), 404
    return jsonify({
        'error': 'Automatic MCC source is not configured for this bank yet',
        'code': 'automatic_source_not_configured',
    }), 501


def _rules_revision_query(program_id, as_of, known_at=None):
    query = BankRuleRevision.query.filter(
        BankRuleRevision.program_id == program_id,
        BankRuleRevision.status == 'published',
        BankRuleRevision.valid_from <= as_of,
        db.or_(BankRuleRevision.valid_to.is_(None), BankRuleRevision.valid_to > as_of),
    )
    if known_at is not None:
        query = query.filter(
            BankRuleRevision.published_recorded_at <= known_at,
            db.or_(
                BankRuleRevision.superseded_at.is_(None),
                BankRuleRevision.superseded_at > known_at,
            ),
        )
    return query.order_by(
        BankRuleRevision.valid_from.desc(),
        BankRuleRevision.published_recorded_at.desc(),
        BankRuleRevision.id.desc(),
    ).first()


@app.get('/api/mcc/<string:code>')
def get_mcc_code(code):
    if not MCC_PATTERN.fullmatch(code):
        return jsonify({'error': 'MCC must contain exactly four digits'}), 400
    mcc = db.session.get(MccCode, code)
    if mcc is None:
        return jsonify({'error': 'MCC not found'}), 404
    return jsonify(mcc.to_dict())


@app.get('/api/banks/<int:bank_id>/mcc-rules')
def get_bank_mcc_rules(bank_id):
    bank = db.session.get(Bank, bank_id)
    if bank is None:
        return jsonify({'error': 'Bank not found'}), 404
    try:
        as_of = _parse_rule_datetime(
            request.args.get('as_of') or _utc_now().isoformat(),
            'as_of',
        )
        known_at_value = request.args.get('known_at')
        known_at = (
            _parse_rule_datetime(known_at_value, 'known_at')
            if known_at_value
            else None
        )
    except ValueError as error:
        return jsonify({'error': str(error)}), 400

    programs_query = BankCashbackProgram.query.filter_by(bank_id=bank.id)
    program_key = request.args.get('program_key')
    if program_key:
        programs_query = programs_query.filter_by(source_key=program_key)
    revisions = []
    for program in programs_query.order_by(BankCashbackProgram.id):
        revision = _rules_revision_query(program.id, as_of, known_at)
        if revision is not None:
            revisions.append(_revision_to_dict(revision))
    return jsonify({
        'bank': bank.to_dict(),
        'as_of': _iso_datetime(as_of),
        'known_at': _iso_datetime(known_at),
        'rules': revisions,
    })


@app.get('/api/banks/<int:bank_id>/categories/<int:category_id>/mcc-rules')
def get_bank_category_mcc_rules(bank_id, category_id):
    category = db.session.get(BankCategory, category_id)
    program = (
        db.session.get(BankCashbackProgram, category.program_id)
        if category is not None
        else None
    )
    if category is None or program is None or program.bank_id != bank_id:
        return jsonify({'error': 'Bank category not found'}), 404
    try:
        as_of = _parse_rule_datetime(
            request.args.get('as_of') or _utc_now().isoformat(),
            'as_of',
        )
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    revision = _rules_revision_query(program.id, as_of)
    if revision is None:
        return jsonify({'error': 'MCC rules not found for the requested date'}), 404
    payload = _revision_to_dict(revision)
    selected = next(
        (item for item in payload['categories'] if item['id'] == category.id),
        None,
    )
    if selected is None:
        return jsonify({'error': 'Category has no rules for the requested date'}), 404
    return jsonify({
        'bank_id': bank_id,
        'program': payload['program'],
        'valid_from': payload['valid_from'],
        'valid_to': payload['valid_to'],
        'validity_confidence': payload['validity_confidence'],
        'completeness': payload['completeness'],
        'source': payload['source'],
        'global_excluded_mcc': payload['global_excluded_mcc'],
        'exclusions': payload['exclusions'],
        'program_conditions': payload['conditions'],
        'category': selected,
    })


def _published_payloads(as_of):
    """Yield (bank, revision payload) for every program with rules valid at ``as_of``."""
    programs = (
        db.session.query(BankCashbackProgram, Bank)
        .join(Bank, Bank.id == BankCashbackProgram.bank_id)
        .order_by(Bank.name, BankCashbackProgram.id)
        .all()
    )
    for program, bank in programs:
        revision = _rules_revision_query(program.id, as_of)
        if revision is not None:
            yield bank, _revision_to_dict(revision)


def _as_of_argument():
    return _parse_rule_datetime(request.args.get('as_of') or _utc_now().isoformat(), 'as_of')


def list_mcc_codes():
    """The whole MCC reference without long descriptions, for client-side search."""
    return jsonify([
        {'code': code, 'title': title}
        for code, title in db.session.query(MccCode.code, MccCode.title).order_by(MccCode.code)
    ])


# Offer periods are stored as naive project-local (Europe/Moscow, no DST) datetimes.
MOSCOW_TZ = MOSCOW


def _active_offers_by_bank(as_of):
    """Offers whose period covers ``as_of``, grouped by the bank of their card."""
    moment = as_of.astimezone(MOSCOW_TZ).replace(tzinfo=None)
    rows = (
        db.session.query(CashbackCategory, BankCard.bank_id)
        .join(BankCard, BankCard.id == CashbackCategory.card_id)
        .filter(CashbackCategory.start_date <= moment, CashbackCategory.end_date > moment)
        .all()
    )
    result = {}
    for offer, bank_id in rows:
        result.setdefault(bank_id, []).append(offer)
    return result


def _mcc_bank_rows(code, as_of):
    """Per bank with rules valid at ``as_of``: (bank, evaluation, earning offer ids,
    the bank's offers in that period). The single resolution behind bank-rules and the
    payment card suggestion."""
    offers = _active_offers_by_bank(as_of)
    rows = []
    for bank, payload in _published_payloads(as_of):
        bank_offers = offers.get(bank.id, [])
        evaluation = _evaluate_mcc_in_revision(payload, code)
        earning_ids = _offers_earning_mcc(bank_offers, payload, evaluation, code)
        rows.append((bank, evaluation, earning_ids, bank_offers))
    return rows


PAYMENT_CARD_SUGGESTION_ALTERNATIVES = 2


def _mcc_card_suggestion(code, day):
    """Which active card earns the most for ``code`` on the civil ``day``.

    Offers come from the same resolution as /api/mcc/{code}/bank-rules and are ranked
    like the Benefit screen's «Повышенный кешбэк»: selected and bank-confirmed offers,
    highest percent first; offers on inactive cards are skipped. Status is ``best``,
    ``no_bonus`` (rules exist, nothing earns more than the base rate) or ``no_rules``.
    """
    # Noon keeps the moment inside the Moscow day for offer and rule periods.
    as_of = datetime(day.year, day.month, day.day, 12, tzinfo=MOSCOW).astimezone(timezone.utc)
    rows = _mcc_bank_rows(code, as_of)
    candidates = []
    for bank, _, earning_ids, bank_offers in rows:
        earning = set(earning_ids)
        for offer in bank_offers:
            card = offer.card
            if (
                offer.id in earning
                and offer.is_selected
                and offer.is_bank_confirmed
                and card is not None
                and card.is_active is not False
            ):
                candidates.append((offer, card, bank))
    candidates.sort(key=lambda item: (-item[0].cashback_percent, item[1].id, item[0].id))

    def option(offer, card, bank):
        return {
            'offer_id': offer.id,
            'card_id': card.id,
            'bank_id': bank.id,
            'bank_name': bank.name,
            'last_four_digits': card.last_four_digits,
            'category_name': offer.name,
            'category_type': offer.category_type,
            'cashback_percent': offer.cashback_percent,
        }

    options = []
    seen_cards = set()
    for offer, card, bank in candidates:
        if card.id in seen_cards:
            continue
        seen_cards.add(card.id)
        options.append(option(offer, card, bank))
    if options:
        status = 'best'
    elif rows:
        status = 'no_bonus'
    else:
        status = 'no_rules'
    return {
        'mcc_code': code,
        'as_of': day.isoformat(),
        'status': status,
        'best': options[0] if options else None,
        'alternatives': options[1:1 + PAYMENT_CARD_SUGGESTION_ALTERNATIVES],
    }


@app.get('/api/mcc/<string:code>/bank-rules')
def get_mcc_bank_rules(code):
    if not MCC_PATTERN.fullmatch(code):
        return jsonify({'error': 'MCC must contain exactly four digits'}), 400
    try:
        as_of = _as_of_argument()
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    mcc = db.session.get(MccCode, code)
    canonical = (
        db.session.query(CanonicalCategory)
        .join(CanonicalCategoryMcc, CanonicalCategoryMcc.canonical_key == CanonicalCategory.key)
        .filter(CanonicalCategoryMcc.mcc_code == code)
        .order_by(CanonicalCategory.sort_order)
        .all()
    )
    banks = [
        {'bank': bank.to_dict(), **evaluation, 'offer_ids': earning_ids}
        for bank, evaluation, earning_ids, _ in _mcc_bank_rows(code, as_of)
    ]
    return jsonify({
        'mcc': mcc.to_dict() if mcc is not None else {'code': code},
        'as_of': _iso_datetime(as_of),
        'canonical': [_canonical_category_to_dict(item) for item in canonical],
        'banks': banks,
    })


def _mcc_titles(codes):
    if not codes:
        return {}
    return dict(
        db.session.query(MccCode.code, MccCode.title).filter(MccCode.code.in_(set(codes)))
    )


@app.get('/api/cashback/<int:offer_id>/mcc-rules')
def get_offer_mcc_rules(offer_id):
    """The published bank category behind one card offer, with titled MCC lists."""
    offer = db.session.get(CashbackCategory, offer_id)
    card = db.session.get(BankCard, offer.card_id) if offer is not None else None
    if offer is None or card is None:
        return jsonify({'error': 'Cashback category not found'}), 404
    try:
        as_of = _as_of_argument() if request.args.get('as_of') else None
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    if as_of is None:
        # Today when the offer is running, otherwise midday of its first day:
        # date-only rule validity is stored as UTC midnight, which is later than
        # Moscow midnight, so the first instant of the offer would miss it.
        start = offer.start_date.replace(tzinfo=MOSCOW_TZ).astimezone(timezone.utc)
        end = offer.end_date.replace(tzinfo=MOSCOW_TZ).astimezone(timezone.utc)
        now = _utc_now()
        as_of = now if start <= now < end else start + timedelta(hours=12)

    name = normalize_category_name(offer.name)
    programs = BankCashbackProgram.query.filter_by(bank_id=card.bank_id).order_by(
        BankCashbackProgram.id,
    )
    for program in programs:
        revision = _rules_revision_query(program.id, as_of)
        if revision is None:
            continue
        payload = _revision_to_dict(revision)
        category = next(
            (item for item in payload['categories']
             if normalize_category_name(item['name']) == name),
            None,
        )
        if category is None:
            continue
        titles = _mcc_titles([
            *category['included_mcc'],
            *category['excluded_mcc'],
            *(item['mcc'] for item in payload['exclusions']),
        ])
        return jsonify(_offer_mcc_payload(offer, card.bank_id, as_of, payload, category, titles))
    return jsonify({'error': 'MCC rules for this category are not published'}), 404


def _build_mcc_offline_snapshot(as_of_value=None):
    """Complete authenticated offline search snapshot for the requested instant.

    Load revisions and offers once. Never issue one HTTP/SQL lookup per MCC.
    Offer rules follow the explicit as_of semantics of the single-offer route.
    """
    as_of = _parse_rule_datetime(as_of_value or _utc_now().isoformat(), 'as_of')
    catalogue = MccCode.query.order_by(MccCode.code).all()
    titles = {item.code: item.title for item in catalogue}
    canonical_by_code = {}
    for code, category in (
        db.session.query(CanonicalCategoryMcc.mcc_code, CanonicalCategory)
        .join(CanonicalCategory, CanonicalCategory.key == CanonicalCategoryMcc.canonical_key)
        .order_by(CanonicalCategory.sort_order)
        .all()
    ):
        canonical_by_code.setdefault(code, []).append(_canonical_category_to_dict(category))
    published = list(_published_payloads(as_of))
    active_offers = _active_offers_by_bank(as_of)
    lookups = {}
    for mcc in catalogue:
        banks = []
        for bank, payload in published:
            evaluation = _evaluate_mcc_in_revision(payload, mcc.code)
            banks.append({
                'bank': bank.to_dict(), **evaluation,
                'offer_ids': _offers_earning_mcc(
                    active_offers.get(bank.id, []), payload, evaluation, mcc.code,
                ),
            })
        lookups[mcc.code] = {
            'mcc': mcc.to_dict(), 'as_of': _iso_datetime(as_of),
            'canonical': canonical_by_code.get(mcc.code, []), 'banks': banks,
        }
    offer_rules = {}
    for offer, bank_id in (
        db.session.query(CashbackCategory, BankCard.bank_id)
        .join(BankCard, BankCard.id == CashbackCategory.card_id).all()
    ):
        offer_rules[str(offer.id)] = None
        for bank, payload in published:
            if bank.id != bank_id:
                continue
            category = next((item for item in payload['categories']
                             if normalize_category_name(item['name'])
                             == normalize_category_name(offer.name)), None)
            if category is not None:
                offer_rules[str(offer.id)] = _offer_mcc_payload(
                    offer, bank_id, as_of, payload, category, titles,
                )
                break
    return compact_snapshot({
        'schema_version': 1, 'as_of': _iso_datetime(as_of),
        'generated_at': _iso_datetime(_utc_now()),
        'catalogue': [{'code': item.code, 'title': item.title} for item in catalogue],
        'lookups': lookups, 'offer_rules': offer_rules,
    })


# Versioned rule content is immutable inside the cache. Dynamic personal-offer
# bindings are rebuilt separately, never repeated for every MCC.
_MCC_V3_RULE_CACHE = OrderedDict()
_MCC_V3_RULE_CACHE_LIMIT = 4
_MCC_V3_RULE_CACHE_LOCK = RLock()


def _mcc_source_hash(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                         default=lambda item: item.isoformat())
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def _mcc_v3_source(as_of_value, auth_user_id):
    as_of = _parse_rule_datetime(
        as_of_value or _utc_now().astimezone(MOSCOW).date().isoformat(), 'as_of',
    )
    mcc = {item.code: item.to_dict() for item in MccCode.query.order_by(MccCode.code).all()}
    canonical = {item.key: _canonical_category_to_dict(item)
                 for item in CanonicalCategory.query.order_by(CanonicalCategory.sort_order).all()}
    canonical_mcc = {}
    for code, key in (
        db.session.query(CanonicalCategoryMcc.mcc_code, CanonicalCategoryMcc.canonical_key)
        .join(CanonicalCategory, CanonicalCategory.key == CanonicalCategoryMcc.canonical_key)
        .order_by(CanonicalCategory.sort_order, CanonicalCategoryMcc.mcc_code).all()
    ):
        canonical_mcc.setdefault(code, []).append(key)
    selected, banks, program_versions = [], {}, []
    for program, bank in (
        db.session.query(BankCashbackProgram, Bank)
        .join(Bank, Bank.id == BankCashbackProgram.bank_id)
        .order_by(Bank.name, BankCashbackProgram.id).all()
    ):
        revision = _rules_revision_query(program.id, as_of)
        if revision is not None:
            selected.append(revision)
            banks[str(bank.id)] = bank.to_dict()
            program_versions.append([program.id, program.source_key, program.name,
                                     program.product_scope])
    revision_versions = [
        [getattr(item, column.name) for column in BankRuleRevision.__table__.columns]
        for item in selected
    ]
    category_identities = [list(row) for row in db.session.query(
        BankCategoryRevision.rule_revision_id, BankCategoryRevision.bank_category_id,
    ).filter(BankCategoryRevision.rule_revision_id.in_([item.id for item in selected]))
        .order_by(BankCategoryRevision.rule_revision_id,
                  BankCategoryRevision.bank_category_id).all()]
    source_ids = {item.source_snapshot_id for item in selected}
    source_versions = [list(row) for row in db.session.query(
        RuleSourceSnapshot.id, RuleSourceSnapshot.source_type, RuleSourceSnapshot.source_url,
        RuleSourceSnapshot.fetched_at, RuleSourceSnapshot.published_at,
        RuleSourceSnapshot.content_hash, RuleSourceSnapshot.parser_name,
        RuleSourceSnapshot.parser_version,
    ).filter(RuleSourceSnapshot.id.in_(source_ids)).order_by(RuleSourceSnapshot.id).all()]
    # Revisions and their child rules are immutable after import. The normalized
    # hash identifies them; publishing/importing changes the selected revision.
    rules_version = _mcc_source_hash([
        'mcc-index-v3.0', mcc, canonical, canonical_mcc, banks,
        program_versions, revision_versions, category_identities, source_versions,
    ])
    offers = db.session.query(
        CashbackCategory.id, BankCard.bank_id, CashbackCategory.name,
        CashbackCategory.start_date, CashbackCategory.end_date,
    ).join(BankCard, BankCard.id == CashbackCategory.card_id).order_by(CashbackCategory.id).all()
    moment = as_of.astimezone(MOSCOW).replace(tzinfo=None)
    bindings_version = _mcc_source_hash([
        auth_user_id, rules_version, [[offer_id, bank_id, name, start, end, start <= moment < end]
                       for offer_id, bank_id, name, start, end in offers],
    ])
    manifest = {
        'schema_version': 3, 'as_of': _iso_datetime(as_of),
        'rules_version': rules_version, 'bindings_version': bindings_version,
        'content_version': _mcc_source_hash([
            3, auth_user_id, _iso_datetime(as_of), rules_version, bindings_version,
        ]),
    }
    return manifest, selected, banks, mcc, canonical, canonical_mcc, offers, as_of


def _versioned_mcc_snapshot(as_of_value, auth_user_id, manifest_only=False):
    source = _mcc_v3_source(as_of_value, auth_user_id)
    manifest, selected, banks, mcc, canonical, canonical_mcc, offers, as_of = source
    etag = f"mcc-v3-{manifest['content_version']}"
    if request.if_none_match.contains_weak(etag):
        response = Response(status=304)
    elif manifest_only:
        response = jsonify(manifest)
    else:
        rules_version = manifest['rules_version']
        with _MCC_V3_RULE_CACHE_LOCK:
            content = _MCC_V3_RULE_CACHE.get(rules_version)
            if content is not None:
                _MCC_V3_RULE_CACHE.move_to_end(rules_version)
        if content is None:
            content = build_rule_content(
                [_revision_to_dict(item) for item in selected],
                banks, mcc, canonical, canonical_mcc,
            )
            with _MCC_V3_RULE_CACHE_LOCK:
                _MCC_V3_RULE_CACHE[rules_version] = content
                while len(_MCC_V3_RULE_CACHE) > _MCC_V3_RULE_CACHE_LIMIT:
                    _MCC_V3_RULE_CACHE.popitem(last=False)
        response = jsonify({
            **manifest, **content, 'generated_at': _iso_datetime(_utc_now()),
            'offer_bindings': build_offer_bindings(offers, content['revisions'], as_of),
        })
    # A weak validator deliberately ignores generated_at while representing the
    # exact same semantic content. Validators never cross authenticated accounts.
    response.set_etag(etag, weak=True)
    response.headers['Cache-Control'] = 'private, max-age=0, must-revalidate'
    response.vary.add('Authorization')
    return response


app.register_blueprint(
    create_mcc_blueprint(list_mcc_codes, _build_mcc_offline_snapshot, _versioned_mcc_snapshot),
    url_prefix='/api/mcc',
)


def _canonical_category_to_dict(category, core_mcc=None):
    result = {
        'key': category.key,
        'title': category.title,
        'group_key': category.group_key,
        'group_title': category.group_title,
        'aliases': category.aliases or [],
        'default_priority': category.default_priority,
    }
    if core_mcc is not None:
        result['core_mcc'] = core_mcc
    return result


def _build_offer_canonical_resolver():
    """Map personal offers to canonical categories.

    An offer whose bank has published rules with a category of the same name inherits that
    category's links (the precise path, by MCC). Otherwise name rules suggest keys. Rules are
    matched by name across the bank's current published revisions, because category meaning
    rarely changes between months while offers span the whole year.
    """
    sort_order = dict(db.session.query(CanonicalCategory.key, CanonicalCategory.sort_order))
    if not sort_order:
        return lambda offer: []
    card_banks = dict(db.session.query(BankCard.id, BankCard.bank_id))
    rows = (
        db.session.query(
            BankCashbackProgram.bank_id,
            BankRuleRevision.id,
            BankCategoryRevision.original_name,
            BankCategoryCanonicalLink.canonical_key,
        )
        .join(BankRuleRevision, BankRuleRevision.program_id == BankCashbackProgram.id)
        .join(BankCategoryRevision, BankCategoryRevision.rule_revision_id == BankRuleRevision.id)
        .join(
            BankCategoryCanonicalLink,
            BankCategoryCanonicalLink.category_revision_id == BankCategoryRevision.id,
        )
        .filter(
            BankRuleRevision.status == 'published',
            BankRuleRevision.superseded_at.is_(None),
        )
        .order_by(BankRuleRevision.valid_from, BankRuleRevision.id)
        .all()
    )
    by_name = {}
    for bank_id, revision_id, name, key in rows:
        slot = (bank_id, normalize_category_name(name))
        current = by_name.get(slot)
        if current is None or current[0] != revision_id:
            # A later revision of the same name replaces the earlier links.
            current = (revision_id, [])
            by_name[slot] = current
        current[1].append(key)

    def resolve(offer):
        match = by_name.get((card_banks.get(offer.card_id), normalize_category_name(offer.name)))
        keys = match[1] if match else resolve_canonical_by_name(offer.name)
        return sorted((key for key in set(keys) if key in sort_order), key=sort_order.get)

    return resolve


def _offer_canonical_keys(offer):
    if not has_request_context():
        return _build_offer_canonical_resolver()(offer)
    resolver = g.get('offer_canonical_resolver')
    if resolver is None:
        resolver = _build_offer_canonical_resolver()
        g.offer_canonical_resolver = resolver
    return resolver(offer)


@app.get('/api/canonical-categories')
def list_canonical_categories():
    cores = {}
    for row in CanonicalCategoryMcc.query.order_by(CanonicalCategoryMcc.mcc_code):
        cores.setdefault(row.canonical_key, []).append(row.mcc_code)
    categories = CanonicalCategory.query.order_by(CanonicalCategory.sort_order).all()
    return jsonify([
        _canonical_category_to_dict(item, cores.get(item.key, [])) for item in categories
    ])


@app.get('/api/canonical-categories/<string:key>/bank-categories')
def get_canonical_bank_categories(key):
    category = db.session.get(CanonicalCategory, key)
    if category is None:
        return jsonify({'error': 'Canonical category not found'}), 404
    try:
        as_of = _as_of_argument()
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    offers = []
    for bank, payload in _published_payloads(as_of):
        for item in payload['categories']:
            link = next((link for link in item['canonical'] if link['key'] == key), None)
            if link is None:
                continue
            offers.append({
                'bank': bank.to_dict(),
                'program': payload['program'],
                'revision_id': payload['id'],
                'category': {
                    'id': item['id'],
                    'name': item['name'],
                    'kind': item['kind'],
                    'included_mcc': item['included_mcc'],
                    'conditions': item['conditions'],
                },
                'relation': link['relation'],
                'coverage': link['coverage'],
                'link_source': link['source'],
                'also_covers': [
                    other['key'] for other in item['canonical'] if other['key'] != key
                ],
            })
    return jsonify({
        'category': _canonical_category_to_dict(category),
        'as_of': _iso_datetime(as_of),
        'bank_categories': offers,
    })


CANONICAL_ALIAS_MAX_LENGTH = 64
CANONICAL_ALIAS_MAX_COUNT = 40


def _validated_canonical_aliases(value):
    """Trimmed search synonyms in the given order, without case-insensitive repeats."""
    if not isinstance(value, list):
        raise ValueError('aliases must be a list of strings')
    aliases, seen = [], set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError('aliases must be a list of strings')
        alias = ' '.join(item.split())
        if not alias:
            continue
        if len(alias) > CANONICAL_ALIAS_MAX_LENGTH:
            raise ValueError(f'alias is longer than {CANONICAL_ALIAS_MAX_LENGTH} characters')
        folded = alias.lower().replace('ё', 'е')
        if folded not in seen:
            seen.add(folded)
            aliases.append(alias)
    if len(aliases) > CANONICAL_ALIAS_MAX_COUNT:
        raise ValueError(f'at most {CANONICAL_ALIAS_MAX_COUNT} aliases are allowed')
    return aliases


@app.put('/api/canonical-categories/<string:key>')
def update_canonical_category(key):
    """Replace the search synonyms of a unified category; MCC links stay untouched."""
    category = db.session.get(CanonicalCategory, key)
    if category is None:
        return jsonify({'error': 'Canonical category not found'}), 404
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or 'aliases' not in payload:
        return jsonify({'error': 'aliases are required'}), 400
    try:
        category.aliases = _validated_canonical_aliases(payload['aliases'])
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    db.session.commit()
    cores = [row.mcc_code for row in CanonicalCategoryMcc.query
             .filter_by(canonical_key=key).order_by(CanonicalCategoryMcc.mcc_code)]
    return jsonify(_canonical_category_to_dict(category, cores))


RUSSIAN_MONTHS = {
    'января': 1,
    'февраля': 2,
    'марта': 3,
    'апреля': 4,
    'мая': 5,
    'июня': 6,
    'июля': 7,
    'августа': 8,
    'сентября': 9,
    'октября': 10,
    'ноября': 11,
    'декабря': 12,
}


def _parse_import_datetime(value):
    if not isinstance(value, str):
        raise ValueError('generatedAt must be an ISO date')
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone(timedelta(hours=3)))


def _next_month(value):
    if value.month == 12:
        return datetime(value.year + 1, 1, 1)
    return datetime(value.year, value.month + 1, 1)


def _category_period(generated_at, expires_in_label):
    start = datetime(generated_at.year, generated_at.month, 1)
    default_end = _next_month(start)
    if not expires_in_label:
        return start, default_end

    label = str(expires_in_label).strip().lower()
    # Ozon's «Копится до 11 декабря» is the cashback payout date; the
    # categories themselves still cover the calendar month. Older extension
    # builds exported it as the expiry, so ignore it here as well.
    if label.startswith('копится'):
        return start, default_end
    days_match = re.search(r'ещ[её]\s+(\d+)\s+д', label)
    if days_match:
        end = datetime(
            generated_at.year,
            generated_at.month,
            generated_at.day,
        ) + timedelta(days=int(days_match.group(1)))
        return start, default_end if end <= start else end

    date_match = re.search(r'до\s+(\d{1,2})\s+([а-яё]+)', label)
    if date_match and date_match.group(2) in RUSSIAN_MONTHS:
        month = RUSSIAN_MONTHS[date_match.group(2)]
        year = generated_at.year
        end_date = datetime(year, month, int(date_match.group(1)))
        if end_date.date() < generated_at.date():
            end_date = end_date.replace(year=year + 1)
        return start, end_date + timedelta(days=1)

    return start, default_end


def _resolve_import_card(bank_id, user_id, explicit_card_ids):
    bank_name = BANK_IMPORT_NAMES.get(bank_id)
    if bank_name is None:
        return None, f'Unsupported bank: {bank_id}'

    bank = _resolve_rules_bank(bank_id)
    if bank is None:
        return None, f'Bank is not configured: {bank_name}'

    explicit_id = explicit_card_ids.get(bank_id)
    query = BankCard.query.filter_by(bank_id=bank.id, user_id=user_id)
    if explicit_id is not None:
        card = query.filter_by(id=explicit_id).first()
        if card is None:
            return None, f'Card {explicit_id} does not belong to user {user_id} and {bank_name}'
        return card, None

    cards = query.filter_by(user_id=user_id, is_active=True).all()
    if len(cards) != 1:
        return None, f'Expected one active {bank_name} card for user {user_id}, found {len(cards)}'
    return cards[0], None


def _import_change_fields(category, was_confirmed):
    return {
        'confirmed': bool(
            was_confirmed if was_confirmed is not None else category.is_bank_confirmed
        ),
        'values': (
            category.cashback_percent,
            category.end_date,
            bool(category.is_selected),
            category.description,
            category.max_cashback_amount,
            category.min_purchase_amount,
        ),
    }


def _import_change_status(before, category):
    """What one import did to a category, for the import summary."""
    if before is None:
        return 'added'
    if category.is_bank_confirmed and not before['confirmed']:
        return 'confirmed'
    after = _import_change_fields(category, category.is_bank_confirmed)
    if after['values'] != before['values'] or after['confirmed'] != before['confirmed']:
        return 'changed'
    return 'unchanged'


def _selection_is_locked(bank_result, categories):
    selection = bank_result.get('selection') or {}
    explicit_value = selection.get('isLocked')
    if isinstance(explicit_value, bool):
        return explicit_value

    return False


def _normalize_import_category_type(value):
    return value if value in ('standard', 'stackable_bonus', 'task_bonus') else 'standard'


def _amount_value(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _amount_from_match(match):
    if match is None:
        return None
    return float(re.sub(r'[\s\u00a0\u202f]', '', match.group(1)).replace(',', '.'))


def _extract_cashback_amounts(imported):
    max_amount = _amount_value(imported.get('maxCashbackAmount'))
    min_amount = _amount_value(imported.get('minPurchaseAmount'))
    source_text = f"{imported.get('subtitle') or ''}\n{imported.get('description') or ''}"
    amount = r'(\d[\d\s\u00a0\u202f]*(?:[.,]\d+)?)'
    currency = r'(?:₽|руб(?:ль|ля|лей)?\.?|р\.)'

    if max_amount is None:
        max_patterns = (
            rf'к[еэ]шб[еэ]к\s+до\s+{amount}\s*{currency}',
            rf'лимит\s+к[еэ]шб[еэ]ка[^\d]{{0,40}}{amount}\s*{currency}',
            rf'максимальн(?:ый|ая|ое)\s+(?:размер\s+|сумма\s+)?к[еэ]шб[еэ]к(?:а)?[^\d]{{0,20}}{amount}\s*{currency}',
            rf'к[еэ]шб[еэ]к(?:а)?\s+(?:не\s+более|максимум)\s+{amount}\s*{currency}',
            rf'не\s+более\s+{amount}\s*{currency}\s+к[еэ]шб[еэ]к(?:а)?',
        )
        for pattern in max_patterns:
            max_amount = _amount_from_match(re.search(pattern, source_text, re.IGNORECASE))
            if max_amount is not None:
                break

    if min_amount is None:
        min_patterns = (
            rf'(?:покупк[а-яё]*|заказ[а-яё]*|чек[а-яё]*)[^.\n]{{0,60}}?\s(?:от|не\s+менее)\s+{amount}\s*{currency}',
            rf'минимальн[а-яё]*\s+(?:сумм[а-яё]*|чек[а-яё]*)[^\d]{{0,30}}{amount}\s*{currency}',
        )
        for pattern in min_patterns:
            min_amount = _amount_from_match(re.search(pattern, source_text, re.IGNORECASE))
            if min_amount is not None:
                break

    return max_amount, min_amount


def _clean_category_description(bank_id, description):
    if not isinstance(description, str) or not description.strip():
        return None

    amount = r'\d[\d\s\u00a0\u202f]*(?:[.,]\d+)?'
    currency = r'(?:₽|руб(?:ль|ля|лей)?\.?|р\.)'
    cleaned = re.sub(
        rf'(?:к[еэ]шб[еэ]к\s+до\s+{amount}\s*{currency}'
        rf'|лимит\s+к[еэ]шб[еэ]ка[^\d]{{0,40}}{amount}\s*{currency})\.?\s*',
        '',
        description,
        flags=re.IGNORECASE,
    )
    if bank_id == 'vtb':
        cleaned = re.sub(
            r'МСС\s*[—–-]\s*это\s+код\s+вида\s+деятельности\s+продавца\.\s*'
            r'По\s+нему\s+банк\s+определяет\s+категорию\s+покупки\s+для\s+'
            r'расчета\s+кешбэка\.?\s*',
            '',
            cleaned,
            flags=re.IGNORECASE,
        )

    lines = [re.sub(r'\s+', ' ', line).strip() for line in cleaned.splitlines()]
    cleaned = '\n'.join(line for line in lines if line)
    return cleaned or None


def _find_imported_category(card_id, name, start_date, category_type):
    """The stored offer an imported category updates.

    An older import may have kept Alfa's Latin lookalike letters ("Kниги"); such a row is
    renamed to the cleaned name instead of being duplicated next to it.
    """
    candidates = CashbackCategory.query.filter_by(
        card_id=card_id,
        start_date=start_date,
        category_type=category_type,
    ).order_by(CashbackCategory.id).all()
    exact = next((item for item in candidates if item.name == name), None)
    if exact is not None:
        return exact
    legacy = next(
        (item for item in candidates if fold_latin_lookalikes(item.name) == name),
        None,
    )
    if legacy is not None:
        legacy.name = name
    return legacy


@app.route('/api/cashback/import', methods=['POST'])
def import_cashback():
    payload = request.get_json(silent=True) or {}
    document = payload.get('document')
    user_id = payload.get('user_id')
    explicit_card_ids = payload.get('card_ids') or {}

    if not isinstance(document, dict):
        return jsonify({'error': 'A cashback import document is required'}), 400
    if document.get('schemaVersion') != 1 or not isinstance(document.get('banks'), list):
        return jsonify({'error': 'Unsupported cashback import document'}), 400
    if not isinstance(user_id, int) or db.session.get(CardUser, user_id) is None:
        return jsonify({'error': 'A valid user_id is required'}), 400

    try:
        generated_at = _parse_import_datetime(document.get('generatedAt'))
    except (TypeError, ValueError) as error:
        return jsonify({'error': str(error)}), 400

    created = 0
    updated = 0
    skipped = []
    skipped_categories = []
    category_changes = []
    imported_banks = []
    name_limit = CashbackCategory.__table__.c.name.type.length

    try:
        for bank_result in document['banks']:
            bank_id = bank_result.get('bankId')
            categories = bank_result.get('categories')
            if bank_result.get('authenticationStatus') != 'authenticated':
                skipped.append({'bank_id': bank_id, 'reason': 'Bank is not authenticated'})
                continue
            if not isinstance(categories, list):
                skipped.append({'bank_id': bank_id, 'reason': 'Categories are missing'})
                continue

            card, error = _resolve_import_card(bank_id, user_id, explicit_card_ids)
            if error:
                skipped.append({'bank_id': bank_id, 'reason': error})
                continue

            max_selectable = (bank_result.get('selection') or {}).get('maxSelectable')
            selection_locked = _selection_is_locked(bank_result, categories)
            if isinstance(max_selectable, int) and max_selectable > 0:
                card.max_cashback_categories = max_selectable

            bank_count = 0
            selected_standard_count = 0
            # A fresh successful snapshot supersedes previous bank evidence,
            # including categories absent from the new result.
            # Remembered before the reset so a still-confirmed category is not
            # reported as newly confirmed.
            confirmed_before = {}
            for existing in CashbackCategory.query.filter(
                CashbackCategory.card_id == card.id,
                CashbackCategory.start_date <= generated_at,
                CashbackCategory.end_date > generated_at,
            ):
                confirmed_before[existing.id] = bool(existing.is_bank_confirmed)
                existing.is_bank_confirmed = False
            for imported in categories:
                name = fold_latin_lookalikes(str(imported.get('name') or '').strip())
                percent = imported.get('percent')
                if not name or not isinstance(percent, (int, float)):
                    continue
                # A name the column cannot hold is a parsing mistake on the
                # bank page (a title glued to its description). Leave it out
                # and report it instead of failing the whole import.
                if len(name) > name_limit:
                    skipped_categories.append({
                        'bank_id': bank_id,
                        'name': name,
                        'reason': f'Name is longer than {name_limit} characters',
                    })
                    continue

                category_type = _normalize_import_category_type(imported.get('type'))
                start_date, end_date = _category_period(
                    generated_at,
                    imported.get('expiresInLabel'),
                )
                category = _find_imported_category(card.id, name, start_date, category_type)
                before = None
                if category is None:
                    category = CashbackCategory(
                        card_id=card.id,
                        name=name,
                        start_date=start_date,
                        category_type=category_type,
                    )
                    db.session.add(category)
                    created += 1
                else:
                    updated += 1
                    before = _import_change_fields(category, confirmed_before.get(category.id))

                category.end_date = end_date
                category.cashback_percent = float(percent)
                bank_selected = imported.get('selected') is True
                category.is_bank_confirmed = bank_selected and (
                    imported.get('confirmed') is True or selection_locked
                )
                # Preserve the desired selection until the bank confirms it.
                category.is_selected = bank_selected or bool(category.is_selected)
                category.description = _clean_category_description(
                    bank_id,
                    imported.get('description'),
                )
                max_amount, min_amount = _extract_cashback_amounts(imported)
                # A snapshot taken without the bank's detail sheet (for example
                # Ozon's selection list) must not erase a cap read earlier.
                if max_amount is not None:
                    category.max_cashback_amount = max_amount
                if min_amount is not None:
                    category.min_purchase_amount = min_amount
                category.is_selection_locked = selection_locked
                if category.is_selected and category_type == 'standard':
                    selected_standard_count += 1
                bank_count += 1
                category_changes.append({
                    'bank_id': bank_id,
                    'name': name,
                    'status': _import_change_status(before, category),
                })

            if not isinstance(max_selectable, int) and selected_standard_count > (
                card.max_cashback_categories or 0
            ):
                card.max_cashback_categories = selected_standard_count

            imported_banks.append({
                'bank_id': bank_id,
                'card_id': card.id,
                'categories': bank_count,
                'selection_locked': selection_locked,
            })

        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return jsonify({
        'created': created,
        'updated': updated,
        'imported_banks': imported_banks,
        'skipped': skipped,
        'skipped_categories': skipped_categories,
        'category_changes': category_changes,
    })


@app.route('/api/active_cashback', methods=['GET'])
def get_active_cashback():
    today = _utc_now().astimezone(MOSCOW).replace(tzinfo=None)

    categories = CashbackCategory.query.where(
        CashbackCategory.is_selected == True,
        CashbackCategory.is_bank_confirmed == True,
        CashbackCategory.start_date <= today,
        CashbackCategory.end_date > today

    )
    return jsonify([category.to_dict() for category in categories])


PARTNER_RATINGS = {'interesting', 'undecided', 'hidden'}
PARTNER_BENEFIT_KINDS = {'cashback', 'discount', 'other'}
PARTNER_DETAIL_STATUSES = {'complete', 'preview_only', 'error'}


def _parse_partner_datetime(value, field_name, required=False):
    if value in (None, ''):
        if required:
            raise ValueError(f'{field_name} is required')
        return None
    if not isinstance(value, str):
        raise ValueError(f'{field_name} must be an ISO date')
    try:
        if field_name in {'startDate', 'endDate'}:
            parsed, calendar_date = parse_offer_date(value)
            if calendar_date:
                parsed = parsed.replace(tzinfo=timezone(timedelta(hours=3)))
                if field_name == 'endDate':
                    parsed += timedelta(days=1)
        else:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as error:
        raise ValueError(f'{field_name} must be an ISO date') from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=(
            timezone(timedelta(hours=3)) if field_name == 'startDate' else timezone.utc
        ))
    return parsed.astimezone(timezone.utc)


def _json_array(value):
    return value if isinstance(value, list) else []


def _partner_rate_qualifier(rate_label, percent):
    normalized = str(rate_label or '').strip().lower()
    if re.search(r'\bдо\b', normalized):
        return 'up_to'
    if re.search(r'\bот\b', normalized):
        return 'from'
    if isinstance(percent, (int, float)) and not isinstance(percent, bool):
        return 'exact'
    return 'unknown'


def _partner_benefit_kind(raw):
    value = raw.get('offerKind') or raw.get('benefitKind')
    if value in PARTNER_BENEFIT_KINDS:
        return value
    label = str(raw.get('rateLabel') or '').lower()
    if 'скид' in label:
        return 'discount'
    if 'кэшб' in label or 'кешб' in label or raw.get('percent') is not None:
        return 'cashback'
    return 'other'


def _partner_details_status(raw):
    value = raw.get('detailsStatus')
    if value in PARTNER_DETAIL_STATUSES:
        return value
    return 'complete' if raw.get('conditions') else 'preview_only'


def _partner_content(raw):
    content = dict(raw)
    # Collection timestamps describe evidence freshness, not offer contents.
    content.pop('detailCollectedAt', None)
    content.pop('collectedAt', None)
    content.pop('conditionsCollectedAt', None)
    return content


def _partner_limit_from_text(original):
    normalized = original.lower().replace('\u00a0', ' ').replace('\u202f', ' ')
    amount_match = re.search(r'(\d[\d\s]*(?:[.,]\d+)?)', normalized)
    value = None
    if amount_match:
        value = float(amount_match.group(1).replace(' ', '').replace(',', '.'))
    if re.search(r'₽|руб', normalized):
        unit = 'RUB'
    elif re.search(r'бонус', normalized):
        unit = 'bonus'
    elif re.search(r'балл', normalized):
        unit = 'points'
    else:
        unit = 'unknown'
    if re.search(r'покупк|заказ|чек', normalized):
        scope = 'purchase'
    elif re.search(r'месяц', normalized):
        scope = 'month'
    elif re.search(r'акци', normalized):
        scope = 'campaign'
    else:
        scope = 'unknown'
    limit_type = 'minimum_purchase' if re.search(
        r'минимальн|(?:^|\s)от\s+\d',
        normalized,
    ) else 'max_cashback'
    return limit_type, value, unit, scope


def _add_partner_limits(snapshot, raw):
    imported_types = set()
    for original in _json_array(raw.get('limits')):
        if not isinstance(original, str) or not original.strip():
            continue
        limit_type, value, unit, scope = _partner_limit_from_text(original)
        db.session.add(PartnerOfferLimit(
            snapshot_id=snapshot.id,
            limit_type=limit_type,
            value=value,
            unit=unit,
            scope=scope,
            original_text=original.strip(),
        ))
        imported_types.add(limit_type)

    structured = (
        ('max_cashback', raw.get('maxCashbackAmount')),
        ('minimum_purchase', raw.get('minPurchaseAmount')),
    )
    for limit_type, value in structured:
        if limit_type in imported_types:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        db.session.add(PartnerOfferLimit(
            snapshot_id=snapshot.id,
            limit_type=limit_type,
            value=value,
            # The extension contract does not prove whether the amount means
            # rubles, bonuses, or points, so importing it as RUB would lie.
            unit='unknown',
            scope='purchase' if limit_type == 'minimum_purchase' else 'unknown',
            original_text=f'{limit_type}: {value}',
        ))


def _partner_groups(raw_json):
    """Bank catalogue sections the offer was collected from, e.g. «Еда», «Онлайн».

    The extension joins several sections with ", "; older imports have none.
    """
    try:
        group = json.loads(raw_json).get('group')
    except (TypeError, ValueError, AttributeError):
        return []
    if not isinstance(group, str):
        return []
    groups = []
    for part in group.split(','):
        name = ' '.join(part.split())
        if name and name not in groups:
            groups.append(name)
    return groups


def _partner_snapshot_to_dict(snapshot, limits=None):
    if limits is None:
        limits = PartnerOfferLimit.query.filter_by(snapshot_id=snapshot.id).order_by(
            PartnerOfferLimit.id
        ).all()
    return {
        'id': snapshot.id,
        'collected_at': _as_utc(snapshot.collected_at).isoformat(),
        'details_collected_at': (
            _as_utc(snapshot.details_collected_at).isoformat()
            if snapshot.details_collected_at else None
        ),
        'title': snapshot.title,
        'description': snapshot.description,
        'benefit_kind': snapshot.benefit_kind,
        'rate_value': float(snapshot.rate_value) if snapshot.rate_value is not None else None,
        'rate_qualifier': snapshot.rate_qualifier,
        'rate_label': snapshot.rate_label,
        'starts_at': _as_utc(snapshot.starts_at).isoformat() if snapshot.starts_at else None,
        'ends_at': _as_utc(snapshot.ends_at).isoformat() if snapshot.ends_at else None,
        'validity_label': snapshot.validity_label,
        'validity_precision': snapshot.validity_precision,
        'preview_text': snapshot.preview_text,
        'conditions': snapshot.conditions,
        'steps': json.loads(snapshot.steps_json),
        'links': json.loads(snapshot.links_json),
        'requirements': json.loads(snapshot.requirements_json),
        'details_status': snapshot.details_status,
        'details_error': snapshot.details_error,
        'source_url': snapshot.source_url,
        'icon_url': snapshot.icon_url,
        'artwork_url': snapshot.artwork_url,
        'groups': _partner_groups(snapshot.raw_json),
        'limits': [
            {
                'type': limit.limit_type,
                'value': float(limit.value) if limit.value is not None else None,
                'unit': limit.unit,
                'scope': limit.scope,
                'original_text': limit.original_text,
            }
            for limit in limits
        ],
    }


def _partner_icon_mime_type(content, content_type):
    declared = (content_type or '').partition(';')[0].strip().lower()
    if declared.startswith('image/'):
        return declared
    if content.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if content.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if content.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if content.startswith(b'RIFF') and content[8:12] == b'WEBP':
        return 'image/webp'
    if content.lstrip().startswith(b'<svg'):
        return 'image/svg+xml'
    raise ValueError('The partner icon response is not an image')


@lru_cache(maxsize=512)
def _fetch_partner_icon(source_url):
    parsed = urlparse(source_url)
    if parsed.scheme != 'https' or parsed.hostname not in PARTNER_ICON_HOSTS:
        raise ValueError('The partner icon host is not allowed')
    upstream_request = Request(
        source_url,
        headers={
            'Accept': 'image/avif,image/webp,image/*,*/*;q=0.8',
            'User-Agent': 'CashFlow partner icon proxy/1.0',
        },
    )
    with urlopen(upstream_request, timeout=10) as upstream:
        final_url = urlparse(upstream.geturl())
        if final_url.scheme != 'https' or final_url.hostname not in PARTNER_ICON_HOSTS:
            raise ValueError('The partner icon redirect host is not allowed')
        content = upstream.read(PARTNER_ICON_MAX_BYTES + 1)
        if len(content) > PARTNER_ICON_MAX_BYTES:
            raise ValueError('The partner icon is too large')
        mime_type = _partner_icon_mime_type(
            content,
            upstream.headers.get('Content-Type'),
        )
    return content, mime_type


def _partner_preference(offer_id, auth_user_id):
    return PartnerOfferPreference.query.filter_by(
        offer_id=offer_id,
        auth_user_id=auth_user_id,
    ).first()


_NOT_LOADED = object()


def _partner_offer_to_dict(offer, snapshot, auth_user_id, include_details=False,
                           *, preference=_NOT_LOADED, bank=_NOT_LOADED, limits=None):
    if preference is _NOT_LOADED:
        preference = _partner_preference(offer.id, auth_user_id)
    if bank is _NOT_LOADED:
        bank = db.session.get(Bank, offer.bank_id)
    data = {
        'id': offer.id,
        'bank_id': offer.bank_id,
        'bank_name': bank.name if bank else None,
        'card_user_id': offer.card_user_id,
        'merchant_id': offer.merchant_id,
        'source_key': offer.source_key,
        'is_available': offer.is_available,
        'first_seen_at': _as_utc(offer.first_seen_at).isoformat(),
        'last_seen_at': _as_utc(offer.last_seen_at).isoformat(),
        'preference': preference.rating if preference else 'undecided',
        'snapshot': _partner_snapshot_to_dict(snapshot, limits),
    }
    if snapshot.icon_url:
        data['snapshot']['icon_url'] = url_for(
            'partner_offer_icon',
            offer_id=offer.id,
            _external=True,
        )
    if not include_details:
        data['snapshot'].pop('conditions')
        data['snapshot'].pop('steps')
        data['snapshot'].pop('links')
        data['snapshot'].pop('requirements')
    return data


@app.post('/api/partner-offers/import')
def import_partner_offers():
    payload = request.get_json(silent=True) or {}
    document = payload.get('document')
    card_user_id = payload.get('card_user_id')
    if not isinstance(document, dict) or document.get('schemaVersion') != 1:
        return jsonify({'error': 'A schemaVersion 1 import document is required'}), 400
    if not isinstance(document.get('banks'), list):
        return jsonify({'error': 'The import document must contain banks'}), 400
    if not isinstance(card_user_id, int) or db.session.get(CardUser, card_user_id) is None:
        return jsonify({'error': 'A valid card_user_id is required'}), 400

    complete_bank_ids = payload.get('complete_bank_ids') or []
    if not isinstance(complete_bank_ids, list):
        return jsonify({'error': 'complete_bank_ids must be a list'}), 400
    complete_bank_ids = set(complete_bank_ids)
    counters = {
        'created_offers': 0,
        'updated_offers': 0,
        'created_snapshots': 0,
        'reused_snapshots': 0,
    }
    runs = []
    skipped = []

    try:
        document_collected_at = _parse_partner_datetime(
            document.get('generatedAt'),
            'generatedAt',
            required=True,
        )
        for bank_result in document['banks']:
            if not isinstance(bank_result, dict):
                skipped.append({'bank_id': None, 'reason': 'Invalid bank result'})
                continue
            source_bank_id = bank_result.get('bankId')
            bank_name = BANK_IMPORT_NAMES.get(source_bank_id)
            offers = bank_result.get('extendedOffers')
            if bank_name is None:
                skipped.append({'bank_id': source_bank_id, 'reason': 'Unsupported bank'})
                continue
            bank = _resolve_rules_bank(source_bank_id)
            if bank is None:
                skipped.append({'bank_id': source_bank_id, 'reason': 'Bank is not configured'})
                continue
            if not isinstance(offers, list):
                skipped.append({'bank_id': source_bank_id, 'reason': 'extendedOffers are missing'})
                continue

            summary = bank_result.get('extendedSummary') or {}
            collected_at = _parse_partner_datetime(
                summary.get('collectedAt') or bank_result.get('collectedAt'),
                f'{source_bank_id}.collectedAt',
            ) or document_collected_at
            completeness = 'complete' if source_bank_id in complete_bank_ids else (
                'partial' if summary.get('errors') else 'unknown'
            )
            seen_offer_ids = set()
            details_count = 0

            for raw in offers:
                if not isinstance(raw, dict):
                    continue
                source_key = str(raw.get('id') or '').strip()
                title = str(raw.get('name') or '').strip()
                if not source_key or not title:
                    continue
                offer = PartnerOffer.query.filter_by(
                    bank_id=bank.id,
                    card_user_id=card_user_id,
                    source_key=source_key,
                ).first()
                if offer is None:
                    offer = PartnerOffer(
                        bank_id=bank.id,
                        card_user_id=card_user_id,
                        source_key=source_key,
                        source_external_id=source_key,
                        first_seen_at=collected_at,
                        last_seen_at=collected_at,
                        is_available=True,
                    )
                    db.session.add(offer)
                    db.session.flush()
                    counters['created_offers'] += 1
                else:
                    offer.last_seen_at = max(_as_utc(offer.last_seen_at), collected_at)
                    offer.is_available = True
                    offer.unavailable_at = None
                    counters['updated_offers'] += 1

                seen_offer_ids.add(offer.id)
                raw_content = _canonical_json({
                    **raw,
                    '_cashflowGeneratedAt': document_collected_at.isoformat(),
                })
                resolved_end = offer_deadline(raw, document_collected_at)
                content_hash = _sha256_json({
                    **_partner_content(raw),
                    '_resolved_end': resolved_end.isoformat() if resolved_end else None,
                })
                snapshot = PartnerOfferSnapshot.query.filter_by(
                    offer_id=offer.id,
                    content_hash=content_hash,
                ).first()
                if snapshot is None:
                    percent = raw.get('percent')
                    if isinstance(percent, bool) or not isinstance(percent, (int, float)):
                        percent = None
                    starts_at = _parse_partner_datetime(raw.get('startDate'), 'startDate')
                    ends_at = resolved_end
                    details_collected_at = _parse_partner_datetime(
                        raw.get('detailCollectedAt') or raw.get('conditionsCollectedAt'),
                        'detailCollectedAt',
                    )
                    details_status = _partner_details_status(raw)
                    snapshot = PartnerOfferSnapshot(
                        offer_id=offer.id,
                        collected_at=collected_at,
                        details_collected_at=details_collected_at,
                        title=title,
                        description=raw.get('description'),
                        benefit_kind=_partner_benefit_kind(raw),
                        rate_value=percent,
                        rate_qualifier=_partner_rate_qualifier(raw.get('rateLabel'), percent),
                        rate_label=raw.get('rateLabel'),
                        starts_at=starts_at,
                        ends_at=ends_at,
                        validity_label=(
                            raw.get('validityLabel') or raw.get('expirationLabel')
                        ),
                        validity_precision='exact' if ends_at else 'unknown',
                        preview_text=raw.get('previewText'),
                        conditions=raw.get('conditions'),
                        steps_json=_canonical_json(_json_array(raw.get('steps'))),
                        links_json=_canonical_json(_json_array(raw.get('links'))),
                        requirements_json=_canonical_json(_json_array(raw.get('requirements'))),
                        details_status=details_status,
                        details_error=raw.get('detailsError'),
                        source_url=raw.get('sourceUrl'),
                        icon_url=raw.get('iconUrl'),
                        artwork_url=raw.get('artworkUrl'),
                        raw_json=raw_content,
                        content_hash=content_hash,
                    )
                    db.session.add(snapshot)
                    db.session.flush()
                    _add_partner_limits(snapshot, raw)
                    counters['created_snapshots'] += 1
                else:
                    snapshot.collected_at = max(
                        _as_utc(snapshot.collected_at),
                        collected_at,
                    )
                    repeated_details_at = _parse_partner_datetime(
                        raw.get('detailCollectedAt') or raw.get('conditionsCollectedAt'),
                        'detailCollectedAt',
                    )
                    if repeated_details_at is not None:
                        snapshot.details_collected_at = max(
                            _as_utc(snapshot.details_collected_at)
                            if snapshot.details_collected_at else repeated_details_at,
                            repeated_details_at,
                        )
                    counters['reused_snapshots'] += 1
                if snapshot.details_status == 'complete':
                    details_count += 1
                offer.current_snapshot_id = snapshot.id

            if completeness == 'complete':
                missing_query = PartnerOffer.query.filter_by(
                    bank_id=bank.id,
                    card_user_id=card_user_id,
                    is_available=True,
                )
                if seen_offer_ids:
                    missing_query = missing_query.filter(
                        ~PartnerOffer.id.in_(seen_offer_ids)
                    )
                for missing in missing_query:
                    missing.is_available = False
                    missing.unavailable_at = collected_at

            errors = summary.get('errors') if isinstance(summary.get('errors'), list) else []
            run = PartnerOfferImportRun(
                bank_id=bank.id,
                card_user_id=card_user_id,
                imported_by_id=g.auth_user.id,
                collected_at=collected_at,
                imported_at=_utc_now(),
                preview_count=len(offers),
                details_count=details_count,
                completeness=completeness,
                errors_json=_canonical_json(errors),
                collector_version=payload.get('collector_version'),
                source_hash=_sha256_json(bank_result),
            )
            db.session.add(run)
            db.session.flush()
            runs.append({
                'id': run.id,
                'bank_id': source_bank_id,
                'completeness': completeness,
                'offers': len(seen_offer_ids),
            })

        db.session.commit()
    except ValueError as error:
        db.session.rollback()
        return jsonify({'error': str(error)}), 400
    except Exception:
        db.session.rollback()
        raise

    return jsonify({**counters, 'runs': runs, 'skipped': skipped})


@app.get('/api/partner-offers')
def list_partner_offers():
    rating = request.args.get('rating')
    if rating not in (None, 'all', *PARTNER_RATINGS):
        return jsonify({'error': 'Invalid rating'}), 400
    try:
        limit = min(max(int(request.args.get('limit', 50)), 1), 100)
        offset = max(int(request.args.get('offset', 0)), 0)
    except ValueError:
        return jsonify({'error': 'limit and offset must be integers'}), 400

    query = (
        db.session.query(PartnerOffer, PartnerOfferSnapshot, PartnerOfferPreference, Bank)
        .join(PartnerOfferSnapshot, PartnerOffer.current_snapshot_id == PartnerOfferSnapshot.id)
        .outerjoin(Bank, Bank.id == PartnerOffer.bank_id)
        .outerjoin(
            PartnerOfferPreference,
            (PartnerOfferPreference.offer_id == PartnerOffer.id)
            & (PartnerOfferPreference.auth_user_id == g.auth_user.id),
        )
    )
    active_only = request.args.get('active_only', 'true')
    if active_only not in ('true', 'false'):
        return jsonify({'error': 'active_only must be true or false'}), 400
    if active_only == 'true':
        now = _utc_now()
        query = query.filter(or_(
            PartnerOfferSnapshot.ends_at.is_(None),
            PartnerOfferSnapshot.ends_at > now,
        ), or_(
            PartnerOfferSnapshot.starts_at.is_(None),
            PartnerOfferSnapshot.starts_at <= now,
        ))
    if request.args.get('include_unavailable') != 'true':
        query = query.filter(PartnerOffer.is_available == True)
    if request.args.get('bank_id'):
        query = query.filter(PartnerOffer.bank_id == request.args['bank_id'])
    if request.args.get('card_user_id'):
        query = query.filter(PartnerOffer.card_user_id == request.args['card_user_id'])
    if rating == 'hidden':
        query = query.filter(PartnerOfferPreference.rating == 'hidden')
    elif rating in ('interesting', 'undecided'):
        if rating == 'undecided':
            query = query.filter(or_(
                PartnerOfferPreference.rating == 'undecided',
                PartnerOfferPreference.id.is_(None),
            ))
        else:
            query = query.filter(PartnerOfferPreference.rating == rating)
    elif rating != 'all':
        query = query.filter(or_(
            PartnerOfferPreference.rating != 'hidden',
            PartnerOfferPreference.id.is_(None),
        ))

    query = query.order_by(
        db.case((PartnerOfferPreference.rating == 'interesting', 0), else_=1),
        PartnerOffer.last_seen_at.desc(),
        PartnerOffer.id,
    )
    total = query.count()
    rows = query.offset(offset).limit(limit).all()
    limits_by_snapshot = {snapshot.id: [] for _, snapshot, _, _ in rows}
    if limits_by_snapshot:
        for item in PartnerOfferLimit.query.filter(
            PartnerOfferLimit.snapshot_id.in_(limits_by_snapshot)
        ).order_by(PartnerOfferLimit.id).all():
            limits_by_snapshot[item.snapshot_id].append(item)
    return jsonify({
        'items': [
            _partner_offer_to_dict(
                offer, snapshot, g.auth_user.id, preference=preference, bank=bank,
                limits=limits_by_snapshot[snapshot.id],
            )
            for offer, snapshot, preference, bank in rows
        ],
        'total': total,
        'limit': limit,
        'offset': offset,
    })


BUNDLED_BANK_MCC_RULES = os.path.join(os.path.dirname(__file__), 'data', 'bank_mcc_rules')


def _load_snapshot_documents(paths):
    documents = []
    for path in paths:
        with open(path, encoding='utf-8') as handle:
            payload = json.load(handle)
        items = payload if isinstance(payload, list) else [payload]
        documents.extend((path, item) for item in items)
    return documents


@app.cli.command('import-bank-mcc-rules')
@click.argument('paths', nargs=-1, type=click.Path(exists=True, dir_okay=False))
@click.option('--publish/--draft', default=True, show_default=True,
              help='Publish new revisions or keep them as drafts for review.')
@click.option('--create-missing-banks', is_flag=True,
              help='Create a bank named after BANK_IMPORT_NAMES when it does not exist.')
def import_bank_mcc_rules(paths, publish, create_missing_banks):
    """Import bank MCC rule snapshots; repeated runs are idempotent.

    Without PATHS the bundled files in data/bank_mcc_rules are imported. A bank that does
    not exist is skipped unless --create-missing-banks is given.
    """
    if not paths:
        paths = sorted(
            os.path.join(directory, name)
            for directory, _, names in os.walk(BUNDLED_BANK_MCC_RULES)
            for name in names
            if name.endswith('.json')
        )
    counts = {'created': 0, 'unchanged': 0, 'published': 0, 'skipped': 0}
    for path, document in _load_snapshot_documents(paths):
        bank_key = document.get('bankId') if isinstance(document, dict) else None
        label = f'{os.path.basename(path)}:{bank_key}:{(document or {}).get("programKey")}'
        if _resolve_rules_bank(bank_key) is None:
            if not create_missing_banks or not isinstance(bank_key, str):
                counts['skipped'] += 1
                click.echo(f'skipped {label}: bank is not configured')
                continue
            db.session.add(Bank(
                name=BANK_IMPORT_NAMES.get(bank_key, bank_key),
                bank_key=bank_key if bank_key in BANK_IMPORT_NAMES else None,
                icon_key=bank_key if bank_key in BANK_ICON_KEYS else 'generic',
            ))
            db.session.flush()
        try:
            revision, created = _import_mcc_snapshot(document)
            published = publish and revision.status == 'draft'
            if published:
                _publish_mcc_revision(revision)
            db.session.commit()
        except (LookupError, ValueError) as error:
            db.session.rollback()
            raise click.ClickException(f'{label}: {error}') from error
        counts['created' if created else 'unchanged'] += 1
        counts['published'] += int(published)
        click.echo(f'{"created" if created else "unchanged"} {label}: revision {revision.id}, '
                   f'{revision.status}')
    click.echo(', '.join(f'{key}: {value}' for key, value in counts.items()))


@app.cli.command('repair-partner-deadlines')
@click.option('--apply', is_flag=True, help='Persist repairs; default is a read-only preview.')
def repair_partner_deadlines(apply):
    """Recover deadlines without deleting offers or personal preferences."""
    changed = 0
    uncertain = 0
    for snapshot in PartnerOfferSnapshot.query.yield_per(100):
        raw = json.loads(snapshot.raw_json)
        generated_at = raw.get('_cashflowGeneratedAt')
        anchor = (
            _parse_partner_datetime(generated_at, 'generatedAt')
            if generated_at else _as_utc(snapshot.collected_at)
        )
        resolved = offer_deadline(raw, anchor)
        if resolved is None:
            continue
        previous = _as_utc(snapshot.ends_at) if snapshot.ends_at else None
        if resolved == previous:
            continue
        changed += 1
        if not generated_at and not raw.get('endDate'):
            uncertain += 1
        if apply:
            snapshot.ends_at = resolved
            snapshot.validity_precision = (
                'exact' if generated_at or raw.get('endDate') else 'inferred'
            )
    if apply:
        db.session.commit()
    click.echo(f'{"Repaired" if apply else "Would repair"}: {changed}; '
               f'using legacy collection dates: {uncertain}')


def _undated_partner_offers():
    """Offers whose current snapshot has no end date that the raw data can recover."""
    rows = (
        db.session.query(PartnerOffer, PartnerOfferSnapshot)
        .join(PartnerOfferSnapshot, PartnerOffer.current_snapshot_id == PartnerOfferSnapshot.id)
        .filter(PartnerOfferSnapshot.ends_at.is_(None))
        .order_by(PartnerOffer.id)
        .all()
    )
    undated, recoverable = [], 0
    for offer, snapshot in rows:
        raw = json.loads(snapshot.raw_json)
        generated_at = raw.get('_cashflowGeneratedAt')
        anchor = (
            _parse_partner_datetime(generated_at, 'generatedAt')
            if generated_at else _as_utc(snapshot.collected_at)
        )
        if offer_deadline(raw, anchor) is None:
            undated.append(offer)
        else:
            recoverable += 1
    return undated, recoverable


@app.cli.command('purge-undated-partner-offers')
@click.option('--apply', is_flag=True, help='Delete the offers; default is a read-only preview.')
def purge_undated_partner_offers(apply):
    """Delete partner offers whose validity end is unknown, with snapshots and ratings.

    An offer whose deadline repair-partner-deadlines can still recover is kept.
    """
    undated, recoverable = _undated_partner_offers()
    ids = [offer.id for offer in undated]
    available = sum(1 for offer in undated if offer.is_available)
    if apply and ids:
        snapshot_ids = [
            row.id for row in PartnerOfferSnapshot.query.filter(
                PartnerOfferSnapshot.offer_id.in_(ids),
            ).with_entities(PartnerOfferSnapshot.id)
        ]
        # Explicit child deletes: SQLite does not enforce ON DELETE CASCADE by default.
        if snapshot_ids:
            PartnerOfferLimit.query.filter(
                PartnerOfferLimit.snapshot_id.in_(snapshot_ids),
            ).delete(synchronize_session=False)
        PartnerOfferPreference.query.filter(
            PartnerOfferPreference.offer_id.in_(ids),
        ).delete(synchronize_session=False)
        PartnerOfferSnapshot.query.filter(
            PartnerOfferSnapshot.offer_id.in_(ids),
        ).delete(synchronize_session=False)
        PartnerOffer.query.filter(PartnerOffer.id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()
    click.echo(f'{"Deleted" if apply else "Would delete"}: {len(ids)} '
               f'(available: {available}); deadline recoverable, kept: {recoverable}')


@app.get('/api/partner-offers/<int:offer_id>')
def get_partner_offer(offer_id):
    offer = db.session.get(PartnerOffer, offer_id)
    if offer is None or offer.current_snapshot_id is None:
        return jsonify({'error': 'Partner offer not found'}), 404
    snapshot = db.session.get(PartnerOfferSnapshot, offer.current_snapshot_id)
    if snapshot is None:
        return jsonify({'error': 'Partner offer snapshot not found'}), 404
    return jsonify(_partner_offer_to_dict(
        offer,
        snapshot,
        g.auth_user.id,
        include_details=True,
    ))


@app.get('/api/partner-offers/<int:offer_id>/icon')
def partner_offer_icon(offer_id):
    offer = db.session.get(PartnerOffer, offer_id)
    if offer is None or offer.current_snapshot_id is None:
        return jsonify({'error': 'Partner offer icon not found'}), 404
    snapshot = db.session.get(PartnerOfferSnapshot, offer.current_snapshot_id)
    if snapshot is None or not snapshot.icon_url:
        return jsonify({'error': 'Partner offer icon not found'}), 404
    try:
        content, mime_type = _fetch_partner_icon(snapshot.icon_url)
    except Exception:
        app.logger.warning(
            'Unable to load partner offer icon for offer %s',
            offer_id,
            exc_info=True,
        )
        return jsonify({'error': 'Partner offer icon is unavailable'}), 502
    return Response(
        content,
        mimetype=mime_type,
        headers={'Cache-Control': 'public, max-age=86400, stale-if-error=604800'},
    )


@app.put('/api/partner-offers/<int:offer_id>/preference')
def update_partner_offer_preference(offer_id):
    offer = db.session.get(PartnerOffer, offer_id)
    if offer is None:
        return jsonify({'error': 'Partner offer not found'}), 404
    payload = request.get_json(silent=True) or {}
    rating = payload.get('rating')
    if rating not in PARTNER_RATINGS:
        return jsonify({'error': 'Invalid rating'}), 400

    now = _utc_now()
    preference = _partner_preference(offer.id, g.auth_user.id)
    if preference is None:
        preference = PartnerOfferPreference(
            auth_user_id=g.auth_user.id,
            offer_id=offer.id,
            rating=rating,
            created_at=now,
            updated_at=now,
        )
        db.session.add(preference)
    else:
        preference.rating = rating
        preference.updated_at = now
    db.session.commit()
    return jsonify({
        'offer_id': offer.id,
        'rating': preference.rating,
        'updated_at': _as_utc(preference.updated_at).isoformat(),
    })

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)
