"""one chat per report: the whole group talks under a report

Revision ID: c4a81f3d2b57
Revises: b7d2e6a41f90
"""
import sqlalchemy as sa
from alembic import op

revision = 'c4a81f3d2b57'
down_revision = 'b7d2e6a41f90'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'report_messages',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('report_id', sa.String(length=36), nullable=False),
        sa.Column('author_id', sa.String(length=36), nullable=False),
        sa.Column('operation_id', sa.String(length=36), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=10), nullable=False),
        sa.Column('text', sa.String(length=2000), nullable=False),
        sa.Column('old_value', sa.Integer(), nullable=True),
        sa.Column('new_value', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(['report_id'], ['reports.id']),
        sa.ForeignKeyConstraint(['author_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('author_id', 'operation_id'),
        sa.UniqueConstraint('report_id', 'seq'),
    )
    op.create_index(op.f('ix_report_messages_report_id'), 'report_messages', ['report_id'],
                    unique=False)
    op.create_table(
        'chat_reads',
        sa.Column('report_id', sa.String(length=36), nullable=False),
        sa.Column('user_id', sa.String(length=36), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['report_id'], ['reports.id']),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('report_id', 'user_id'),
    )
    # The talks about single ratings and the decisions made so far become one chat per report,
    # in the order things happened. A reviewer's opening line was the comment to the rating.
    op.execute("""
        WITH first_change AS (
            SELECT DISTINCT ON (report_id, reviewer_id) report_id, reviewer_id, old_value
            FROM review_messages WHERE kind = 'change'
            ORDER BY report_id, reviewer_id, seq
        ), lines AS (
            SELECT m.id, m.report_id, m.author_id, m.operation_id, m.created_at,
                   0 AS rank, m.seq AS old_seq,
                   CASE WHEN m.kind = 'change' THEN 'change'
                        WHEN m.seq = 1 AND m.author_id = m.reviewer_id THEN 'rating'
                        ELSE 'text' END AS kind,
                   m.text, m.old_value,
                   CASE WHEN m.kind = 'change' THEN m.new_value
                        WHEN m.seq = 1 AND m.author_id = m.reviewer_id
                            THEN COALESCE(c.old_value, r.value)
                   END AS new_value
            FROM review_messages m
            LEFT JOIN reviews r ON r.report_id = m.report_id AND r.reviewer_id = m.reviewer_id
            LEFT JOIN first_change c
                ON c.report_id = m.report_id AND c.reviewer_id = m.reviewer_id
            UNION ALL
            SELECT gen_random_uuid()::text, d.report_id, d.approved_by, gen_random_uuid()::text,
                   d.created_at, 1, 0, 'decision', d.reason, NULL, d.amount
            FROM decisions d
        )
        INSERT INTO report_messages (id, report_id, author_id, operation_id, seq, kind, text,
                                     old_value, new_value, created_at)
        SELECT id, report_id, author_id, operation_id,
               row_number() OVER (PARTITION BY report_id ORDER BY created_at, rank, old_seq, id),
               kind, text, old_value, new_value, created_at
        FROM lines
    """)
    # Nothing written before this version shows up as new.
    op.execute("""
        INSERT INTO chat_reads (report_id, user_id, seq)
        SELECT m.report_id, u.id, max(m.seq)
        FROM report_messages m
        JOIN reports r ON r.id = m.report_id
        JOIN users u ON u.group_id = r.group_id
        GROUP BY m.report_id, u.id
    """)
    # review_messages and thread_reads stay in place, unused: the previous version of the
    # server keeps working against this database if a rollout has to be undone.


def downgrade():
    op.drop_table('chat_reads')
    op.drop_index(op.f('ix_report_messages_report_id'), table_name='report_messages')
    op.drop_table('report_messages')
