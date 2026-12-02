"""Trim Ozon cashback categories that were stretched to the cashback payout date.

The Ozon adapter exported «Копится до 11 декабря» (when the month's cashback is
paid out) as the categories' expiry, so a November import stored categories
ending on 12 December. Ozon categories always cover one calendar month: end
each such category on the first day of the month after it starts.

A single UPDATE (no reads) so that `alembic upgrade head --sql` works too.

Revision ID: 0016_ozon_category_month
Revises: 0015_payment_mcc
"""

import sqlalchemy as sa
from alembic import op

revision = '0016_ozon_category_month'
down_revision = '0015_payment_mcc'
branch_labels = None
depends_on = None

OZON_CARDS = (
    'SELECT k.id FROM bank_card k JOIN bank b ON b.id = k.bank_id '
    "WHERE b.bank_key = 'ozon'"
)


def upgrade():
    if op.get_context().dialect.name == 'postgresql':
        month_start = "date_trunc('month', start_date)"
        month_end = f"{month_start} + interval '1 month'"
        start = 'start_date'
        end = 'end_date'
    else:
        month_start = "datetime(start_date, 'start of month')"
        month_end = "datetime(start_date, 'start of month', '+1 month')"
        start = 'datetime(start_date)'
        end = 'datetime(end_date)'
    # Only month-long imports starting at midnight on the 1st were stretched.
    op.execute(sa.text(
        f'UPDATE cashback_category SET end_date = {month_end} '
        f'WHERE card_id IN ({OZON_CARDS}) '
        f'AND {start} = {month_start} '
        f'AND {end} > {month_end}'
    ))


def downgrade():
    # The stretched end dates were wrong; there is nothing to restore.
    pass
