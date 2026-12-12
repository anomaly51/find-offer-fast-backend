"""rating threads: a talk between the reviewer and the report's author

Revision ID: b7d2e6a41f90
Revises: 8c2f4a9d1e77
"""
import sqlalchemy as sa
from alembic import op

revision = 'b7d2e6a41f90'
down_revision = '8c2f4a9d1e77'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'review_messages',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('report_id', sa.String(length=36), nullable=False),
        sa.Column('reviewer_id', sa.String(length=36), nullable=False),
        sa.Column('author_id', sa.String(length=36), nullable=False),
        sa.Column('operation_id', sa.String(length=36), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=10), nullable=False),
        sa.Column('text', sa.String(length=2000), nullable=False),
        sa.Column('old_value', sa.Integer(), nullable=True),
        sa.Column('new_value', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(['report_id'], ['reports.id']),
        sa.ForeignKeyConstraint(['reviewer_id'], ['users.id']),
        sa.ForeignKeyConstraint(['author_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('author_id', 'operation_id'),
        sa.UniqueConstraint('report_id', 'reviewer_id', 'seq'),
    )
    op.create_index(op.f('ix_review_messages_report_id'), 'review_messages', ['report_id'],
                    unique=False)
    op.create_table(
        'thread_reads',
        sa.Column('report_id', sa.String(length=36), nullable=False),
        sa.Column('reviewer_id', sa.String(length=36), nullable=False),
        sa.Column('user_id', sa.String(length=36), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['report_id'], ['reports.id']),
        sa.ForeignKeyConstraint(['reviewer_id'], ['users.id']),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('report_id', 'reviewer_id', 'user_id'),
    )
    # Comments written before this version open their talks, and count as already read.
    op.execute("""
        INSERT INTO review_messages (id, report_id, reviewer_id, author_id, operation_id, seq,
                                     kind, text, created_at)
        SELECT gen_random_uuid()::text, report_id, reviewer_id, reviewer_id,
               gen_random_uuid()::text, 1, 'text', comment, updated_at
        FROM reviews WHERE comment <> ''
    """)
    op.execute("""
        INSERT INTO thread_reads (report_id, reviewer_id, user_id, seq)
        SELECT reviews.report_id, reviews.reviewer_id, reports.author_id, 1
        FROM reviews JOIN reports ON reports.id = reviews.report_id
        WHERE reviews.comment <> ''
    """)


def downgrade():
    op.drop_table('thread_reads')
    op.drop_index(op.f('ix_review_messages_report_id'), table_name='review_messages')
    op.drop_table('review_messages')
