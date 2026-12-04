"""Team access, the replies inbox, corrections with wording and documents, the clause library (release 5.6)

* users.team_access: who may see and act on everyone's agreements, clients, envelopes and replies (NULL: off, as before).
* mail_inbound_state: a client's email reply marked handled, and the answers sent from the portal.
* esign_removed_documents: documents taken out of an envelope that was already sent (kept, never deleted).
* clause_library: company wording for standard clauses, one row per saved version.
* contract_revisions and document_archive: a generated agreement as it was before each correction, with its files.

Additive and idempotent: one nullable column and five new tables, created only when missing. Nothing existing changes,
no row is rewritten or removed.

Revision ID: 0017_team_corrections
Revises: 0016_document_facts
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '0017_team_corrections'
down_revision = '0016_document_facts'
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if 'team_access' not in {c['name'] for c in inspector.get_columns('users')}:
        with op.batch_alter_table('users') as batch:
            batch.add_column(sa.Column('team_access', sa.JSON(), nullable=True))
    if 'mail_inbound_state' not in tables:
        op.create_table('mail_inbound_state',
                        sa.Column('inbound_id', sa.String(length=32), nullable=False),
                        sa.Column('handled_at', sa.Float(), nullable=True),
                        sa.Column('handled_by', sa.String(length=32), nullable=True),
                        sa.Column('answers', sa.JSON(), nullable=False),
                        sa.Column('updated', sa.Float(), nullable=False),
                        sa.PrimaryKeyConstraint('inbound_id'))
    if 'esign_removed_documents' not in tables:
        op.create_table('esign_removed_documents',
                        sa.Column('id', sa.String(length=32), nullable=False),
                        sa.Column('envelope_id', sa.String(length=32), nullable=False),
                        sa.Column('name', sa.String(length=200), nullable=False),
                        sa.Column('source', sa.String(length=20), nullable=False),
                        sa.Column('source_document_id', sa.String(length=32), nullable=True),
                        sa.Column('agreement', sa.String(length=20), nullable=True),
                        sa.Column('pdf', sa.LargeBinary(), nullable=False),
                        sa.Column('sha256', sa.String(length=64), nullable=False),
                        sa.Column('pages', sa.Integer(), nullable=False),
                        sa.Column('reason', sa.String(length=20), nullable=False),
                        sa.Column('replaced_by', sa.String(length=32), nullable=True),
                        sa.Column('removed_at', sa.Float(), nullable=False),
                        sa.Column('removed_by', sa.String(length=32), nullable=True),
                        sa.ForeignKeyConstraint(['envelope_id'], ['esign_envelopes.id']),
                        sa.PrimaryKeyConstraint('id'))
        op.create_index('ix_esign_removed_documents_envelope_id', 'esign_removed_documents', ['envelope_id'])
    if 'clause_library' not in tables:
        op.create_table('clause_library',
                        sa.Column('id', sa.String(length=32), nullable=False),
                        sa.Column('entity', sa.String(length=100), nullable=False),
                        sa.Column('doc_type', sa.String(length=20), nullable=False),
                        sa.Column('clause_key', sa.String(length=300), nullable=False),
                        sa.Column('heading', sa.String(length=300), nullable=False),
                        sa.Column('version', sa.Integer(), nullable=False),
                        sa.Column('text', sa.Text(), nullable=True),
                        sa.Column('locked', sa.Boolean(), nullable=False),
                        sa.Column('note', sa.String(length=300), nullable=False),
                        sa.Column('created', sa.Float(), nullable=False),
                        sa.Column('created_by', sa.String(length=32), nullable=True),
                        sa.PrimaryKeyConstraint('id'),
                        sa.UniqueConstraint('entity', 'doc_type', 'clause_key', 'version', name='uq_clause_library_version'))
        op.create_index('ix_clause_library_lookup', 'clause_library', ['entity', 'doc_type'])
    if 'contract_revisions' not in tables:
        op.create_table('contract_revisions',
                        sa.Column('id', sa.String(length=32), nullable=False),
                        sa.Column('contract_id', sa.String(length=64), nullable=False),
                        sa.Column('revision', sa.Integer(), nullable=False),
                        sa.Column('payload', sa.JSON(), nullable=False),
                        sa.Column('reason', sa.Text(), nullable=False),
                        sa.Column('changes', sa.JSON(), nullable=False),
                        sa.Column('envelope_id', sa.String(length=32), nullable=True),
                        sa.Column('created', sa.Float(), nullable=False),
                        sa.Column('created_by', sa.String(length=32), nullable=True),
                        sa.ForeignKeyConstraint(['contract_id'], ['contracts.id']),
                        sa.PrimaryKeyConstraint('id'),
                        sa.UniqueConstraint('contract_id', 'revision', name='uq_contract_revisions'))
        op.create_index('ix_contract_revisions_contract_id', 'contract_revisions', ['contract_id'])
    if 'document_archive' not in tables:
        op.create_table('document_archive',
                        sa.Column('id', sa.String(length=32), nullable=False),
                        sa.Column('revision_id', sa.String(length=32), nullable=False),
                        sa.Column('document_id', sa.String(length=32), nullable=False),
                        sa.Column('name', sa.String(length=200), nullable=False),
                        sa.Column('kind', sa.String(length=20), nullable=False),
                        sa.Column('agreement', sa.String(length=20), nullable=False),
                        sa.Column('path', sa.Text(), nullable=False),
                        sa.Column('sha256', sa.String(length=64), nullable=False),
                        sa.Column('size', sa.Integer(), nullable=False),
                        sa.Column('body', sa.LargeBinary(), nullable=False),
                        sa.ForeignKeyConstraint(['revision_id'], ['contract_revisions.id']),
                        sa.PrimaryKeyConstraint('id'))
        op.create_index('ix_document_archive_revision_id', 'document_archive', ['revision_id'])


def downgrade() -> None:
    # Removes the 5.6 records (archived revisions, removed documents, clause wording, reply status). Never run automatically.
    for name in ('document_archive', 'contract_revisions', 'clause_library', 'esign_removed_documents', 'mail_inbound_state'):
        op.drop_table(name)
    with op.batch_alter_table('users') as batch:
        batch.drop_column('team_access')
