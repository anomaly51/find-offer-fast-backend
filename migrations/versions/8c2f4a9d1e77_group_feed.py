"""group feed: daily reports without plans, attachments, scores

Revision ID: 8c2f4a9d1e77
Revises: 31d1cf13c3b0
"""
import sqlalchemy as sa
from alembic import op

revision = '8c2f4a9d1e77'
down_revision = '31d1cf13c3b0'
branch_labels = None
depends_on = None


def upgrade():
    # Plans, tasks, photos and transfers stay in the database untouched; the API no longer uses them.
    op.alter_column('reports', 'task_id', existing_type=sa.String(length=36), nullable=True)
    op.add_column('reports', sa.Column('scale', sa.String(length=10), nullable=False,
                                       server_default='money'))
    op.create_index(op.f('ix_reports_learning_date'), 'reports', ['learning_date'], unique=False)
    op.add_column('reviews', sa.Column('value', sa.Integer(), nullable=False, server_default='0'))
    op.execute('UPDATE reviews SET value = amount_minor / 100')
    op.alter_column('reviews', 'amount_minor', existing_type=sa.Integer(), nullable=True)
    op.add_column('decisions', sa.Column('amount', sa.Integer(), nullable=False,
                                         server_default='0'))
    op.execute('UPDATE decisions SET amount = amount_minor / 100')
    op.alter_column('decisions', 'amount_minor', existing_type=sa.Integer(), nullable=True)
    op.create_table(
        'attachments',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('report_id', sa.String(length=36), nullable=False),
        sa.Column('kind', sa.String(length=10), nullable=False),
        sa.Column('name', sa.String(length=200), nullable=False),
        sa.Column('content_type', sa.String(length=120), nullable=False),
        sa.Column('size', sa.Integer(), nullable=False),
        sa.Column('digest', sa.String(length=64), nullable=False),
        sa.Column('filename', sa.String(length=80), nullable=False),
        sa.Column('thumb', sa.String(length=80), nullable=True),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(['report_id'], ['reports.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_attachments_report_id'), 'attachments', ['report_id'], unique=False)
    # Photos uploaded by the previous version keep working as image attachments.
    op.execute("""
        INSERT INTO attachments (id, report_id, kind, name, content_type, size, digest, filename,
                                 thumb, position, created_at)
        SELECT id, report_id, 'image', filename, 'image/jpeg', 0, digest, filename, NULL, 0, 0
        FROM photos
    """)


def downgrade():
    op.drop_index(op.f('ix_attachments_report_id'), table_name='attachments')
    op.drop_table('attachments')
    op.execute('UPDATE decisions SET amount_minor = amount * 100')
    op.alter_column('decisions', 'amount_minor', existing_type=sa.Integer(), nullable=False)
    op.drop_column('decisions', 'amount')
    op.execute('UPDATE reviews SET amount_minor = value * 100')
    op.alter_column('reviews', 'amount_minor', existing_type=sa.Integer(), nullable=False)
    op.drop_column('reviews', 'value')
    op.drop_index(op.f('ix_reports_learning_date'), table_name='reports')
    op.drop_column('reports', 'scale')
