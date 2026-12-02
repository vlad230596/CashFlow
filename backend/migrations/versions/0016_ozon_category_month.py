"""Trim Ozon cashback categories that were stretched to the cashback payout date.

The Ozon adapter exported «Копится до 11 декабря» (when the month's cashback is
paid out) as the categories' expiry, so a November import stored categories
ending on 12 December. Ozon categories always cover one calendar month: end
each such category on the first day of the month after it starts.

Revision ID: 0016_ozon_category_month
Revises: 0015_payment_mcc
"""

from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = '0016_ozon_category_month'
down_revision = '0015_payment_mcc'
branch_labels = None
depends_on = None


def _next_month(value):
    if value.month == 12:
        return datetime(value.year + 1, 1, 1)
    return datetime(value.year, value.month + 1, 1)


def upgrade():
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        'SELECT c.id, c.start_date, c.end_date FROM cashback_category c '
        'JOIN bank_card k ON k.id = c.card_id '
        'JOIN bank b ON b.id = k.bank_id '
        "WHERE b.bank_key = 'ozon'"
    )).fetchall()
    for category_id, start_date, end_date in rows:
        if isinstance(start_date, str):
            start_date = datetime.fromisoformat(start_date)
        if isinstance(end_date, str):
            end_date = datetime.fromisoformat(end_date)
        # Only month-long imports starting on the 1st were stretched.
        if start_date.day != 1 or start_date.time() != datetime.min.time():
            continue
        month_end = _next_month(start_date)
        if end_date > month_end:
            bind.execute(
                sa.text('UPDATE cashback_category SET end_date = :end WHERE id = :id'),
                {'end': month_end, 'id': category_id},
            )


def downgrade():
    # The stretched end dates were wrong; there is nothing to restore.
    pass
