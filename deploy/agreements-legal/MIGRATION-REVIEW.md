# Database migration review: TFSC Agreements 5.6 on legal.24-7consultancy.cloud

Production runs release 5.3 (`32267ca`, revision **`0014_integration_feed`**) or, if package 5.4.0-legal.2 was installed,
release 5.4 (revision **`0015_reminders`**). The update applies only what is missing, in order:

| From | Applied by this update |
|---|---|
| `0014_integration_feed` (5.3) | `0015_reminders`, `0016_document_facts`, `0017_team_corrections` |
| `0015_reminders` (5.4) | `0016_document_facts`, `0017_team_corrections` |
| `0016_document_facts` (5.5) | `0017_team_corrections` |

Migrations already applied are not run again (Alembic starts from the recorded revision). The migration history is
unchanged: no migration was removed, renamed or edited. **Every one of the three only adds**: new tables, one new
nullable column, new indexes on new tables, and (0015 only) new rows in its own new table. No existing row is updated or
deleted, no column is dropped, renamed or retyped. Users, clients, agreements, envelopes, signatures and files are not
touched.

## 0017_team_corrections (new in 5.6)

| | |
|---|---|
| Revises | `0016_document_facts` |
| Column added | `users.team_access` JSON NULL. Existing users get NULL, which means **off**: they see only their own work, exactly as before, until a Super Admin switches team access on |
| Tables created | `mail_inbound_state` (a client reply's handled time and person, the answers sent); `esign_removed_documents` (documents taken out of an envelope already sent: the PDF is kept, never deleted); `clause_library` (company wording for a standard clause, one row per saved version); `contract_revisions` (a generated agreement's details as they were before each correction, the reason and what changed); `document_archive` (the generated files as they were before each correction) |
| Indexes created | `ix_esign_removed_documents_envelope_id`, `ix_clause_library_lookup`, `ix_contract_revisions_contract_id`, `ix_document_archive_revision_id`, all on the new, empty tables |
| Rows inserted | none |
| Existing data affected | **None changed.** |
| Additive | Yes. `batch_alter_table('users')` on PostgreSQL is a plain `ALTER TABLE users ADD COLUMN team_access JSON` (no table copy; Alembic's batch mode only copies tables on SQLite). |
| Idempotent | Yes: the column and each table are created only when missing (checked by inspection first). |
| Locking | `ADD COLUMN` of a nullable column without a default: a brief exclusive lock on `users`, no rewrite (milliseconds once granted). The new tables lock nothing existing; the foreign keys reference `esign_envelopes` and `contracts`, so PostgreSQL holds a SHARE ROW EXCLUSIVE lock on those two tables (reads continue, writes wait) for the moment the empty table is created; the whole migration runs in one transaction, so these locks last until it commits (well under a second in the rehearsal). |
| Runs with the previous version still serving | Yes (rehearsed): the previous version reads users without the new column and ignores the new tables. |
| Downgrade (never run automatically) | **Destroys 5.6 records:** drops the five tables (kept copies of corrected agreements and of removed documents, clause wording and its history, reply status and answers) and `users.team_access`. |

## 0016_document_facts (new in 5.5, first applied on this server by this update)

| | |
|---|---|
| Revises | `0015_reminders` |
| Table created | `esign_document_facts` (document_id primary key, contract_id, how, changes JSON, values JSON, note, created, created_by): for an uploaded PDF, the generated agreement it came from or the type its title names, and the values read from it |
| Columns added, indexes, rows | none |
| Existing data affected | **None changed.** |
| Additive / idempotent | Yes / yes (created only when missing). |
| Locking | none on existing tables. |
| Downgrade (never run automatically) | drops the table: what was recognised in uploaded agreements (their type stays on the document). |

How it is applied: `agreements.sh update` runs `database.init_db()` from the **new** image in a one-off container with the
web service's own configuration, after the encrypted, verified copy. `init_db()` takes a PostgreSQL advisory lock (one
migrator at a time) and runs `alembic upgrade head` inside **one transaction**: if anything fails, PostgreSQL undoes all
of it and nothing is switched. Statement timeout off, lock timeout 60 s (if a running request holds a lock longer, the
migration stops cleanly and can be repeated).

## 0015_reminders (5.4; applied by this update only when production is still on 5.3)

| | |
|---|---|
| Revises | `0014_integration_feed` |
| Tables created | `reminder_rules` (id, name, description, first_after, every, max_count, weekdays JSON, hour_from, hour_to, combine, skip_opened_hours, remind_viewers, allow_signer_stop, notify_sender_after_last, active, builtin, created, updated, updated_by); `reminder_optouts` (id, email, name, entity, reason, until, created, created_by, created_by_name, removed_at, removed_by) |
| Columns added | `esign_recipients.reminders_off` BOOLEAN NOT NULL DEFAULT false; `esign_recipients.reminders_off_source` VARCHAR(12) NULL; `esign_recipients.reminders_paused_until` FLOAT NULL; `esign_recipients.reminder_anchor` FLOAT NULL; `esign_recipients.reminder_final_notice_at` FLOAT NULL; `mail_outbox.handed_at` FLOAT NULL |
| Indexes created | `ix_reminder_optouts_email` on `reminder_optouts(email)` (`CREATE INDEX IF NOT EXISTS`, on the new, empty table) |
| Rows inserted | 4 rules in `reminder_rules`: Standard (2, 3, 4), Gentle (5, 7, 2), Firm (1, 2, 6), Off (max 0), all Mon–Fri 9–17 |
| Settings inserted | `settings['reminders:installed_at']` = the moment of the migration (no "not signed" notices for reminders sent before it) |
| Existing data affected | **None changed.** Existing recipient rows get `reminders_off = false` and NULL in the four other columns; existing outbox rows get `handed_at = NULL`. No row is updated or deleted, no type changes, no rename. |
| Additive | Yes: only CREATE TABLE, ADD COLUMN (nullable, or with a constant default), CREATE INDEX, INSERT of new rows. |
| Idempotent | Yes: each table, column, index, rule and the setting is created only when missing (checked by inspection first). |
| Locking | `ALTER TABLE ... ADD COLUMN` takes a brief exclusive lock on `esign_recipients` and `mail_outbox`; on PostgreSQL 16 a constant default needs no table rewrite, so it lasts milliseconds once granted. |
| Runs with 5.3 still serving | Yes (it did in the rehearsal): 5.3 inserts recipients without the new columns (defaults apply) and ignores the new tables. |
| Downgrade (never run automatically) | **Destroys reminder data:** drops `reminder_optouts`, `reminder_rules` (with any rules the owner added), the five recipient columns (who was switched off, paused, skipped, told), `mail_outbox.handed_at`, and deletes the `reminders:%` settings (defaults per company, pause for everyone, installed_at). |

Behaviour once 5.4 runs (not a schema change, but a consequence to know): envelopes already out for signature follow
their company's default rule (Standard) and keep their count of reminders already sent. An envelope whose last reminder
under 5.3 was long ago can receive its next reminder in the first sending window after the update (as 5.3 would have),
limited to one automatic email per person per company per day and two in all. Envelopes set to Off in 5.3 stay off.

## Compatibility with production (revision 0014 or 0015, database tfsc, user crm)

- The chain is `0014_integration_feed` → `0015_reminders` → `0016_document_facts` → `0017_team_corrections`, each
  revising the one before. `agreements.sh preflight` stops unless the revision is one of these four (0017 after an
  earlier attempt: nothing left to apply).
- It runs as the database user in the production `DATABASE_URL` (the running containers' value, kept), in database `tfsc`.
  It needs the rights to CREATE TABLE, ALTER TABLE ... ADD COLUMN, CREATE INDEX and INSERT in `tfsc`. The owner or a
  superuser has them; 0014 and 0015 needed the same rights.
- It does not use, create or rename any other database (no `crm` database is needed by the migration or by the script).
- **Sandbox, 5.6 (not your VPS):** see VALIDATION-REPORT.md: the simulated production was updated to 5.6 with this
  package and every existing row and file compared before and after.
- **Sandbox, 5.4 (not your VPS):** simulated production with PostgreSQL 16, database `tfsc`, no `crm` database, application
  user `crm`, revision `0014_integration_feed`, 5.3 running, real data (users, clients, contracts, documents, envelopes,
  a signature). Applied 0014 → 0015 with Compose v5.6.0 while 5.3 served. Afterwards every business table, signature and
  stored file was identical (row hashes on the columns that existed before). 5.3 ran on 0015 after a manual and after an
  automatic rollback. A pre-update copy taken at 0014 restored completely into a throwaway database.
- **On your VPS:** the preflight confirms the revision, the database and the user; the update prints
  `database revision 0014_integration_feed -> 0017_team_corrections` (or `0015_reminders -> 0017_team_corrections`).

## 0001–0014 (already applied in production; listed for completeness)

| Migration | Upgrade does | Additive | Downgrade removes |
|---|---|---|---|
| 0001_agreements_baseline | creates the 19 baseline tables and their indexes | yes | all 19 tables (everything) |
| 0002_esign | the e-signature tables and their indexes | yes | those tables |
| 0003_docusign_parity | new tables, columns and indexes for envelope features | yes | them |
| 0004_premium_portal | new tables and columns | yes | them |
| 0005_signature_size | one column | yes | it |
| 0006_custom_companies | companies table, one column | yes | them |
| 0007_test_marks | test markers (one column) | yes | it |
| 0008_client_records | client numbers (new column, filled for existing clients), past agreements, import staging tables | yes (fills only the new column) | them |
| 0009_five_companies | data only: five more companies (existing ones untouched) | yes | nothing |
| 0010_billing_nest_letterhead | data only: one company's letterhead where the old file was still in use | yes | nothing |
| 0011_client_trash | Trash columns on clients (nullable), client number registry, protective triggers | yes | them |
| 0012_audit_fixes | session start times, mailbox pause columns, an index, a protected signing history | yes | them |
| 0013_followups_margins | follow-up notes table; side margins set for future agreements only | yes | the table |
| 0014_integration_feed | the OCS feed tables (feed, offered clients, tokens) and two settings; indexes built later by the worker without blocking | yes | them |

## Rules for this server

- **No automatic downgrade, ever.** `agreements.sh rollback` and the automatic step-back switch the application image
  only. The previous version (5.3 or 5.4) runs on the 0017 schema: its migration step sees a newer revision, logs
  "Database revision 0017_team_corrections is newer than this release; starting without migrating" and starts
  (`migrate.py`; tested in the rehearsals).
- To truly undo the schema, restore the encrypted pre-update copy instead (UPDATE-AND-ROLLBACK.md). That also undoes
  every business change made after the copy, so it is a last resort, decided by the owner.
- A future release with a migration not listed in `prod.conf` (`KNOWN_MIGRATIONS`) is flagged by
  `validate-release.sh`; one containing a drop, alter, rename, DELETE or TRUNCATE in `upgrade()` is flagged for review.
