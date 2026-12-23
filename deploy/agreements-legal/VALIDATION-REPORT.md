# Validation report: package 5.6.0-legal.4 (TFSC Agreements 5.6.0) for legal.24-7consultancy.cloud

## 000. Package 5.6.0-legal.4: each company's own reference numbers (sandbox; nothing was run on your VPS)

What changed from 5.6.0-legal.3 is listed in CHANGELOG-LEGAL.md; how prefixes work is in UPDATE-AND-ROLLBACK.md C.1.
In short: new agreements and envelopes start with their company's initials (House of RCM `HORM-`, Scribe Align `SA-`,
Extended Health Services `EHS-`, Quantum Medical Services `QMS-`, MedEquity Solutions `MS-`, 3E Medical Billing `3EMB-`,
Billing Nest `BN-`; 24-7 Consultancy keeps `TFSC-`). Every existing reference stays exactly as it is. No migration.

Rehearsed on the simulated production of section 1, first brought to **legal.3 exactly as delivered** (the ZIP
`TFSC-Agreements-Legal-5.6.0-legal.3-2026-12-15-c1c9a49.zip`, installed with its own `agreements.sh update`), so it
matches your server today. Made-up data only: Scribe Align and House of RCM clients, signed, sent and draft envelopes,
a House of RCM agreement and envelope made under legal.3 (old-style references), one OCS token, one CRM token.
Docker Compose v5.6.0, PostgreSQL, backup and ClamAV containers as in production, a separate Caddy in front passing the
production host name, the OCS container on `tfsc-link`.

| # | Test | Result |
|---|---|---|
| 1 | Release check in the package | RELEASE CHECK PASSED, 30 passed, 0 warnings |
| 2 | Preflight | PREFLIGHT PASSED; environment of both containers identical (23 and 28 variables, values compared, not shown); no host ports; OCS container on `tfsc-link`; Caddy network answers 200 |
| 3 | Update legal.3 to legal.4 | exit 0 in 24 s; database `0017_team_corrections` to `0017_team_corrections` (nothing applied); authenticated pre-update copy made; the legal.3 image kept as the rollback target |
| 4 | Infrastructure | PostgreSQL, backup and ClamAV: same containers, same start time, not restarted; 7 volumes unchanged; 0 images removed; no volume, network or image deleted (Docker event log) |
| 5 | Existing data | users, clients, agreements, documents, past agreements, client files, envelopes, recipients, signatures, fields, events, audit, `/contracts` and `/data`: identical; 342 rows and files compared, none changed outside runtime bookkeeping |
| 6 | Existing references | all 5 agreement references (`TFSC-…`) and all 5 envelope references unchanged; the legal.3 House of RCM envelope still `A3E961B7-E0FE`, its agreement still `TFSC-E82B…` |
| 7 | OCS, same token | OCS checker 43 passed, 0 failed straight after the update; the OCS container reads `/meta` over `tfsc-link` (200); after a `HORM-` agreement was signed: 47 passed, 0 failed, and OCS receives `HORM-7A27…` as the agreement reference (OCS accepts any reference up to 120 characters) |
| 8 | CRM, same token | the CRM activity feed answered exactly as before the update (references, statuses, people, times); new envelopes listed as `HORM-…` and `SA-…` with their company |
| 9 | The CRM's own code | CRM 1.5.0's `agreements_link` (unchanged, from your CRM package, own migrations on a throwaway database, Preview mode) tested the connection and synced: 3 clients and 8 envelopes stored, old and new references side by side (it stores up to 40 characters; the longest new reference is 20); a second run found nothing new |
| 10 | New House of RCM agreement | `HORM-<32 characters>` on the agreement, printed on the PDF and in the file name; its envelope `HORM-XXXXXXXX-XXXX`; signed to completion; margin line `Envelope ID: HORM-…` |
| 11 | Uploads | a signed copy of the legal.3 agreement (`TFSC-…`) uploaded after the update is recognised as that agreement; the same for `SA-` and `TFSC-` in the tests |
| 12 | Company settings | every company shows its prefix; a Super Admin can change it (2 to 6 letters or digits with at least one letter; not used by another company; PREVIEW, TEST and CL refused); the change is audited and affects only new references |
| 13 | Rollback to legal.3 | exit 0; legal.3 image back; PostgreSQL, backup and ClamAV untouched; `HORM-` agreements and envelopes open and work on legal.3; OCS checker 47 passed; CRM feed 200 |
| 14 | Forward again | exit 0 in 22 s from the same folder; rollback target still the legal.3 image; nothing removed through the whole sequence |
| 15 | Application tests | 377 passed, 0 failed (includes 6 new tests for the prefixes and 2 for the legal.3 CRM activity feed); `ruff`: all checks passed; `node --check` on the changed scripts |

**If you ever roll back to legal.3 after making `HORM-` (or other non-`TFSC-`) agreements:** they stay intact and
usable, but legal.3 only recognises uploaded signed copies of `TFSC-` agreements, and legal.3's "erase generated files"
in Trash does not know the new prefixes, so use neither for those clients until you update forward again.

**Only your VPS can confirm:** that the update runs the same there (`./agreements.sh preflight`, then `update --yes`),
that a new House of RCM agreement shows `HORM-`, and that OCS and the CRM keep reading (their status pages).

---

# Validation report: package 5.6.0-legal.3 (TFSC Agreements 5.6.0) for legal.24-7consultancy.cloud

## 00. Package 5.6.0-legal.3: read-only agreement activity for the TFSC CRM (sandbox; nothing was run on your VPS)

Only `crm_activity.py` (new) and two lines in `portal.py` differ from 5.6.0-legal.2 in the application (CHANGELOG-LEGAL.md).
Rehearsed with Docker: PostgreSQL 16, the database migrated by the application itself to `0017_team_corrections`, made-up
clients and envelopes (sent, viewed, completed, voided, draft, a practice envelope, a practice client, an erased client),
one integration token, and Caddy in front passing the production host name, as on the server. The legal.2 and legal.3
images were built from the two packages with the same Dockerfile, except that this sandbox had to fetch the Python base
image from Google's Docker Hub mirror and the Debian packages over HTTPS (its network allows nothing else). Your server
builds with the package's own Dockerfile, unchanged.

| # | Test | Result |
|---|---|---|
| 1 | Same database, legal.2 then legal.3 | started without any migration; revision stays `0017_team_corrections` |
| 2 | OCS feed unchanged | `/meta`, `/changes`, `/catalog` and `/clients/{ref}` answered by legal.3 are identical to legal.2 (only the `generated_at` clock differs) |
| 3 | Nothing written | a full data dump (every table except tokens, throttle, sessions and audit) and the schema dump are identical before and after every call to the new routes, and again after the CRM synced from it; audit rows: 0 |
| 4 | What is listed | the 5 real envelopes; the practice envelope and the practice client's envelope never; "delivered" for an envelope opened by its signer; the erased client with no number, name, phone, email or people |
| 5 | What is never sent | message, private notes, close reason, access codes, IP addresses, user agents, signatures and documents: absent from the answers |
| 6 | Paging | one envelope per page from the start: all 5 once each, in order of change, none repeated; reading on from the last position returns nothing new |
| 7 | Refusals | no token 401, wrong token 401, unknown route 404, bad `since`/`after`/`limit` 400, POST 405, wrong host name (not through the domain) 403, through Caddy with the domain 200 |
| 8 | Refused-token limit | shared with the OCS feed: after 30 refused tokens from one address both feeds answer 429 for that address (as in 5.3 to 5.6.0-legal.2); see UPDATE-AND-ROLLBACK.md D.2 |
| 9 | The CRM against this container | CRM 1.5.0 (its test build) read both feeds through Caddy: Preview matched 3 follow-ups and changed nothing; Live marked Agreement sent and Agreement viewed and made one sign-up waiting for verification from the signed Services agreement; a second run changed nothing |
| 10 | Rollback | legal.2 started again on the same database: OCS feed 200, the new routes 404 |
| 11 | Checks | `validate-release.sh`: RELEASE CHECK PASSED, 30 passed, 0 warnings (ShellCheck run) |

---

# Validation report: package 5.6.0-legal.2 (TFSC Agreements 5.6.0) for legal.24-7consultancy.cloud

## 0. Package 5.6.0-legal.2: authenticated pre-update copies (sandbox; nothing was run on your VPS)

Only the backup authentication changed from 5.6.0-legal.1 (CHANGELOG-LEGAL.md). Tested on the simulated production of
sections 1–3, in its real backup container (`tfsc-postgres:20261110-c803dc9`: Alpine, OpenSSL 3.5, busybox sh, xxd),
with the package ZIP itself:

| # | Test | Result |
|---|---|---|
| 1 | HMAC correctness | a record written by `backup-auth.sh` equals PBKDF2-HMAC-SHA256 + HMAC-SHA256 recomputed independently with Python's `hashlib`/`hmac` |
| 2 | Preflight | new checks pass (`xxd`; openssl with `-saltlen`); PREFLIGHT PASSED |
| 3 | `agreements.sh predump` / `update` | the copy is written, authenticated (`.auth`, 303 bytes), authenticated again before the full pg_restore read and before the table list; update to 5.6.0 completed |
| 4 | A valid copy passes | `verify` exit 0, with and without the database name; another database name is refused (the database is authenticated) |
| 5 | Encrypted copy modified | one byte in the middle, the first byte (openssl header), one byte appended, the last block removed, another real copy put in its place: all **AUTHENTICATION FAILED**, in `verify`, `check`, `list` and `restore` |
| 6 | Record modified | created time, database, size, salt, iteration count (raised; lowered below 600000), encryption line, file name, last HMAC digit, copy and record renamed together: all refused |
| 7 | Record missing or malformed | missing: exit 2 "UNAUTHENTICATED" (also in `restore`); empty, random bytes, HMAC line missing, extra line, Windows line endings, final newline missing, double space, upper-case HMAC, unknown format version, record is a directory, copy missing: all refused |
| 8 | Wrong passphrase | refused, nothing decrypted |
| 9 | **No decryption or restore after a failure** | every openssl and pg_restore call was logged by a wrapper: after each of the 34 refusals in this table (33 tampered, missing, malformed or legacy cases and the wrong passphrase) there was no `openssl enc -d` and no `pg_restore` call. A `restore` of a tampered copy left the database exactly as it was (a change made after the copy was still there) |
| 10 | Secrets | while verify, check and list ran, every process command line in the backup container and on the host was sampled, and every openssl/pg_restore argument logged: neither the passphrase nor the derived key appeared there, in any output or in the predump log. openssl only ever gets `-pass env:PGBACKREST_REPO1_CIPHER_PASS` |
| 11 | Restore F.1 exactly as written | step 1 printed AUTHENTICATED; step 2 restored database `tfsc` (the change made after the copy was undone; users, clients, envelopes and documents as in the copy) |
| 12 | Update stops on failure | a sandbox-sabotaged helper changed the copy after authenticating it: the update stopped with "failed authentication", no build, no migration, no switch, same web container, image and database revision |
| 13 | Legacy copies | the two copies made by 5.6.0-legal.1 (no `.auth`): refused by the tool with the UNAUTHENTICATED warning (exit 2); the legacy procedure F.2 decrypted one completely into pg_restore; both copies byte for byte unchanged and not given an `.auth` afterwards |
| 14 | Checks | `validate-release.sh` on the package: RELEASE CHECK PASSED (`sh -n backup-auth.sh`, ShellCheck on agreements.sh and validate-release.sh, backup-auth.sh present); ShellCheck (busybox dialect) on `backup-auth.sh`: no warnings |

Known limit: `verify` and the decryption that follows read the copy twice from `/backups` (root and the backup
container only can write there). Authentication proves the copy as read during `verify`.

Sections 1–6 below are the rehearsals of 5.6.0-legal.1. The application in 5.6.0-legal.2 is identical.

---


**Nothing here was run on your VPS.** Every result below comes from a sandbox: Linux, Docker Engine, Docker Compose
**v5.6.0** (the official release binary), Chromium. The sandbox contains a simulated production built from the facts you
gave (the same simulation used for package 5.4.0-legal.2). A sandbox result is evidence, not production validation.
Section 4 lists what only your VPS can confirm.

## 1. The simulated production (sandbox)

- Project `tfsc-agreements-legal`; `legal-agreements` and `agreements-worker`; web with **no published host port**, on
  `alphabridge_edge` with alias `tfsc-agreements-legal` behind a separate Caddy container.
- PostgreSQL 16 (`tfsc-postgres:16`), database `tfsc`, no `crm` database, user `crm`, production settings; backup and
  ClamAV containers; the 7 volumes with the production names; `DB_POOL_SIZE=5` on web and worker.
- A simulated OCS API reading `http://tfsc-agreements-legal:8000/api/integration/v1` with a token.
- Fictional data: a Super Admin, a mailbox, two clients, a completed envelope (BAA and Services Agreement, fee option B
  chosen, signatures), a BAA envelope **out for signature** with its signing link already emailed, a contact, a client
  file, a past agreement, an OCS token.

Only `PROD_DIR` and the two image IDs in `prod.conf` were set to the sandbox's values (the sandbox's 5.3 build has a
different ID than yours). Nothing else in the package was changed.

## 2. Rehearsal 1: production on 5.4 (package 5.4.0-legal.2 installed), then 5.6

| # | Step | Result |
|---|---|---|
| 1 | 5.3 at `0014` with data; the earlier package 5.4.0-legal.2 installed exactly as delivered | 5.4.0 running, `0014 → 0015`; OCS checker 39 passed, 0 failed |
| 2 | **A 5.6 build that cannot start** (sandbox-made fault), `agreements.sh update` | the running 5.4 image was kept as `tfsc-agreements:rollback-20261204-41a3a5fd6d5a` by itself (no `prod.conf` edit); migrations `0015 → 0017` applied; the start-up error was recognised; **back on 5.4 automatically**; 5.4 runs on `0017` ("newer than this release; starting without migrating"); every business row and file identical |
| 3 | The 5.6 package: `validate-release.sh` | RELEASE CHECK PASSED (30 passed, 0 failed) |
| 4 | `agreements.sh preflight` | PREFLIGHT PASSED: revision accepted, environment identical (23 web / 28 worker variables, values compared not shown), no host port, `DB_POOL_SIZE` 5 → 5, Caddy path 200 |
| 5 | `agreements.sh update` | **24 s**; encrypted copy verified (53 tables with data); web 5.6.0 healthy, Caddy path, OCS network, worker heartbeats |
| 6 | New containers | environment identical, `DB_POOL_SIZE` 5 → 5, `DB_POOL_OVERFLOW` still unset, no host port, 2 web processes, same networks and mounts |
| 7 | PostgreSQL, backup, ClamAV, volumes, images | same containers, same start times, no restart; 7 volumes unchanged; **no image removed or untagged**; only web, worker, the one-off migration container and short-lived probes created; no volume or network created or removed |
| 8 | **Existing data** | users, clients, contracts, documents, past agreements, client files, envelopes, recipients, signatures, fields, events, audit log, every file in `/contracts` and `/data`: **identical** (row by row hashes); no user has team access after the update |
| 9 | OCS | feed checker with the token from before: 39 passed, 0 failed; the signing link emailed before the update still opened |
| 10 | 5.6 features | a new Admin with team access (existing users unchanged); clause library listed; **correction** of the envelope out for signature (new address, one BAA clause reworded) in 3.6 s: the old link answered 404, a new email arrived, signed with the new link, envelope completed; the earlier version kept and downloadable; OCS checker still 39/0 |
| 11 | `agreements.sh rollback` | back on exactly the 5.4 image (same ID) with the original environment; 5.4 lists both envelopes, including the corrected one; OCS checker 43 passed, 0 failed |
| 12 | `agreements.sh update` again from the same folder | 23 s, 5.6.0 healthy; rollback target unchanged (5.4); PostgreSQL, backup, ClamAV and volumes untouched through the whole sequence; OCS checker 43/0 |

## 3. Rehearsal 2: production still on 5.3 (5.4 never installed), then 5.6, OCS connected

| # | Step | Result |
|---|---|---|
| 1 | 5.3 at `0014` with data | OCS checker 39 passed, 0 failed |
| 2 | release check, preflight, update | passed; preflight: the rollback image `tfsc-agreements:rollback-20261125` is exactly the running image; update **19.5 s**, migrations **`0014 → 0017`** in one go |
| 3 | Infrastructure | PostgreSQL, backup, ClamAV same containers, no restart; volumes unchanged |
| 4 | **Existing data** | every business table and file **identical**; rows changed outside runtime bookkeeping: **0 of 145** |
| 5 | OCS | checker 39/0 on 5.6; then the separate OCS change (OCS-TFSC-LINK.md): the OCS container reads the 5.6 feed over `tfsc-link` with its token (200) |
| 6 | Correction, rollback to 5.3, forward again | correction and re-signing as above; rollback to 5.3 on `0017`: OCS still reads the feed (200), 5.3 lists both envelopes; update again: 5.6.0 healthy, OCS 200, checker 43/0 |

(In the sandbox the same 5.6 tag was built in both rehearsals, so the second build replaced the first one's tag. On your
server each release has its own tag; nothing is removed.)

## 4. Application tests and checks (sandbox)

- Full test suite: **371 passed** (278 subtests), including 10 new 5.6 tests (team access and its limits, user
  settings, inbox, clause library, wording correction with full data preservation, re-signing after a signature with a
  witness, refusal during a CRM review, locked clauses, documents correction, a real LibreOffice correction).
- `ruff check .`: passed. `node --check` on every script: passed.
- The OCS contract (`packages/integration-contract/agreements-v1/released`): unchanged, byte for byte.
- Screens checked in Chromium with fictional data (desktop and phone): no console errors; a person without the
  correct right sees no Correct menu.

## 5. Only your VPS can confirm (in this order)

1. `sudo deploy/agreements-legal/validate-release.sh`: `RELEASE CHECK PASSED`.
2. `sudo ./agreements.sh preflight`: `PREFLIGHT PASSED`. In particular: database `tfsc` as `crm` at revision
   `0014_integration_feed` or `0015_reminders`; environments identical; no host port; `DB_POOL_SIZE = 5`; Caddy → 200.
3. The build on the VPS needs Debian and PyPI over HTTPS and at least 5 GB free (the preflight checks the space).
4. After the update: https://legal.24-7consultancy.cloud answers as 5.6.0 (`./agreements.sh status`), and OCS still
   shows your clients.

## 6. Remaining manual actions

| Action | Who / where | When |
|---|---|---|
| Unpack beside `/opt/tfsc-agreements-legal`; `validate-release.sh`; `agreements.sh preflight` | you, on the VPS | before the update |
| `sudo ./agreements.sh update` (answer `y`) | you, on the VPS | when the preflight passes |
| Switch team access on for the people who should have it (Admin › Users) | you, in the app | after the update |
| Keep the rollback image and the new image; do not prune | you | always |
