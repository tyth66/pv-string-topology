"""drop unused project permissions

Revision ID: 0003_drop_project_permissions
Revises: 0002_job_idempotency
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = '0003_drop_project_permissions'
down_revision = '0002_job_idempotency'
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table('project_permissions'):
        op.drop_table('project_permissions')


def downgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table('project_permissions'):
        op.create_table(
            'project_permissions',
            sa.Column('owner', sa.String(length=128), nullable=False),
            sa.Column('project', sa.String(length=255), nullable=False),
            sa.Column('username', sa.String(length=128), nullable=False),
            sa.Column('role', sa.String(length=32), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint('owner', 'project', 'username'),
        )
