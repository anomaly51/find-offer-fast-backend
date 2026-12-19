"""a payout remembers what it paid for each day, so it can be taken back

Revision ID: c8d51b9e7f34
Revises: a91c4e7f3d25
"""
import sqlalchemy as sa
from alembic import op

revision = 'c8d51b9e7f34'
down_revision = 'a91c4e7f3d25'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('payouts', sa.Column('parts', sa.JSON(), nullable=True))


def downgrade():
    op.drop_column('payouts', 'parts')
