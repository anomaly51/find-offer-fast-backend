"""study plans: stages, topics, pauses; a report remembers its topic

Revision ID: a91c4e7f3d25
Revises: f5a3d8e60b12
"""
import sqlalchemy as sa
from alembic import op

revision = 'a91c4e7f3d25'
down_revision = 'f5a3d8e60b12'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('reports', sa.Column('topic_id', sa.String(length=36), nullable=True))
    op.add_column('reports', sa.Column('topic_title', sa.String(length=200), nullable=True))
    op.create_table(
        'study_plans',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('group_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.String(length=36), nullable=False),
        sa.Column('title', sa.String(length=120), nullable=False),
        sa.Column('goal', sa.String(length=300), nullable=False),
        sa.Column('start_date', sa.String(length=10), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('user_id'),
    )
    op.create_index('ix_study_plans_group_id', 'study_plans', ['group_id'])
    op.create_table(
        'plan_stages',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('plan_id', sa.String(length=36), nullable=False),
        sa.Column('title', sa.String(length=120), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['plan_id'], ['study_plans.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_plan_stages_plan_id', 'plan_stages', ['plan_id'])
    op.create_table(
        'plan_topics',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('plan_id', sa.String(length=36), nullable=False),
        sa.Column('stage_id', sa.String(length=36), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('task', sa.Text(), nullable=False),
        sa.Column('links', sa.JSON(), nullable=False),
        sa.Column('days', sa.Integer(), nullable=False),
        sa.Column('skipped', sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(['plan_id'], ['study_plans.id']),
        sa.ForeignKeyConstraint(['stage_id'], ['plan_stages.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_plan_topics_plan_id', 'plan_topics', ['plan_id'])
    op.create_index('ix_plan_topics_stage_id', 'plan_topics', ['stage_id'])
    op.create_table(
        'plan_pauses',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('plan_id', sa.String(length=36), nullable=False),
        sa.Column('day', sa.String(length=10), nullable=False),
        sa.Column('days', sa.Integer(), nullable=False),
        sa.Column('reason', sa.String(length=200), nullable=False),
        sa.ForeignKeyConstraint(['plan_id'], ['study_plans.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_plan_pauses_plan_id', 'plan_pauses', ['plan_id'])


def downgrade():
    op.drop_table('plan_pauses')
    op.drop_table('plan_topics')
    op.drop_table('plan_stages')
    op.drop_table('study_plans')
    op.drop_column('reports', 'topic_title')
    op.drop_column('reports', 'topic_id')
