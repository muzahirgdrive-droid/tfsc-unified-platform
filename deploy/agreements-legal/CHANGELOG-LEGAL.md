# Change log: TFSC Agreements, production package for legal.24-7consultancy.cloud

## Package 5.6.0-legal.4 (TFSC Agreements 5.6.0): each company's own reference numbers

Built on 5.6.0-legal.3 exactly as delivered (the CRM activity feed is unchanged). One correction asked by the owner:
every agreement generated here was numbered `TFSC-…` and every envelope had a bare `1A2B3C4D-5E6F`, whichever company it
was for. From this package each company's **new** agreements and envelopes start with that company's initials: House
of RCM `HORM-`, 24-7 Consultancy `TFSC-` (as before), Scribe Align `SA-`, Extended Health Services `EHS-`, Quantum
Medical Services `QMS-`, MedEquity Solutions `MS-`, 3E Medical Billing `3EMB-`, Billing Nest `BN-`; a company added
later gets its initials. A Super Admin can change a prefix (Admin › Company settings › Edit company details).

- **Existing data is not touched.** No migration, no table, no column; nothing is renumbered. Agreements and envelopes
  made before the update keep exactly their references. A prefix a Super Admin sets is stored in the settings table
  (`reference_prefixes`) only when it is set.
- **What stays the same:** the 32 characters after an agreement's prefix are still its generation job's id, so an
  uploaded copy is recognised by them whatever its prefix (`TFSC-` or `HORM-`), and the links to its job (CRM review,
  wording correction, Trash) work for both. The OCS feed's contract allows any reference text; its shape, address and
  tokens are unchanged. The CRM reads references as text and links on client number, phone and email, as before.
- **Signed PDFs:** the line in the left margin reads `Envelope ID: HORM-1A2B3C4D-5E6F` for a new envelope (the company is
  in the reference). An envelope made before the update keeps `TFSC Envelope ID: …` when it completes.
- **Fixed on the way:** emptying the Trash of a client kept the generation record of its signed agreements only when
  the reference started with `TFSC-`; it now finds them from any prefix.

Files: `apps/agreements/references.py` (new), `worker.py` (agreement reference), `esign.py` (envelope reference),
`agreement_reader.py` (recognition by the 32 characters), `client_trash.py`, `corrections.py`, `crm_bridge.py` (the job
from any prefix), `portal.py` (preview), `esign_pdf.py` (margin line), `company_admin.py`, `companies.py`, `admin.js`
(Reference prefix in Company settings), `esign.js`, tests `test_references_legal4.py` and `test_crm_activity_legal3.py`
(new; legal.3 had no tests in the repository), `test_esign.py` (the margin line), `prod.conf`
(`PACKAGE_BUILD=5.6.0-legal.4`), UPDATE-AND-ROLLBACK.md (= START-HERE.md, section C.1), CHANGELOG-LEGAL.md,
VALIDATION-REPORT.md.

## Package 5.6.0-legal.3 (TFSC Agreements 5.6.0): read-only agreement activity for the TFSC CRM

One addition to 5.6.0-legal.2, so that the TFSC CRM (on its own server) can show "Agreement sent" as soon as an envelope
goes out here, with nothing typed twice. Nothing else changes: the application version stays 5.6.0, the database stays
at `0017_team_corrections`, and the OCS feed, its contract, its tokens and its address are the same byte for byte.

- **New file** `apps/agreements/crm_activity.py`: two GET routes under `/api/integration/crm/v1/` (`/meta` and
  `/envelopes`). They answer only to a valid integration token, checked by the same function as the OCS feed
  (`integration_v1.authorize`, with its limit on refused tokens). They read envelopes, recipients and clients and write
  nothing (the token's "last used" time is updated by that same shared check, at most once a minute, as for OCS).
- **What the CRM sees:** per envelope its reference, status (prepared, sent, viewed, declined, voided, expired,
  completed), the client's reference, number, name, phone and email, the agreement kinds, and the times it was
  created, sent, first viewed, completed or closed; per signer the name, email, order and status.
- **Never shown:** test envelopes, test clients, templates, message bodies, private notes, decline reasons, access
  codes, signatures, IP addresses, documents. An erased (purged) client is listed with no details.
- **`portal.py`:** two lines after `integration_v1.install(app)` switch the module on. No other line changed.
- No migration, no table, no column, no background job, no change to any screen, to Caddy, PostgreSQL, ClamAV, backups
  or volumes.

Files: `apps/agreements/crm_activity.py` (new), `apps/agreements/portal.py` (2 lines), `VERSION`
(`build 5.6.0-legal.3`), `prod.conf` (`PACKAGE_BUILD=5.6.0-legal.3`), UPDATE-AND-ROLLBACK.md (= START-HERE.md, new
section D.2), CHANGELOG-LEGAL.md, VALIDATION-REPORT.md. `apps/agreements/HANDOFF-MANIFEST.sha256` is an older handoff
list that no script reads; it is left as it was.

## Package 5.6.0-legal.2 (TFSC Agreements 5.6.0): authenticated pre-update copies

A maintenance correction of 5.6.0-legal.1, limited to the encrypted pre-update copy. The application, migrations,
database schema, OCS integration, Caddy, PostgreSQL, ClamAV, volumes and every other safeguard are unchanged.

- **Why:** the copy was encrypted with AES-256-CBC. CBC hides the content but does not detect changes: a modified copy
  could decrypt without an error.
- **Encrypt-then-MAC:** the copy itself is made exactly as before (same cipher, same passphrase, so older copies and
  tools stay compatible). Beside it, `<copy>.dump.enc.auth` records the file name, size, database, time, the
  encryption and the key derivation, and an HMAC-SHA256 over that record and every byte of the encrypted copy. The
  HMAC key is derived from the backup passphrase with PBKDF2-HMAC-SHA256, a random 128-bit salt of its own and
  600000 iterations, so it is independent of the encryption key.
- **Checked before every decryption:** `agreements.sh update` (and `predump`) authenticates the new copy, then checks
  authentication again before each decrypting check (every block read by pg_restore; the table list). Any failure stops
  the update before anything changes. The manual restore (UPDATE-AND-ROLLBACK.md, F.1) authenticates first; its
  `restore` step authenticates again and decrypts only after that.
- **No secret exposed:** openssl reads the passphrase from the backup container's environment (`-pass env:`); the
  derived key exists only in shell variables and pipes inside the backup container. Neither appears in a command line,
  log or output.
- **Existing copies:** never changed, signed afterwards or removed. A copy without `.auth` is reported as
  UNAUTHENTICATED and refused by the new tool; it stays recoverable with the earlier procedure (F.2), with a warning.
- Preflight also checks the backup container has `xxd` and an openssl with `-saltlen` (3.2 or later).

Files: `deploy/agreements-legal/backup-auth.sh` (new), `agreements.sh` (and the same file at the top of the package),
`validate-release.sh` (checks backup-auth.sh is present), `prod.conf` (`PACKAGE_BUILD=5.6.0-legal.2`),
UPDATE-AND-ROLLBACK.md (= START-HERE.md), CHANGELOG-LEGAL.md, VALIDATION-REPORT.md.

## Package 5.6.0-legal.1 (TFSC Agreements 5.6.0)

`TFSC-Agreements-Legal-5.6.0-legal.1-<date>-<commit>.zip`. It installs over 5.3 (revision 0014) or over 5.4
(package 5.4.0-legal.2, revision 0015) with the same three commands, and no file needs editing on the server.

### The design

The original design of 5.4 is kept. The trial look in the style of TFS Client Success (5.5, `house.css`) is removed;
the sign-in page and every screen look as in 5.4. New screens use the same styles.

### New in 5.6

1. **Team access to agreements.** A switch per user in Create user and Edit user (Super Admin; an Admin can pass on only
   rights they have). Off by default for every existing user: they keep seeing only their own work. On: the person sees
   every client, agreement and envelope, plus the rights ticked: create agreements for any client; send and follow up
   on any envelope; read and answer client replies; correct, resend or void anyone's envelope. **Team access for
   everyone** sets it for all Admins and Users at once. Every change is in the Activity log. The users list shows "Own
   work" or "Team" with the rights.
2. **Inbox for client replies.** Every email reply from a client, with the envelope it belongs to. Answer from the
   company mailbox (the answer is kept with the reply), mark handled, show handled or open ones. The envelope's page
   shows its replies with their state and a link to answer.
3. **Correct a sent envelope, like DocuSign, and more.** Correct menu on an envelope out for signature:
   - *Edit the agreement*: the details (client name, address, signatory, title, email, dates, governing state, notice,
     payment and cure days, special terms) and the wording of every clause, with a red-line of each change and a
     summary of what the client will see. The agreement is generated again from the corrected details;
   - *Replace, remove or add documents*: keep, replace or remove each document, add new PDF or Word files (scanned
     for viruses, as uploads always are);
   - *Recipients and fields*, *Names, emails and access codes* (as before).

   Sending a correction voids every old signing link. Everyone receives a new link with the reason; a person who had
   already signed is asked to sign again. Fields placed by hand are kept where their page still exists. The earlier
   version of the agreement (its details and files) and every removed document are **kept** and can be downloaded
   from the envelope's history; nothing is deleted. A correction is refused while the agreement is in a CRM review,
   when another envelope of the same agreement is completed or being completed, or once the envelope is no longer out
   for signature.
4. **Clause library** (Admin): the company's own wording for each standard clause, per company and agreement type,
   with find, history of every saved version, "put back standard" and lock (a locked clause can be changed in a
   correction only by a Super Admin). New agreements use the company wording.

### From 5.5 (kept)

Uploaded PDFs of an agreement generated here are recognised (type, client, fee and date changes made in Word), and
the client's status and the Client Success feed follow the upload (values only; the feed's shape is unchanged).
A signed BAA is not generated again unless replaced with a reason. Initials stay off letterhead artwork. The Create user
dialog scrolls with Save always visible.

### Database

Migrations `0016_document_facts` and `0017_team_corrections`: new tables and one new empty column, nothing existing
changed (MIGRATION-REVIEW.md). From 5.3 the update also applies `0015_reminders` (unchanged from 5.4).

### OCS (TFS Onboarding and Client Success)

Not changed. The integration feed (`/api/integration/v1`), its schemas, its address, its tokens and the `tfsc-link`
network are the same; the released schemas in `packages/integration-contract/agreements-v1/released` are byte for byte
those of 5.4. The update checks that OCS still reaches the feed if it did before.

### Production scripts

- `agreements.sh update` keeps the image running at that moment as the rollback target by itself (adds the tag
  `tfsc-agreements:rollback-<date>-<id>`, records it in `state/rollback-image`); `rollback` returns to it. Before, a
  second update needed `ROLLBACK_IMAGE` edited by hand in `prod.conf`.
- `preflight` accepts revisions 0014, 0015, 0016 and 0017.
- `prod.conf`: `PACKAGE_BUILD=5.6.0-legal.1`, `KNOWN_MIGRATIONS` with 0016 and 0017. Every production fact unchanged.

### Application files changed since package 5.4.0-legal.2

```
new  corrections.py wording.py wording.js inbox.js ui_kit.js agreement_reader.py inbox.py
new  migrations/versions/0016_document_facts.py migrations/versions/0017_team_corrections.py
     app.js client_import.py client_records.py clients.py database.py esign.js esign.py esign_db.py esign_pdf.py
     followups.py index.html integration_v1.py mailer.py marks.py migrate.py portal.js portal.py reminders.py
     security.py server.py ui.css worker.py
```

---

# Earlier: package 5.4.0-legal.2

Package `TFSC-Agreements-Legal-5.4.0-legal.2-<date>-<commit>.zip` (build 5.4.0-legal.2; replaces 5.4.0 legal build 1, `0cf8ef5`). It contains the full 5.4 release plus the production
adaptation. It replaces the earlier 5.4 ZIP (`TFSC-Agreements-Deploy-2026-11-25-97e2d02.zip`), which carried only the
upstream deployment files and must not be used on this server.

## 0. Package 5.4.0-legal.2: corrections after the owner's review against the live server

The application is unchanged (5.4.0). Every correction is in the production adaptation:

| # | Issue found in review | Correction | Files |
|---|---|---|---|
| 1 | `health_port()` required a published host port; production's web container has none, so the preflight failed | Removed `health_port()`, `TFSC_HEALTH_PORT` and the web `ports:` mapping. Health and version are asked inside the web container (`web_health`, `docker exec`), and Caddy's path is probed on `alphabridge_edge`. Used by `preflight`, `update`, `wait_healthy`, the automatic step back, `rollback` and `status`. The compose and the checker now require that the web publishes no port. | agreements.sh, compose.yaml, legalcheck.py, validate-release.sh, prod.conf (`WEB_PORTS=none`) |
| 2 | `cmd_preflight()` used database `crm` in `pg_isready` and `psql` | Every database command uses `$DB_NAME` (`tfsc`) and `$DB_SUPERUSER` (`crm`). The preflight also runs `select 1` on `tfsc` and checks the revision is `0014_integration_feed`. The postgres health check in compose uses `tfsc`. The release check fails on any `-d crm` in the script. | agreements.sh, compose.yaml, legalcheck.py |
| 3 | Compose defaults would have changed the pools (web 8+4, worker 3+2); production runs `DB_POOL_SIZE=5` | The new containers get **exactly** the running containers' environment. `capture` copies every variable (and web processes, names, limits, networks, aliases, mounts) into `state/compose.runtime.yaml` (mode 600, server only). Variables production does not set stay unset (`DB_POOL_OVERFLOW` is not set today: application default 5). `compare` then requires the result to equal the running containers. Compose defaults are now 5/5, which only apply without the override. `APP_EXPECT` checks web and worker `DB_POOL_SIZE=5`. The preflight shows the maximum connections (unchanged). | legalcheck.py, agreements.sh, compose.yaml, prod.conf |
| 4 | OCS API not on `tfsc-link` | The Legal update creates `tfsc-link` if missing and puts Legal on it as `tfsc-agreements-legal`. The OCS side is a separate, documented change (exact compose lines, command, impact, undo). The preflight reports whether the OCS API is on `tfsc-link`, read-only. The Legal update never touches OCS. | OCS-TFSC-LINK.md, agreements.sh |
| 5 | Environment variables (`TFSC_MAIL_PRIVATE_HOSTS` and others) | No variable is dropped or changed: all are copied from the running containers (names listed, values never shown). `TFSC_MAIL_PRIVATE_HOSTS` is not in the upstream compose: unless it is `true`, the mailer refuses mail servers on private network addresses (`mailer.py`, `refuse_internal_host`); `true` is meant for a test mail server. In the build-1 report it appeared only because the sandbox simulation set it for its local test mail server; production does not need it, and the update keeps it exactly as production has it (set or not). | legalcheck.py |
| 6 | Validation used Compose v5.7.1 | Everything re-run with Compose **v5.6.0** (official binary, checksum verified). | — |
| 7 | (found while testing with v5.6.0) Compose records a variable left unset as a bare name in `docker inspect`; read as empty, a later rollback would have set `DB_POOL_OVERFLOW=''` and the app could not start | A bare name is read as unset; the rollback in the tests got exactly the original environment | legalcheck.py |
| 8 | (found while testing) the release check reported `0.0.0.0` lines to the repository linter | Marked as comparison values; the repository's `ruff check .` passes | legalcheck.py |

Also new: `PACKAGE_BUILD=5.4.0-legal.2` (in the package name and VERSION).

## 1. Production adaptation (new; nothing like it was in any earlier package)

- **`agreements.sh` (top of the package) is now the production script.** The upstream script's problems on this server,
  and what replaced each, are in PRODUCTION-ADAPTATION.md §3. In short:
  - it uses the web service `legal-agreements` everywhere;
  - it never acts on PostgreSQL, backup or ClamAV (`docker exec` on the running containers only);
  - every `up` is `--no-deps --no-build legal-agreements agreements-worker`;
  - it never builds PostgreSQL, never prunes, never runs `down`, never deletes backups;
  - the rollback image is `tfsc-agreements:rollback-20261125`, verified by image ID;
  - the encrypted pre-update copy is made in the backup container and verified (the whole copy decrypted and read by
    `pg_restore`, then the table list checked for the key tables);
  - automatic step back to the verified image when the new version is unhealthy;
  - `install`, `start`, `stop`, `restart` and `down` are refused; `restart-app` restarts web and worker only.
- **`preflight`** (new, read-only) compares every environment variable (values compared, never printed), mount,
  network, alias, published port and container name of the running web and worker with what the new configuration
  would create. It stops on any loss or change, and checks images, volumes, networks, PostgreSQL settings, the backup
  container's tools and room.
- **`deploy/agreements-legal/compose.yaml`** (new, production): project `tfsc-agreements-legal`; services
  `legal-agreements`, `agreements-worker`, `postgres`, `backup`, `clamav`. Everything else follows from production:
  - networks: external `alphabridge_edge` (alias `tfsc-agreements-legal`), `tfsc-link` and the project default network;
  - volumes: all seven external, with the exact production names;
  - images: backup `tfsc-postgres:20261110-c803dc9`, PostgreSQL `tfsc-postgres:16`, never built; `pull_policy: never`;
  - PostgreSQL 100 connections / 256MB / 4GB / WAL archiving;
  - application settings: in build 2, whatever the running containers have, copied by agreements.sh
    (`state/compose.runtime.yaml`); defaults pool 5 / 5 apply only without it (build 1 had 8 + 4 and 3 + 2: corrected);
  - no proxy; no published host port (build 2; build 1 required a 127.0.0.1 port: corrected);
  - `DATABASE_URL`: the running containers' value (build 2);
  - `compose.local.yaml` only if support asks for an extra setting (build 2: not needed for the update).
- **`prod.conf`** (new): the production facts, no secrets.
- **`validate-release.sh` + `legalcheck.py`** (new): the reusable release check (PRODUCTION-ADAPTATION.md §4).
- **`tools/make_agreements_legal_bundle.sh`** (new, repository only): builds this package and refuses to unless the
  release check passes. Upstream deployment files go to `upstream/` under names nothing picks up by accident.
- Documents (new): PRODUCTION-ADAPTATION.md, UPDATE-AND-ROLLBACK.md (= START-HERE.md), MIGRATION-REVIEW.md, this file,
  VALIDATION-REPORT.md.

## 2. Application fix: dialogs no longer lose what was typed (Add user / invite a person, and every other dialog)

Cause: the shared dialog code (`apps/agreements/app.js`) closed every dialog when a click landed outside its box. A text
selection that started in a field and ended beside the dialog produced such a click, and so did a stray click on the
dimmed page. What was typed was lost. Escape and × closed without asking.

Fix (front end only; no API or database change), in the shared code so every dialog gets it:
- a click outside never closes a dialog that has fields; dialogs with nothing to fill in (help, preview) close only when
  the press also started outside;
- the fields' state is remembered when any dialog opens. ×, Close/Cancel and Escape ask "You have unsaved changes. Are
  you sure you want to discard them?" when something changed. Cancel keeps the dialog open with everything as typed; OK
  closes. Without changes they close at once. Escape is handled by the page, so the browser never closes a changed
  dialog on its own (also on a second Escape);
- after a user is saved (temporary sign-in details shown), closing asks nothing (`portal.js`);
- validation, saving and the protection against double submission are unchanged (a double click on Save created one
  user in the test);
- `reminders.js`: the Cancel button of "Stop reminders for a person" takes part in the same check.

The OCS front end (`source/apps/ocs/web/src/design/ui.tsx`) is **not part of this package** (it belongs to the separate
OCS system) and was not changed. The same fix would be needed there separately.

## 3. Release 5.4 itself (unchanged from the 5.4 ZIP of November 25)

Repeated emails fixed (an email handed to the mail server is never resent by itself; "Needs a look"); reminder rules,
company defaults, per-person and per-envelope switches, the do-not-remind list, the Reminder centre, the signer's stop
link, safety guards; migration 0015 (MIGRATION-REVIEW.md). The OCS integration feed and its contract are unchanged.

## 4. Modified files

Since the 5.4 ZIP you received (`97e2d02`):
```
M apps/agreements/app.js            shared dialog behaviour (section 2)
M apps/agreements/portal.js         user dialog: nothing to discard after a successful save
M apps/agreements/reminders.js      Cancel button joins the dialog check
A agreements.sh (package top)       production script (copy of deploy/agreements-legal/agreements.sh)
A deploy/agreements-legal/*         agreements.sh, compose.yaml, prod.conf, legalcheck.py, validate-release.sh, documents
                                    (build 2: all of these changed, plus OCS-TFSC-LINK.md; see section 0)
A tools/make_agreements_legal_bundle.sh   (repository only, not in the package)
moved in the package: deploy/agreements/{compose.yaml, agreements.sh, Caddyfile, README.md, backup-offsite.env.example}
      -> upstream/{compose.upstream.yaml, agreements.upstream.sh, Caddyfile.upstream, START-HERE.upstream.md, ...}
```
Since 5.3 as installed (`32267ca`), the application files changed by 5.4 are: `app.js`, `esign.js`, `esign.py`,
`esign_db.py`, `health.py`, `index.html`, `mailer.py`, `portal.js`, `portal.py`, `ui.css`, `worker.py`; new: `reminders.py`,
`reminders.js`, `migrations/versions/0015_reminders.py`.
