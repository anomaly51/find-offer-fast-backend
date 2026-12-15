"""a sent report can be edited until its result is final

Revision ID: d7f04b6a29c1
Revises: c4a81f3d2b57
"""
import sqlalchemy as sa
from alembic import op

revision = 'd7f04b6a29c1'
down_revision = 'c4a81f3d2b57'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('reports', sa.Column('edited_at', sa.BigInteger(), nullable=True))


def downgrade():
    op.drop_column('reports', 'edited_at')
