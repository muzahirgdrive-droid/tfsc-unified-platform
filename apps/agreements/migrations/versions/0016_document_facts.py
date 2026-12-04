"""Uploaded agreements are recognised (release 5.5)

* esign_document_facts: for an uploaded PDF, the generated agreement it came from (by the reference printed on it) or the
  type its title names, what was changed in Word, and the values taken from it (a changed fee or effective date).

Additive and idempotent: one new table, created only when missing. Nothing existing changes.

Revision ID: 0016_document_facts
Revises: 0015_reminders
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '0016_document_facts'
down_revision = '0015_reminders'
branch_labels = None
depends_on = None


def upgrade() -> None:
    if 'esign_document_facts' in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table('esign_document_facts',
                    sa.Column('document_id', sa.String(length=32), nullable=False),
                    sa.Column('contract_id', sa.String(length=64), nullable=True),
                    sa.Column('how', sa.String(length=20), nullable=False),
                    sa.Column('changes', sa.JSON(), nullable=False),
                    sa.Column('values', sa.JSON(), nullable=False),
                    sa.Column('note', sa.String(length=300), nullable=False),
                    sa.Column('created', sa.Float(), nullable=False),
                    sa.Column('created_by', sa.String(length=32), nullable=True),
                    sa.PrimaryKeyConstraint('document_id'))


def downgrade() -> None:
    # Removes what was recognised in uploaded agreements (their type stays on the document). Never run automatically.
    op.drop_table('esign_document_facts')
