"""payouts go by days: each decision knows how much of it has been paid

Revision ID: f5a3d8e60b12
Revises: e2b9c7d41a08
"""
import sqlalchemy as sa
from alembic import op

revision = 'f5a3d8e60b12'
down_revision = 'e2b9c7d41a08'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('decisions', sa.Column('paid', sa.Integer(), nullable=False,
                                         server_default='0'))
    op.add_column('decisions', sa.Column('paid_at', sa.BigInteger(), nullable=True))
    op.add_column('payouts', sa.Column('days', sa.JSON(), nullable=True))
    op.alter_column('payouts', 'month', existing_type=sa.String(length=7), nullable=True)
    # Months paid as a whole before this change: their days count as paid in full.
    op.execute("""
        UPDATE decisions SET paid = decisions.amount, paid_at = p.at
        FROM reports r, (SELECT user_id, month, max(created_at) AS at FROM payouts
                         GROUP BY user_id, month) p
        WHERE r.id = decisions.report_id AND r.author_id = p.user_id
          AND substr(r.learning_date, 1, 7) = p.month
    """)


def downgrade():
    op.drop_column('payouts', 'days')
    op.drop_column('decisions', 'paid_at')
    op.drop_column('decisions', 'paid')
