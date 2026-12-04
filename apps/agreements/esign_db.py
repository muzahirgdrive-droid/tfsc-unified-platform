"""E-signature and company mailbox tables (envelopes, recipients, fields, audit trail, mail outbox and inbox)."""
from sqlalchemy import (JSON, BigInteger, Boolean, Column, Float, ForeignKey, Index, Integer, LargeBinary, String, Table, Text,
                        UniqueConstraint, false, func, text)

from database import meta

envelopes = Table(
    'esign_envelopes', meta,
    Column('id', String(32), primary_key=True),
    Column('ref', String(20), nullable=False, unique=True),
    Column('owner_id', String(32), ForeignKey('users.id'), nullable=False),
    Column('entity', String(100), nullable=False),
    Column('client_id', String(32), ForeignKey('clients.id'), nullable=True),
    Column('contract_id', String(64), ForeignKey('contracts.id'), nullable=True),
    Column('subject', String(200), nullable=False),
    Column('message', Text, nullable=False),
    # draft | sent | completing | completed | declined | voided | expired | template
    Column('status', String(20), nullable=False),
    Column('template_name', String(150), nullable=True),
    Column('settings', JSON, nullable=False),
    Column('version', Integer, nullable=False),
    Column('created', Float, nullable=False),
    Column('updated', Float, nullable=False),
    Column('sent_at', Float, nullable=True),
    Column('expires_at', Float, nullable=True),
    Column('expiry_warned', Boolean, nullable=False),
    Column('completed_at', Float, nullable=True),
    Column('closed_at', Float, nullable=True),
    Column('close_reason', Text, nullable=True),
    Column('completion_attempts', Integer, nullable=False),
    Column('completion_next', Float, nullable=True),
    Column('completion_error', Text, nullable=True),
    Column('lease_until', Float, nullable=True),
    Column('certificate', LargeBinary, nullable=True),
    Column('certificate_sha256', String(64), nullable=True),
    Column('bulk_id', String(32), nullable=True, index=True),           # esign_bulk.id when sent by bulk send
    Column('test', Boolean, nullable=False, default=False, server_default=false()),  # practice run: [TEST] emails, watermarked, out of reports
)
Index('ix_esign_env_owner_updated', envelopes.c.owner_id, envelopes.c.updated)
Index('ix_esign_env_status', envelopes.c.status, envelopes.c.completion_next)
Index('ix_esign_env_client', envelopes.c.client_id, envelopes.c.created)
Index('ix_esign_env_contract', envelopes.c.contract_id)
Index('ix_esign_env_client_status', envelopes.c.client_id, envelopes.c.status)
Index('ix_esign_env_entity_status', envelopes.c.entity, envelopes.c.status, envelopes.c.updated)
Index('ix_esign_env_open', envelopes.c.status, sqlite_where=text("status IN ('sent', 'completing')"), postgresql_where=text("status IN ('sent', 'completing')"))

documents = Table(
    'esign_documents', meta,
    Column('id', String(32), primary_key=True),
    Column('envelope_id', String(32), ForeignKey('esign_envelopes.id'), nullable=False, index=True),
    Column('position', Integer, nullable=False),
    Column('name', String(200), nullable=False),
    Column('source', String(20), nullable=False),            # generated | upload | template | attachment (uploaded by a signer)
    Column('source_document_id', String(32), nullable=True),  # documents.id of a generated agreement
    Column('agreement', String(20), nullable=True),           # baa | services | nda for generated agreements
    Column('pdf', LargeBinary, nullable=False),
    Column('sha256', String(64), nullable=False),
    Column('pages', Integer, nullable=False),
    Column('page_sizes', JSON, nullable=False),               # [[width, height, rotation], ...] as displayed, in points
    Column('final_pdf', LargeBinary, nullable=True),
    Column('final_sha256', String(64), nullable=True, index=True),
    Column('created', Float, nullable=False),
    Column('recipient_id', String(32), nullable=True),          # the signer who uploaded an attachment
)
Index('ix_esign_docs_source', documents.c.source_document_id)

# What an uploaded agreement was recognised as (release 5.5, agreement_reader.py): the generated agreement it came from (by the
# reference printed on it) or the type its title names, what the sender changed in Word, and the values the record and Client
# Success take from it. One row per uploaded document that was recognised; removed with the document.
document_facts = Table(
    'esign_document_facts', meta,
    Column('document_id', String(32), primary_key=True),      # esign_documents.id
    Column('contract_id', String(64), nullable=True),          # the generated agreement's contract (reference found)
    Column('how', String(20), nullable=False),                 # reference | title | chosen
    Column('changes', JSON, nullable=False),                   # [{before, after, context, applied}]
    Column('values', JSON, nullable=False),                    # {effective_date, baa_effective_date, services: {index: {field: value}}}
    Column('note', String(300), nullable=False),
    Column('created', Float, nullable=False),
    Column('created_by', String(32), nullable=True),
)

recipients = Table(
    'esign_recipients', meta,
    Column('id', String(32), primary_key=True),
    Column('envelope_id', String(32), ForeignKey('esign_envelopes.id'), nullable=False, index=True),
    Column('role', String(12), nullable=False),               # signer | in_person | viewer | cc
    Column('role_name', String(60), nullable=False),          # label in templates ("Client", "Company signer")
    Column('routing_order', Integer, nullable=False),
    Column('name', String(150), nullable=False),
    Column('email', String(200), nullable=False),
    Column('access_code', Text, nullable=True),               # argon2 hash
    Column('note', Text, nullable=False),                     # private message for this recipient
    # created | sent | delivered | signed | completed | declined | auth_failed | reassigned
    Column('status', String(20), nullable=False),
    Column('sent_at', Float, nullable=True),
    Column('delivered_at', Float, nullable=True),
    Column('signed_at', Float, nullable=True),
    Column('declined_at', Float, nullable=True),
    Column('decline_reason', Text, nullable=True),
    Column('consent_at', Float, nullable=True),
    Column('ip', String(64), nullable=True),
    Column('user_agent', String(300), nullable=True),
    Column('auth_method', String(40), nullable=True),
    Column('signature_png', LargeBinary, nullable=True),
    Column('initials_png', LargeBinary, nullable=True),
    Column('signature_kind', String(10), nullable=True),      # typed | drawn | uploaded
    Column('auth_failures', Integer, nullable=False),
    Column('delivery', String(12), nullable=False),           # pending | sent | bounced | failed
    Column('delivery_error', Text, nullable=True),
    Column('reminders_sent', Integer, nullable=False),
    Column('last_reminder_at', Float, nullable=True),
    Column('created', Float, nullable=False),
    Column('progress', JSON, nullable=True),                  # values saved with "Finish later"
    Column('host_id', String(32), nullable=True),             # in-person signing: the user who hosts it
    Column('reassigned_to', String(32), nullable=True),       # "Assign to someone else": the new recipient
    # 5.4 reminders (reminders.py): switched off for this person on this envelope (by whom: sender | signer | staff), paused
    # until a moment, the point the schedule counts from after "skip the next reminder", and when the sender was told that
    # the last reminder went unanswered.
    Column('reminders_off', Boolean, nullable=False, default=False, server_default=false()),
    Column('reminders_off_source', String(12), nullable=True),
    Column('reminders_paused_until', Float, nullable=True),
    Column('reminder_anchor', Float, nullable=True),
    Column('reminder_final_notice_at', Float, nullable=True),
)
Index('ix_esign_rcpt_email', recipients.c.email, recipients.c.status)
Index('ix_esign_rcpt_lower_email', func.lower(recipients.c.email), recipients.c.status)

fields = Table(
    'esign_fields', meta,
    Column('id', String(32), primary_key=True),
    Column('envelope_id', String(32), ForeignKey('esign_envelopes.id'), nullable=False, index=True),
    Column('document_id', String(32), ForeignKey('esign_documents.id'), nullable=False),
    Column('recipient_id', String(32), ForeignKey('esign_recipients.id'), nullable=False),
    Column('page', Integer, nullable=False),
    # signature | initials | date_signed | name | first_name | last_name | email | company | title | text | number | date | checkbox |
    # radio | dropdown | attachment | note. options: choices, group/choice (radio), validation, max_length, tooltip, readonly/prefill, condition
    Column('kind', String(20), nullable=False),
    Column('x', Float, nullable=False), Column('y', Float, nullable=False),
    Column('w', Float, nullable=False), Column('h', Float, nullable=False),
    Column('required', Boolean, nullable=False),
    Column('label', String(100), nullable=False),
    Column('options', JSON, nullable=False),
    Column('value', Text, nullable=True),
    Column('filled_at', Float, nullable=True),
)
Index('ix_esign_fields_recipient', fields.c.recipient_id)

events = Table(
    'esign_events', meta,
    Column('id', String(32), primary_key=True),
    Column('envelope_id', String(32), ForeignKey('esign_envelopes.id'), nullable=False),
    Column('seq', Integer, nullable=False),
    Column('recipient_id', String(32), nullable=True),
    Column('at', Float, nullable=False),
    Column('kind', String(40), nullable=False),
    Column('actor', String(250), nullable=False),
    Column('ip', String(64), nullable=False),
    Column('user_agent', String(300), nullable=False),
    Column('detail', JSON, nullable=False),
    Column('prev_hash', String(64), nullable=False),
    Column('hash', String(64), nullable=False),
    Column('seal', String(64), nullable=True),                # keyed seal of the entry (esign.seal_of); the hash alone can be recomputed by anyone
    UniqueConstraint('envelope_id', 'seq', name='uq_esign_event_seq'),
)
Index('ix_esign_events_at', events.c.at)
Index('ix_esign_events_env_at', events.c.envelope_id, events.c.at)

tokens = Table(
    'esign_tokens', meta,
    Column('id', String(64), primary_key=True),               # sha256 of the token in a signing link
    Column('recipient_id', String(32), ForeignKey('esign_recipients.id'), nullable=False, index=True),
    Column('via', String(12), nullable=False),                # email | portal (one use, five minutes)
    Column('created', Float, nullable=False),
    Column('expires', Float, nullable=True),
)

sign_sessions = Table(
    'esign_sessions', meta,
    Column('id', String(64), primary_key=True),               # sha256 of the session cookie
    Column('csrf', String(64), nullable=False),
    Column('recipient_id', String(32), ForeignKey('esign_recipients.id'), nullable=False, index=True),
    Column('verified', Boolean, nullable=False),
    Column('via', String(12), nullable=False),                # email | portal
    Column('expires', Float, nullable=False, index=True),
    Column('created', Float, nullable=True),                  # the idle limit slides from here, never past the 4-hour limit
)

mailboxes = Table(
    'mailboxes', meta,
    Column('entity', String(100), primary_key=True),
    Column('address', String(200), nullable=False),
    Column('display_name', String(150), nullable=False),
    Column('mode', String(12), nullable=False),               # mailbox | relay | off
    Column('auth', String(16), nullable=False),               # password | google_sa
    Column('login', String(200), nullable=False),
    Column('secret', Text, nullable=True),                    # encrypted app password
    Column('sa_key', Text, nullable=True),                    # encrypted Google service account JSON
    Column('smtp_host', String(200), nullable=False),
    Column('smtp_port', Integer, nullable=False),
    Column('smtp_security', String(10), nullable=False),      # starttls | ssl | none
    Column('imap_enabled', Boolean, nullable=False),
    Column('imap_host', String(200), nullable=False),
    Column('imap_port', Integer, nullable=False),
    Column('imap_security', String(10), nullable=False),      # ssl | starttls | none
    Column('signer_email', String(200), nullable=False),
    Column('notify', JSON, nullable=False),
    Column('imap_uidvalidity', BigInteger, nullable=True),
    Column('imap_last_uid', BigInteger, nullable=True),
    Column('imap_last_poll', Float, nullable=True),
    Column('imap_error', Text, nullable=True),
    Column('imap_lease', Float, nullable=True),
    Column('smtp_error', Text, nullable=True),
    Column('last_test', JSON, nullable=False),
    Column('updated', Float, nullable=False),
    Column('updated_by', String(32), nullable=True),
    # Sending is paused for this mailbox until `paused_until` (pause_kind: auth | quota | connect | cap). Queued email waits;
    # nothing is dropped. Cleared when an email goes out, when the settings are saved or when a test email succeeds.
    Column('paused_until', Float, nullable=True), Column('pause_kind', String(12), nullable=True), Column('pause_reason', Text, nullable=True),
    Column('pause_count', Integer, nullable=True),
    Column('sent_day', String(10), nullable=True), Column('sent_count', Integer, nullable=True),   # emails sent on that (UTC) day
    Column('support_email', String(200), nullable=True),      # where this company's clients are told to write; empty: the mailbox address
)

outbox = Table(
    'mail_outbox', meta,
    Column('id', String(32), primary_key=True),
    Column('entity', String(100), nullable=False),
    Column('envelope_id', String(32), ForeignKey('esign_envelopes.id'), nullable=True, index=True),
    Column('recipient_id', String(32), nullable=True),
    Column('kind', String(40), nullable=False),
    Column('to_addrs', JSON, nullable=False),
    Column('cc_addrs', JSON, nullable=False),
    Column('bcc_addrs', JSON, nullable=False),
    Column('subject', String(300), nullable=False),
    Column('text', Text, nullable=False),
    Column('html', Text, nullable=False),
    Column('attachments', JSON, nullable=False),
    Column('message_id', String(250), nullable=False, unique=True),
    Column('state', String(12), nullable=False),              # queued | sending | sent | failed | bounced | uncertain (5.4)
    Column('attempts', Integer, nullable=False),
    Column('next_attempt', Float, nullable=False),
    Column('lease_until', Float, nullable=True),
    Column('last_error', Text, nullable=True),
    Column('created', Float, nullable=False),
    Column('sent_at', Float, nullable=True),
    # 5.4: when the message content was handed to the mail server. Set: the email may have been delivered, so it is never sent
    # again by itself (state 'uncertain' when no confirmation came).
    Column('handed_at', Float, nullable=True),
)
Index('ix_mail_outbox_queue', outbox.c.state, outbox.c.next_attempt)
Index('ix_mail_outbox_entity_queue', outbox.c.entity, outbox.c.state, outbox.c.next_attempt)

inbound = Table(
    'mail_inbound', meta,
    Column('id', String(32), primary_key=True),
    Column('entity', String(100), nullable=False),
    Column('uidvalidity', BigInteger, nullable=False),
    Column('uid', BigInteger, nullable=False),
    Column('kind', String(12), nullable=False),               # reply | bounce
    Column('message_id', String(250), nullable=False),
    Column('from_addr', String(250), nullable=False),
    Column('subject', String(300), nullable=False),
    Column('received', Float, nullable=False),
    Column('envelope_id', String(32), ForeignKey('esign_envelopes.id'), nullable=True, index=True),
    Column('recipient_id', String(32), nullable=True),
    Column('outbox_id', String(32), nullable=True),
    Column('snippet', Text, nullable=False),
    Column('created', Float, nullable=False),
    UniqueConstraint('entity', 'uidvalidity', 'uid', name='uq_mail_inbound_uid'),
)

inbound_files = Table(
    'mail_inbound_files', meta,
    Column('id', String(32), primary_key=True),
    Column('inbound_id', String(32), ForeignKey('mail_inbound.id'), nullable=False, index=True),
    Column('name', String(200), nullable=False),
    Column('content_type', String(100), nullable=False),
    Column('size', Integer, nullable=False),
    Column('sha256', String(64), nullable=False),
    Column('scan', String(20), nullable=False),               # clean | not_scanned
    Column('body', LargeBinary, nullable=False),
)

bulk = Table(
    'esign_bulk', meta,
    Column('id', String(32), primary_key=True),
    Column('owner_id', String(32), ForeignKey('users.id'), nullable=False, index=True),
    Column('template_id', String(32), nullable=False),
    Column('entity', String(100), nullable=False),
    Column('name', String(200), nullable=False),
    Column('created', Float, nullable=False),
    Column('total', Integer, nullable=False),
    Column('sent', Integer, nullable=False),
    Column('failed', Integer, nullable=False),
    Column('results', JSON, nullable=False),                  # [{row, name, email, envelope, ref, error}]
)

# Client profiles: the people at each client and every file kept for them (besides generated and signed agreements).
client_contacts = Table(
    'client_contacts', meta,
    Column('id', String(32), primary_key=True),
    Column('client_id', String(32), ForeignKey('clients.id'), nullable=False, index=True),
    Column('name', String(150), nullable=False),
    Column('email', String(200), nullable=False),
    Column('title', String(150), nullable=False),
    Column('phone', String(40), nullable=False),
    Column('role', String(40), nullable=False),               # signatory | billing | compliance | other
    Column('notes', Text, nullable=False),
    Column('created', Float, nullable=False),
    Column('updated', Float, nullable=False),
    Column('created_by', String(32), nullable=True),
)
Index('ix_client_contacts_email', client_contacts.c.email)

client_files = Table(
    'client_files', meta,
    Column('id', String(32), primary_key=True),
    Column('client_id', String(32), ForeignKey('clients.id'), nullable=False),
    Column('name', String(200), nullable=False),
    Column('content_type', String(100), nullable=False),
    Column('size', Integer, nullable=False),
    Column('sha256', String(64), nullable=False),
    Column('scan', String(20), nullable=False),               # clean | not_scanned
    Column('category', String(40), nullable=False),           # contract | correspondence | identification | insurance | other
    Column('note', Text, nullable=False),
    Column('body', LargeBinary, nullable=False),
    Column('uploaded_by', String(32), nullable=True),
    Column('created', Float, nullable=False),
)
Index('ix_client_files_client', client_files.c.client_id, client_files.c.created)

# Agreements a client signed before this portal (returned by email, DocuSign, Jotform): the record and, when uploaded, the signed
# copy (a client file, scanned like every upload). Dates are ISO dates (YYYY-MM-DD) as written on the agreement.
client_agreements = Table(
    'client_agreements', meta,
    Column('id', String(32), primary_key=True),
    Column('client_id', String(32), ForeignKey('clients.id'), nullable=False),
    Column('entity', String(100), nullable=False),            # the company's legal name
    Column('kind', String(20), nullable=False),               # baa | services | nda | other
    Column('title', String(200), nullable=False),
    Column('source', String(20), nullable=False),             # docusign | manual | jotform | other
    Column('signed_on', String(10), nullable=True),
    Column('effective_on', String(10), nullable=True),
    Column('client_signer', String(200), nullable=False),
    Column('company_signer', String(200), nullable=False),
    Column('reference', String(120), nullable=False),         # DocuSign envelope ID, Jotform submission ID
    Column('notes', Text, nullable=False),
    Column('file_id', String(32), ForeignKey('client_files.id'), nullable=True),
    Column('created', Float, nullable=False),
    Column('created_by', String(32), ForeignKey('users.id'), nullable=True),
    Column('updated', Float, nullable=False),
    Column('test', Boolean, nullable=False, default=False, server_default=false()),
)
Index('ix_client_agreements_client', client_agreements.c.client_id, client_agreements.c.signed_on)
Index('ix_client_agreements_file', client_agreements.c.file_id)

# Import previous clients: a staging area per import, nothing reaches the client records until it is committed. Removed after
# commit or cancel; forgotten imports expire after seven days.
client_imports = Table(
    'client_imports', meta,
    Column('id', String(32), primary_key=True),
    Column('owner_id', String(32), ForeignKey('users.id'), nullable=False, index=True),
    Column('created', Float, nullable=False),
    Column('updated', Float, nullable=False),
    Column('expires', Float, nullable=False, index=True),
    Column('sheet', JSON, nullable=True),                     # {name, headers, mapping, rows}
    Column('choices', JSON, nullable=False),                  # item key -> {client_id | new | skip, name}
)

client_import_files = Table(
    'client_import_files', meta,
    Column('id', String(32), primary_key=True),
    Column('import_id', String(32), ForeignKey('client_imports.id'), nullable=False, index=True),
    Column('name', String(200), nullable=False),
    Column('size', Integer, nullable=False),
    Column('sha256', String(64), nullable=False),
    Column('scan', String(20), nullable=False),
    Column('pages', Integer, nullable=True),
    Column('found', JSON, nullable=False),                    # what was read from the file (pdf_facts.read)
    Column('body', LargeBinary, nullable=False),
    Column('created', Float, nullable=False),
)

# ------------------------------------------------------------------ release 5.6: team inbox, corrections, clause library
# What the team did with a client's email reply (mail_inbound kind 'reply'): marked handled, and answers sent from the portal.
inbound_state = Table(
    'mail_inbound_state', meta,
    Column('inbound_id', String(32), primary_key=True),       # mail_inbound.id
    Column('handled_at', Float, nullable=True),
    Column('handled_by', String(32), nullable=True),
    Column('answers', JSON, nullable=False),                  # [{at, by, by_name, text, outbox_id}]
    Column('updated', Float, nullable=False),
)

# A document taken out of an envelope that was already sent (Correct › documents or wording): kept here, never thrown away,
# with who took it out, when and why (removed, replaced by another file, or replaced by a corrected revision).
removed_documents = Table(
    'esign_removed_documents', meta,
    Column('id', String(32), primary_key=True),               # the document's own id while it was in the envelope
    Column('envelope_id', String(32), ForeignKey('esign_envelopes.id'), nullable=False, index=True),
    Column('name', String(200), nullable=False),
    Column('source', String(20), nullable=False),
    Column('source_document_id', String(32), nullable=True),
    Column('agreement', String(20), nullable=True),
    Column('pdf', LargeBinary, nullable=False),
    Column('sha256', String(64), nullable=False),
    Column('pages', Integer, nullable=False),
    Column('reason', String(20), nullable=False),             # removed | replaced | revised
    Column('replaced_by', String(32), nullable=True),          # the document that took its place
    Column('removed_at', Float, nullable=False),
    Column('removed_by', String(32), nullable=True),
)

# The company's clause library: wording that replaces a standard clause in every new agreement of that type. Each save is a
# new version (never overwritten); the latest version of a clause is the one in use. text NULL: back to the standard wording.
clause_library = Table(
    'clause_library', meta,
    Column('id', String(32), primary_key=True),
    Column('entity', String(100), nullable=False),
    Column('doc_type', String(20), nullable=False),            # baa | services | nda
    Column('clause_key', String(300), nullable=False),
    Column('heading', String(300), nullable=False),
    Column('version', Integer, nullable=False),
    Column('text', Text, nullable=True),
    Column('locked', Boolean, nullable=False),                 # a correction cannot change this clause (Super Admin can)
    Column('note', String(300), nullable=False),
    Column('created', Float, nullable=False),
    Column('created_by', String(32), nullable=True),
    UniqueConstraint('entity', 'doc_type', 'clause_key', 'version', name='uq_clause_library_version'),
)
Index('ix_clause_library_lookup', clause_library.c.entity, clause_library.c.doc_type)

# A generated agreement corrected after it was made (Correct › wording): what it was before each correction, with its files.
contract_revisions = Table(
    'contract_revisions', meta,
    Column('id', String(32), primary_key=True),
    Column('contract_id', String(64), ForeignKey('contracts.id'), nullable=False, index=True),
    Column('revision', Integer, nullable=False),               # the revision these were (1: as first generated)
    Column('payload', JSON, nullable=False),
    Column('reason', Text, nullable=False),
    Column('changes', JSON, nullable=False),                   # {details: [...], clauses: [...]}
    Column('envelope_id', String(32), nullable=True),
    Column('created', Float, nullable=False),
    Column('created_by', String(32), nullable=True),
    UniqueConstraint('contract_id', 'revision', name='uq_contract_revisions'),
)
document_archive = Table(
    'document_archive', meta,
    Column('id', String(32), primary_key=True),
    Column('revision_id', String(32), ForeignKey('contract_revisions.id'), nullable=False, index=True),
    Column('document_id', String(32), nullable=False),         # documents.id (the row now holds the corrected file)
    Column('name', String(200), nullable=False),
    Column('kind', String(20), nullable=False),
    Column('agreement', String(20), nullable=False),
    Column('path', Text, nullable=False),
    Column('sha256', String(64), nullable=False),
    Column('size', Integer, nullable=False),
    Column('body', LargeBinary, nullable=False),
)
