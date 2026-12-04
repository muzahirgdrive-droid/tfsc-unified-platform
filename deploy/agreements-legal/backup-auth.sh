# backup-auth.sh - authentication of the encrypted pre-update copies (encrypt-then-MAC, HMAC-SHA256).
#
# Runs INSIDE the running backup container, read from standard input (nothing is copied into the container):
#   docker exec -i -e PASS_ENV=PGBACKREST_REPO1_CIPHER_PASS <backup container> sh -s -- MODE FILE [DATABASE] < backup-auth.sh
#
#   sign FILE DATABASE   write FILE.auth for a finished encrypted copy (refuses to overwrite one)
#   verify FILE [DB]     check FILE.auth and FILE; decrypts nothing
#   check FILE DB        verify, then decrypt into pg_restore reading every block (output discarded)
#   list FILE DB         verify, then print pg_restore's table of contents
#   restore FILE DB      verify, then decrypt into pg_restore --clean --if-exists on database DB (DESTRUCTIVE; needs
#                        -e SOCK=/var/run/postgresql -e DBU=crm). Nothing is decrypted or restored unless verify passes.
# Exit status: 0 authenticated (and the mode's work succeeded); 1 authentication failed or the work failed;
#              2 FILE has no FILE.auth (a legacy, unauthenticated copy: see UPDATE-AND-ROLLBACK.md, F.2).
#
# The copy itself is unchanged: AES-256-CBC, key from the backup passphrase with PBKDF2 (openssl enc defaults).
# FILE.auth holds the metadata and an HMAC-SHA256 over that metadata and every byte of FILE. The HMAC key is derived
# from the same passphrase with PBKDF2-HMAC-SHA256, a random 128-bit salt of its own and 600000 iterations, so it is
# independent of the encryption key. The passphrase is read by openssl from the environment (-pass env:NAME), the
# derived key only ever lives in shell variables and pipes (printf is a shell builtin); neither appears in any
# command line, log or output. Only busybox/coreutils sh, openssl (3.2 or later), xxd, sha256sum, wc, pg_restore.

main() {
  set -eu
  set -o pipefail
  umask 077
  FORMAT='TFSC-BACKUP-AUTH 1'
  ENCRYPTION='encryption aes-256-cbc pbkdf2 openssl-enc'
  ITER=600000; MIN_ITER=600000; MAX_ITER=10000000
  NL='
'
  case "${PASS_ENV:-}" in ''|*[!A-Za-z0-9_]*) fail "PASS_ENV must name the variable holding the backup passphrase";; esac
  eval "[ -n \"\${$PASS_ENV:-}\" ]" || fail "the backup passphrase ($PASS_ENV) is not set in this container"
  mode=${1:-}; file=${2:-}; db=${3:-}
  [ -n "$file" ] || fail "usage: sh -s -- sign|verify|check|list|restore FILE [DATABASE]"
  case "$mode" in
    sign) [ -n "$db" ] || fail "sign needs the database name"; sign "$file" "$db";;
    verify) verify "$file" "$db";;
    check) need_db; verify "$file" "$db"; decrypt "$file" | pg_restore -f /dev/null;;
    list) need_db; verify "$file" "$db"; set +o pipefail; decrypt "$file" 2>/dev/null | pg_restore --list;;
    restore) need_db; case "${SOCK:-}${DBU:-}" in '') fail "restore needs -e SOCK=... -e DBU=...";; esac
             verify "$file" "$db"; note "restoring into database $db (pg_restore --clean --if-exists)"
             decrypt "$file" | pg_restore -h "$SOCK" -U "$DBU" -d "$db" --clean --if-exists;;
    *) fail "unknown mode '$mode' (sign, verify, check, list, restore)";;
  esac
}

note() { printf '%s\n' "$*" >&2; }
fail() { printf 'AUTHENTICATION FAILED: %s\n' "$*" >&2; exit 1; }
need_db() { [ -n "$db" ] || fail "this mode needs the database name"; }
is_hex() { case "$1" in ''|*[!0-9a-f]*) return 1;; esac; [ ${#1} -eq "$2" ]; }
is_num() { case "$1" in ''|0*|*[!0-9]*) return 1;; esac; [ ${#1} -le 15 ]; }
is_name() { case "$1" in ''|*[!A-Za-z0-9._-]*) return 1;; esac; }

derive() {   # derive SALT ITER: KEY = PBKDF2-HMAC-SHA256(passphrase, SALT, ITER), 32 bytes, hex; IPAD/OPAD for HMAC
  local_out=$(openssl enc -aes-256-cbc -pbkdf2 -md sha256 -iter "$2" -saltlen 16 -S "$1" -pass "env:$PASS_ENV" -P 2>/dev/null) \
    || fail "the authentication key could not be derived (openssl 3.2 or later is needed)"
  got_salt=${local_out#*salt=}; got_salt=${got_salt%%[!0-9A-Fa-f]*}
  KEY=${local_out#*key=}; KEY=${KEY%%[!0-9A-Fa-f]*}; local_out=''
  [ "$(printf '%s' "$got_salt" | tr 'A-F' 'a-f')" = "$1" ] || fail "openssl did not use the full 128-bit salt"
  [ ${#KEY} -eq 64 ] || fail "the authentication key could not be derived"
  rest=$KEY; IPAD=''; OPAD=''; i=0
  while [ $i -lt 64 ]; do     # HMAC (RFC 2104): the 32-byte key padded to SHA-256's 64-byte block
    if [ -n "$rest" ]; then b=${rest%"${rest#??}"}; rest=${rest#??}; else b=00; fi
    IPAD=$IPAD$(printf '%02x' $((0x$b ^ 0x36))); OPAD=$OPAD$(printf '%02x' $((0x$b ^ 0x5c)))
    i=$((i + 1))
  done
  KEY=''; rest=''; b=''
}

hmac() {   # hmac FILE HEADER: HMAC-SHA256(key, HEADER || every byte of FILE), lowercase hex
  inner=$( { printf '%s' "$IPAD" | xxd -r -p; printf '%s' "$2"; cat -- "$1"; } | sha256sum ) || fail "$1 could not be read"
  inner=${inner%% *}
  outer=$( { printf '%s%s' "$OPAD" "$inner" | xxd -r -p; } | sha256sum ) || fail "the HMAC could not be computed"
  printf '%s' "${outer%% *}"
}

header() {   # header NAME SIZE DB CREATED ITER SALT: the authenticated metadata, exactly as stored
  printf '%s' "$FORMAT${NL}file $1${NL}size $2${NL}database $3${NL}created $4${NL}$ENCRYPTION${NL}kdf pbkdf2-hmac-sha256 $5 $6${NL}"
}

size_of() { s=$(wc -c < "$1") || fail "$1 could not be read"; s=${s##* }; printf '%s' "$s"; }

sign() {
  f=$1; d=$2; a=$1.auth; name=${1##*/}
  [ -f "$f" ] || fail "the copy $f does not exist"
  [ ! -e "$a" ] && [ ! -e "$a.part" ] || fail "$a already exists; it is never overwritten"
  is_name "$name" || fail "unexpected file name $name"
  case "$d" in ''|*[!A-Za-z0-9_]*) fail "unexpected database name";; esac
  salt=$(openssl rand -hex 16); is_hex "$salt" 32 || fail "no random salt"
  size=$(size_of "$f"); created=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  derive "$salt" "$ITER"
  h=$(header "$name" "$size" "$d" "$created" "$ITER" "$salt"; printf x); h=${h%x}
  mac=$(hmac "$f" "$h")
  is_hex "$mac" 64 || fail "the HMAC could not be computed"
  printf '%smac hmac-sha256 %s\n' "$h" "$mac" > "$a.part"
  mv "$a.part" "$a"
  IPAD=''; OPAD=''
  verify "$f" "$d"
}

verify() {
  f=$1; want_db=${2:-}; a=$1.auth; name=${1##*/}
  [ -f "$f" ] || fail "the copy $f does not exist"
  if [ ! -e "$a" ]; then
    note "UNAUTHENTICATED: $name has no authentication record ($name.auth). It is a legacy copy made before"
    note "authentication was added: its integrity cannot be proven. Nothing was decrypted. Use it only through the"
    note "legacy procedure (UPDATE-AND-ROLLBACK.md, F.2), and only when no authenticated copy will do."
    exit 2
  fi
  [ -f "$a" ] || fail "$a is not a regular file"
  n=0; f_name=''; f_size=''; f_db=''; f_created=''; f_iter=''; f_salt=''; f_mac=''
  while IFS= read -r line || [ -n "$line" ]; do
    n=$((n + 1))
    case "$n" in
      1) [ "$line" = "$FORMAT" ] || fail "malformed authentication record (format line)";;
      2) f_name=${line#file }; [ "file $f_name" = "$line" ] && is_name "$f_name" || fail "malformed authentication record (file)";;
      3) f_size=${line#size }; [ "size $f_size" = "$line" ] && { is_num "$f_size" || [ "$f_size" = 0 ]; } || fail "malformed authentication record (size)";;
      4) f_db=${line#database }; [ "database $f_db" = "$line" ] || fail "malformed authentication record (database)"
         case "$f_db" in ''|*[!A-Za-z0-9_]*) fail "malformed authentication record (database)";; esac;;
      5) f_created=${line#created }
         case "$line" in "created "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z) ;;
           *) fail "malformed authentication record (created)";; esac;;
      6) [ "$line" = "$ENCRYPTION" ] || fail "malformed authentication record (encryption)";;
      7) rest=${line#kdf pbkdf2-hmac-sha256 }; [ "kdf pbkdf2-hmac-sha256 $rest" = "$line" ] || fail "malformed authentication record (kdf)"
         f_iter=${rest%% *}; f_salt=${rest#* }
         is_num "$f_iter" && [ "$f_iter" -ge "$MIN_ITER" ] && [ "$f_iter" -le "$MAX_ITER" ] || fail "malformed authentication record (iterations)"
         is_hex "$f_salt" 32 || fail "malformed authentication record (salt)";;
      8) f_mac=${line#mac hmac-sha256 }; [ "mac hmac-sha256 $f_mac" = "$line" ] && is_hex "$f_mac" 64 || fail "malformed authentication record (mac)";;
      *) fail "malformed authentication record (unexpected extra lines)";;
    esac
  done < "$a"
  [ "$n" -eq 8 ] || fail "malformed authentication record ($n lines, 8 expected)"
  h=$(header "$f_name" "$f_size" "$f_db" "$f_created" "$f_iter" "$f_salt"; printf x); h=${h%x}
  canon=$(printf '%smac hmac-sha256 %s\n' "$h" "$f_mac" | sha256sum); stored=$(sha256sum < "$a")
  [ "${canon%% *}" = "${stored%% *}" ] || fail "malformed authentication record (not in its exact form)"
  [ "$f_name" = "$name" ] || fail "the record is for $f_name, not $name"
  [ -z "$want_db" ] || [ "$f_db" = "$want_db" ] || fail "the copy is of database $f_db, not $want_db"
  [ "$(size_of "$f")" = "$f_size" ] || fail "$name has $(size_of "$f") bytes, the record says $f_size"
  derive "$f_salt" "$f_iter"
  mac=$(hmac "$f" "$h"); IPAD=''; OPAD=''
  [ "$mac" = "$f_mac" ] || fail "$name or its record was changed, or the passphrase differs (HMAC mismatch). Nothing was decrypted."
  note "authenticated: $name, $f_size bytes, database $f_db, made $f_created (HMAC-SHA256; key by PBKDF2-HMAC-SHA256, $f_iter iterations)"
}

decrypt() { openssl enc -d -aes-256-cbc -pbkdf2 -pass "env:$PASS_ENV" -in "$1"; }

main "$@" </dev/null
