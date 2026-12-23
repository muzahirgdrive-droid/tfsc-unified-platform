# TFSC Agreements 5.6.0 (package 5.6.0-legal.4) on legal.24-7consultancy.cloud: update and rollback

For **this server only**: project `tfsc-agreements-legal`, web `legal-agreements`, worker `agreements-worker`, database
`tfsc` (superuser `crm`), Caddy managed separately on `alphabridge_edge`, no published host port. Do not use `upstream/`.

The update changes only `legal-agreements` and `agreements-worker` (and creates the network `tfsc-link` if it is
missing). It never touches PostgreSQL, backup, ClamAV, Caddy, the firewall, any volume, the production `.env`, existing
image tags, or old backups. No `down`, no prune, no database downgrade. Your users, clients, agreements, envelopes,
signatures and files stay exactly as they are: the database changes only gain new tables and one new empty column.

The new containers get **exactly** the environment the running ones have. The script copies every variable from the running web and worker
containers, plus the number of web processes, container names, limits, networks, aliases and mounts, into
`deploy/agreements-legal/state/compose.runtime.yaml`. That file is written on the server only (mode 600), is never
printed and is never part of a package. `DB_POOL_SIZE=5` and every other production value are therefore kept. Variables
production does not set stay unset. **Nothing needs to be edited by hand**, whichever version runs today:

| Runs today | Database revision | What the update does |
|---|---|---|
| 5.3 (`tfsc-agreements:20261117-32267ca`) | `0014_integration_feed` | applies 0015, 0016, 0017 |
| 5.4 (package 5.4.0-legal.2 installed) | `0015_reminders` | applies 0016, 0017 |
| 5.5 | `0016_document_facts` | applies 0017 |
| 5.6 (package 5.6.0-legal.1 installed) | `0017_team_corrections` | nothing (only the application image is rebuilt: authenticated backup copies from legal.2, and the CRM activity feed) |
| 5.6 (package 5.6.0-legal.2 installed) | `0017_team_corrections` | nothing (only the application image is rebuilt: the CRM activity feed from legal.3, section D.2, and the company reference prefixes, section C.1) |
| 5.6 (package 5.6.0-legal.3 installed) | `0017_team_corrections` | nothing (only the application image is rebuilt; this package adds the company reference prefixes, section C.1) |

Rollback target: the update tags the image that runs at that moment as
`tfsc-agreements:rollback-<date>-<first 12 characters of its ID>` (a tag is added; nothing is removed or retagged) and
records it in `deploy/agreements-legal/state/rollback-image`. Both the automatic step back and `agreements.sh rollback`
return to exactly that image. If that image is already `tfsc-agreements:rollback-20261125` (5.3), nothing is tagged.

## A. Before the update (read-only, about 10 minutes)

1. Optional but recommended: a snapshot of the VPS at your hosting provider.
2. Copy the ZIP to the server and unpack it **beside** the installation. Never unpack it into
   `/opt/tfsc-agreements-legal`, and never move or rename that folder (running containers may use folders inside it):
   ```
   sudo mkdir -p /opt/tfsc-agreements-legal-releases
   cd /opt/tfsc-agreements-legal-releases
   sudo unzip /root/TFSC-Agreements-Legal-5.6.0-legal.4-<date>-<commit>.zip
   cd TFSC-Agreements-Legal-5.6.0-legal.4-<date>-<commit>
   cat VERSION                                   # build 5.6.0-legal.4, and the commit
   ```
   An earlier release folder (for example 5.6.0-legal.3) can stay where it is; it is not used.
3. Check the package on the server:
   ```
   sudo deploy/agreements-legal/validate-release.sh
   ```
   It must end with `RELEASE CHECK PASSED`. It contacts nothing and changes nothing.
4. Run the preflight. It changes nothing; the only things it creates are temporary probe containers, removed again:
   ```
   sudo ./agreements.sh preflight
   ```
   It must end with `PREFLIGHT PASSED`. It shows:
   - Docker Compose (`5.6.0` on this server);
   - the five services running and their images; which image a rollback will return to (the one running now);
   - the 7 volumes and the networks;
   - PostgreSQL answering on database `tfsc` as `crm`, with the production settings, at revision `0014_integration_feed`
     or `0015_reminders` (both are fine);
   - that the backup container can make and check the encrypted copy, and that there is room for it and for the image;
   - the web version, asked **inside** its container;
   - the names (never the values) of the variables kept for web and worker;
   - the comparison: environment identical, same volumes, networks and aliases kept, **no published host port**
     (unchanged), same container names, memory limits and web processes, `DB_POOL_SIZE = 5` for web and worker;
   - OCS, read only: whether the OCS API is on `tfsc-link`;
   - reachability now: Caddy's network → `tfsc-agreements-legal:8000` must answer `200`, and the OCS feed on
     `tfsc-link` if it is already connected.

   If it says FAILED, nothing was changed: send the output to support. Do not edit the scripts.

## B. The update (10–20 minutes; the site keeps running until the switch, which takes seconds)

```
sudo ./agreements.sh update
```
Answer `y`. In order:
1. repeats the preflight; stops on any failure;
2. tags the image running now as the rollback target (see above) and records it in `state/rollback-image`;
3. writes `state/compose.runtime.yaml` from the running web and worker (mode 600);
4. creates `tfsc-link` only if it does not exist;
5. encrypted copy of database `tfsc` in the running **backup** container: `/backups/pre-update-<UTC>.dump.enc`
   (pg_dump custom format → AES-256-CBC, PBKDF2, the backup passphrase), **authenticated** with HMAC-SHA256
   (`/backups/pre-update-<UTC>.dump.enc.auth`, section F) and the authentication checked before every decryption.
   Verified by decrypting the whole copy into
   `pg_restore` (every block read, output discarded) and checking the table list for `alembic_version`, `users`,
   `clients`, `esign_envelopes`, `esign_recipients`, `esign_events`, `documents`. No readable copy is written. If this
   fails, nothing has changed;
6. builds **only** `tfsc-agreements:<date>-<commit>` (PostgreSQL is not built or pulled);
7. applies the missing migrations up to `0017_team_corrections` (one transaction) from the new image, in a one-off
   container with the web service's settings, while the current version keeps serving. If it fails, PostgreSQL undoes
   it and nothing is switched;
8. `docker compose up -d --no-deps --no-build legal-agreements agreements-worker`. No other service is touched;
9. checks, without any host port:
   - the web container is healthy **and** reports version 5.6.0 when asked inside the container;
   - Caddy's network reaches `tfsc-agreements-legal:8000`;
   - the OCS feed is still reachable on `tfsc-link` if it was before;
   - the worker's email and reminder heartbeats are newer than its start;
10. if any check fails (a start-up error is recognised after about 1 minute; otherwise up to 5 minutes for web and 7 for
    the worker): switches web and worker back to the rollback target automatically, with the same settings, and checks
    it the same way. The database keeps the new tables, which the previous version ignores. A log of the failed start
    goes to `state/`;
11. confirms PostgreSQL, backup and ClamAV are the same containers, never restarted.

Everything is logged in `deploy/agreements-legal/state/update-<UTC>.log` (no secret values).

## C. After the update

```
sudo ./agreements.sh status        # version 5.6.0, Caddy path, revision 0017_team_corrections, copies
```
Sign in at https://legal.24-7consultancy.cloud as Super Admin. What to look at:
- **Users**: each user has a **Team access to agreements** switch (off for every existing user until you switch it on:
  they keep seeing only their own work, as today). With it on they see every client, agreement and envelope, plus the
  rights you tick: Create agreements for any client; Send and follow up on any envelope; Read and answer client replies;
  Correct, resend or void anyone's envelope. The same switch is in Create user and Edit user, and **Team access for
  everyone** applies it to all Admins and Users at once.
- **Inbox**: client email replies, with Answer and Mark handled.
- **An envelope out for signature → Correct**: Edit the agreement (details and clause wording, with a red-line of every
  change), Replace, remove or add documents, Recipients and fields, Names, emails and access codes. Sending a
  correction voids the old signing links and asks for a new signature; the earlier version and every removed document
  are kept and can be downloaded.
- **Admin › Clause library**: your company wording for the standard clauses, with history, lock and "put back standard".

Keep the rollback image and the new image (no prune).

### C.1 Company reference numbers (new in package 5.6.0-legal.4)

Every **new** agreement and envelope now starts with its own company's initials instead of TFSC for everyone:

| Company | New agreement reference | New envelope reference |
|---|---|---|
| House of RCM, LLC | `HORM-` and 32 characters | `HORM-1A2B3C4D-5E6F` |
| 24-7 Consultancy LLC | `TFSC-` and 32 characters (as before) | `TFSC-1A2B3C4D-5E6F` |
| Scribe Align LLC | `SA-…` | `SA-…` |
| Extended Health Services Inc. | `EHS-…` | `EHS-…` |
| Quantum Medical Services | `QMS-…` | `QMS-…` |
| MedEquity Solutions, Inc. | `MS-…` | `MS-…` |
| 3E Medical Billing, LLC | `3EMB-…` | `3EMB-…` |
| Billing Nest, LLC | `BN-…` | `BN-…` |
| a company added later | its initials | its initials |

- **Nothing that exists changes.** Every agreement and envelope made before the update keeps exactly the reference it
  has: on its PDFs, in emails, certificates, the client records, the OCS feed and the CRM. No database change, no
  migration; the update does not touch a single record.
- **Admin › Company settings** shows each company's prefix ("References: new agreements and envelopes start with
  HORM-"). **Edit company details › Reference prefix** changes it (2 to 6 letters or digits, at least one letter, not
  used by another company). A change applies to agreements and envelopes made after it; it is in the activity log.
- An agreement downloaded in Word, changed and uploaded again is still recognised from its reference, old (`TFSC-`) or
  new (`HORM-`).
- The CRM shows new envelopes with their new reference (it stores references up to 40 characters; the longest new one
  is 20). It matches agreements to its records by client number (`CL-…`), phone and email, which do not change.
- Check after the update: generate a House of RCM agreement (or a test one); its reference starts with `HORM-`.
- If you ever roll back to legal.3 after making agreements with a new prefix: they stay intact and usable, but legal.3
  recognises uploaded signed copies only of `TFSC-` agreements, and its Trash "erase generated files" does not know the
  new prefixes. Use neither for those clients until you update forward again.

## D. OCS (Onboarding and Client Success)

Nothing changes for OCS. The integration feed, its address, its token and the shape of what it returns are the same as
in 5.4. From package 5.6.0-legal.4 a new agreement's `reference` in the feed starts with its company's prefix (for
example `HORM-…`); the feed's contract has always allowed any reference text (up to 120 characters), and references
already sent to OCS do not change. If OCS is already on `tfsc-link`, the update checks that it still reaches the feed before and after the switch.
If it is not yet, the separate change in `OCS-TFSC-LINK.md` still applies (it belongs to the OCS stack, not to this
update).

## D.2 TFSC CRM link (new in package 5.6.0-legal.3; unchanged in legal.4)

The TFSC CRM runs on a different server. It reads two things from this server and **never writes anything here**:

| What the CRM reads | Address | Since |
|---|---|---|
| signed clients and their agreements | `/api/integration/v1` (the same feed OCS reads) | 5.4 |
| envelope activity: prepared, sent, viewed, signed, declined, voided, expired | `/api/integration/crm/v1/envelopes` | this package |

The second address is the only new code: one new file, `apps/agreements/crm_activity.py`, and two lines in `portal.py`
that switch it on. It only reads. It has no database migration, no new table, no new column and no background job. It
answers only to a valid integration token, with the same checks as the OCS feed. Test envelopes, test clients and
templates are never listed, and an erased client is listed without any details. The OCS feed is byte for byte the same
as before, and OCS keeps its own token.

Connecting the CRM (once, after the update):
1. Sign in here as Super Admin. **Admin › Integrations**: type the name `CRM`, then **Create token**. Copy it; it is not shown
   again. Use a separate token for the CRM so it can be revoked without touching OCS.
2. In the CRM, sign in as Super Admin. **Admin › Connections › TFS Agreements**: address
   `https://legal.24-7consultancy.cloud`, paste the token, **Test**, then **Save** in **Preview** mode. Preview only
   shows what the CRM would match; nothing changes in either system. Switch to **Live** when the matches look right.
3. Revoking the `CRM` token here stops the link at once. The CRM then pauses the link and shows why; it does not retry
   with a refused token.

Optional, recommended: the integration feeds limit refused tokens to 30 per address in 15 minutes. Behind Caddy every
caller has Caddy's address, so anyone on the internet sending wrong tokens could briefly block the CRM too (OCS is not
affected when it reads over `tfsc-link`, not through Caddy). To prevent that, allow `/api/integration/*` through Caddy only
from the CRM server's public IP address. In the Caddy site block for `legal.24-7consultancy.cloud`, before the
`reverse_proxy` line:
```
@integration_not_crm {
    path /api/integration/*
    not remote_ip <CRM server public IP>
}
respond @integration_not_crm 404
```
Reload Caddy the way you always do. This is a change to Caddy, which this package never touches; skip it if unsure.
**Only if OCS reads over `tfsc-link`** (the preflight says so). If OCS still reads the feed through the public address,
put the OCS server's public IP on the same line too (`not remote_ip <CRM IP> <OCS IP>`), or OCS would be cut off.

## E. Rollback

```
cd /opt/tfsc-agreements-legal-releases/TFSC-Agreements-Legal-5.6.0-legal.4-<date>-<commit>
sudo ./agreements.sh rollback
```
- It returns to the image recorded in `state/rollback-image` (the one that ran before the update) and checks it still
  has the recorded image ID.
- It takes the settings from the running containers (or from `state/compose.runtime.yaml` if they are not running).
- It switches **only** `legal-agreements` and `agreements-worker`, and checks them as in B.9.
- It runs no migration and no downgrade. It does not touch PostgreSQL, backup, ClamAV, Caddy, volumes, files, contracts
  or signatures. The 5.6 image is kept.
- The previous version runs on the 0017 database. Its log says "Database revision 0017_team_corrections is newer than
  this release; starting without migrating".
- Data written while 5.6 ran stays. The previous version ignores the new tables (team access settings, reply status,
  clause wording, kept copies of corrected agreements). Corrections already sent stay sent.

To go forward again later: `sudo ./agreements.sh update` from the same folder (the copy and build are repeated; the
migration is already done; the rollback target stays the same).

## F. Restoring the pre-update copy (last resort; the owner decides)

This replaces database `tfsc` with the copy: **everything after the copy is lost**. Only with the application stopped
and only if support asks for it. Run the commands from the release folder (it holds `deploy/agreements-legal/backup-auth.sh`).

Every copy made by package 5.6.0-legal.2 or later has a second file beside it, `<copy>.dump.enc.auth`: an
HMAC-SHA256 over the encrypted copy and its metadata (file name, size, database, time), with a key derived from the
backup passphrase by PBKDF2-HMAC-SHA256 (random 128-bit salt, 600000 iterations). It proves the copy and its metadata
were written by someone holding this server's backup passphrase and have not been changed since. **Authentication is checked before anything is decrypted
or restored.** The passphrase and the keys never appear in a command line or in any output.

### F.1 Authenticated copy (`.auth` file present): the normal procedure

```
cd /opt/tfsc-agreements-legal-releases/TFSC-Agreements-Legal-5.6.0-legal.4-<date>-<commit>
P=tfsc-agreements-legal
W=$(docker ps -q --filter label=com.docker.compose.project=$P --filter label=com.docker.compose.service=legal-agreements)
K=$(docker ps -q --filter label=com.docker.compose.project=$P --filter label=com.docker.compose.service=agreements-worker)
B=$(docker ps -q --filter label=com.docker.compose.project=$P --filter label=com.docker.compose.service=backup)
docker exec $B ls -l /backups/                     # choose pre-update-YYYYMMDDTHHMMSSZ.dump.enc (and its .auth)
F=/backups/pre-update-YYYYMMDDTHHMMSSZ.dump.enc
AUTH="docker exec -i -e PASS_ENV=PGBACKREST_REPO1_CIPHER_PASS -e SOCK=/var/run/postgresql -e DBU=crm $B sh -s --"
# 1. authenticate (reads only; decrypts nothing). It must print "authenticated: ..." and exit 0.
$AUTH verify $F tfsc < deploy/agreements-legal/backup-auth.sh && echo AUTHENTICATED
# 2. only after AUTHENTICATED: stop the application, then restore. "restore" authenticates the copy again and only
#    then decrypts into pg_restore; on any authentication failure nothing is decrypted and nothing is restored.
docker stop $W $K
$AUTH restore $F tfsc < deploy/agreements-legal/backup-auth.sh
```
then `sudo ./agreements.sh rollback` (the copy is at the revision the previous version had). Never run an Alembic
downgrade.

If step 1 prints `AUTHENTICATION FAILED`, **do not restore that copy**: the copy or its `.auth` file was changed or
damaged, or the passphrase in the backup container is not the one used when it was made. Keep both files (never delete
them) and contact support. Choose another authenticated copy if there is one.

### F.2 Legacy copy (no `.auth` file): copies made by earlier packages

**WARNING: such a copy is UNAUTHENTICATED.** AES-256-CBC encryption hides its content but cannot prove it was not
changed; only the decryption padding and pg_restore's own checks would notice damage. Use it only when no
authenticated copy will do, and only on support's advice. `backup-auth.sh` refuses it (exit status 2, "UNAUTHENTICATED")
rather than guessing. The procedure is unchanged from earlier releases:
```
docker stop $W $K
docker exec $B sh -c 'set -o pipefail; openssl enc -d -aes-256-cbc -pbkdf2 -pass env:PGBACKREST_REPO1_CIPHER_PASS -in /backups/pre-update-YYYYMMDDTHHMMSSZ.dump.enc | pg_restore -h /var/run/postgresql -U crm -d tfsc --clean --if-exists'
```
then `sudo ./agreements.sh rollback`. Existing copies are never changed, signed afterwards or removed by this package.

## G. If something does not start

Nothing is deleted by any step. Collect `sudo ./agreements.sh status`, `sudo ./agreements.sh logs`, the files in
`deploy/agreements-legal/state/` (except `compose.runtime.yaml`, which holds secrets), and send them to support.
