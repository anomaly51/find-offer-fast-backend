"""payouts for finished months, late reports and excused days

Revision ID: e2b9c7d41a08
Revises: d7f04b6a29c1
"""
import sqlalchemy as sa
from alembic import op

revision = 'e2b9c7d41a08'
down_revision = 'd7f04b6a29c1'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('reports', sa.Column('late', sa.Boolean(), nullable=False,
                                       server_default='false'))
    op.create_table(
        'payouts',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('group_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.String(length=36), nullable=False),
        sa.Column('month', sa.String(length=7), nullable=False),
        sa.Column('amount', sa.Integer(), nullable=False),
        sa.Column('paid_by', sa.String(length=36), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.ForeignKeyConstraint(['paid_by'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_payouts_group_id', 'payouts', ['group_id'])
    op.create_index('ix_payouts_user_id', 'payouts', ['user_id'])
    op.create_table(
        'excuses',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('group_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.String(length=36), nullable=False),
        sa.Column('day', sa.String(length=10), nullable=False),
        sa.Column('reason', sa.String(length=300), nullable=False),
        sa.Column('status', sa.String(length=10), nullable=False),
        sa.Column('decided_by', sa.String(length=36), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('user_id', 'day'),
    )
    op.create_index('ix_excuses_group_id', 'excuses', ['group_id'])
    op.create_index('ix_excuses_user_id', 'excuses', ['user_id'])


def downgrade():
    op.drop_table('excuses')
    op.drop_table('payouts')
    op.drop_column('reports', 'late')
