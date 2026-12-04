"""Company compliance mailboxes: settings, outgoing mail (transactional outbox + SMTP) and incoming mail (IMAP).

Every email is written to `mail_outbox` in the same transaction as the change that causes it, then sent by the worker,
so a rolled-back change sends nothing and a crash never loses a queued email. Each company sends through its own
mailbox (for example compliance@scribealign.com on Google Workspace): with an app password, or with a Google service
account that has domain-wide delegation (XOAUTH2). Replies from clients and bounce notices are read back from that
mailbox's inbox over IMAP (read-only; nothing is marked, moved or deleted) and attached to the envelope.

Incoming email is data. Nothing in a message is ever treated as an instruction.
"""
from __future__ import annotations

import base64
import datetime as dt
import email
import email.policy
import functools
import hashlib
import html
import imaplib
import io
import ipaddress
import json
import logging
import os
import re
import smtplib
import socket
import ssl
import struct
import threading
import time
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, getaddresses, parseaddr
from pathlib import Path

from sqlalchemy import or_, select, update

import database as db
import secretbox
from entities import ENTITIES, get_entity
from esign_db import envelopes, inbound, inbound_files, mailboxes, outbox, recipients

log = logging.getLogger('tfsc.mail')
EMAIL_RE = re.compile(r'[^\s@<>"\',;]+@[^\s@<>"\',;]+\.[A-Za-z0-9-]{2,}')
OUR_ID = re.compile(r'<(tfsc\.([0-9a-f]{32})\.[0-9a-z]{6,})@[^>\s]+>')
GOOGLE = {'smtp_host': 'smtp.gmail.com', 'smtp_port': 587, 'smtp_security': 'starttls', 'imap_host': 'imap.gmail.com', 'imap_port': 993, 'imap_security': 'ssl'}
NOTIFY_EVENTS = ('viewed', 'signed', 'completed', 'declined', 'bounced', 'replied', 'voided', 'expired', 'auth_failed', 'reassigned')
DEFAULT_NOTIFY = list(NOTIFY_EVENTS)
DEFAULT_ADDRESSES = {'SCRIBE ALIGN LLC': 'compliance@scribealign.com', 'EXTENDED HEALTH SERVICES INC.': 'compliance@extendedhealthservices.us',
                     '24-7 CONSULTANCY LLC': 'compliance@24-7consultancyllc.com'}
MAX_ATTEMPTS = 10
SMTP_TIMEOUT = float(os.getenv('TFSC_SMTP_TIMEOUT', '20'))
# Google Workspace allows 2,000 messages per mailbox per day; stopping a little earlier keeps the mailbox out of trouble.
DAILY_CAP = int(os.getenv('TFSC_MAIL_DAILY_CAP', '1800'))
LANE_BATCH = 25               # emails per mailbox per pass, over one connection
ATTACHMENT_LIMIT = 18_000_000


class MailboxNotReady(Exception):
    pass


class ScannerUnavailable(Exception):
    """The virus scanner cannot be reached: nothing that needs scanning is read or dropped until it is back."""


def valid_email(value: str) -> str:
    value = (value or '').strip()
    if len(value) > 200 or not EMAIL_RE.fullmatch(value):
        raise ValueError(f'"{value[:60]}" is not a valid email address.')
    return value


def origin() -> str:
    return os.getenv('TFSC_ORIGIN', 'http://127.0.0.1:8765').rstrip('/')


# ------------------------------------------------------------------ mailbox settings
def defaults(entity_name: str) -> dict:
    entity = get_entity(entity_name)
    address = DEFAULT_ADDRESSES.get(entity_name, '')
    return dict(entity=entity_name, address=address, display_name=entity['display'], mode='off', auth='password', login=address,
                secret=None, sa_key=None, imap_enabled=True, signer_email='', notify=DEFAULT_NOTIFY, imap_uidvalidity=None, imap_last_uid=None,
                imap_last_poll=None, imap_error=None, imap_lease=None, smtp_error=None, last_test={}, updated=0.0, updated_by=None,
                paused_until=None, pause_kind=None, pause_reason=None, pause_count=0, sent_day=None, sent_count=0, **GOOGLE)


def load(c, entity_name: str) -> dict:
    row = c.execute(select(mailboxes).where(mailboxes.c.entity == entity_name)).mappings().first()
    return dict(row) if row else defaults(entity_name)


def public(box: dict, full: bool) -> dict:
    """What the settings screen may show. Secrets never leave the server."""
    out = {k: box[k] for k in ('entity', 'address', 'display_name', 'mode', 'imap_enabled', 'imap_last_poll', 'imap_error', 'smtp_error', 'last_test', 'updated')}
    out['index'] = list(ENTITIES).index(box['entity'])
    out['short'] = get_entity(box['entity'])['short']
    out['ready'] = ready(box)
    paused = bool(box.get('paused_until') and box['paused_until'] > time.time())
    out['paused'] = {'until': box['paused_until'], 'kind': box.get('pause_kind') or '', 'reason': box.get('pause_reason') or ''} if paused else None
    if full:
        out.update({k: box[k] for k in ('auth', 'login', 'smtp_host', 'smtp_port', 'smtp_security', 'imap_host', 'imap_port', 'imap_security', 'signer_email', 'notify')})
        out['has_secret'] = bool(box.get('secret'))
        out['has_sa_key'] = bool(box.get('sa_key'))
        out['sa_client_email'] = ''
        if box.get('sa_key'):
            try:
                out['sa_client_email'] = json.loads(secretbox.open_(box['sa_key'], 'sa:' + box['entity'])).get('client_email', '')
            except ValueError:
                out['sa_client_email'] = '(stored key cannot be read; upload it again)'
        out['relay_available'] = bool(os.getenv('SMTP_HOST'))
        out['secrets_available'] = secretbox.available()
    return out


def ready(box: dict) -> bool:
    if box['mode'] == 'relay':
        return bool(os.getenv('SMTP_HOST')) and bool(box['address'])
    if box['mode'] == 'mailbox':
        return bool(box['address']) and bool(box['secret'] if box['auth'] == 'password' else box['sa_key'])
    return False


def _plain_host_allowed(host: str) -> bool:
    """Unencrypted connections only to servers on this machine or a private network (test servers)."""
    if host in ('localhost',) or '.' not in host:
        return True
    try:
        address = ipaddress.ip_address(host)
        return address.is_loopback or address.is_private
    except ValueError:
        return False


def refuse_internal_host(host: str) -> None:
    """A hosted installation connects only to mail servers on the internet, never to machines of its own private network
    (set TFSC_MAIL_PRIVATE_HOSTS=true for a test mail server beside the application)."""
    if db.LOCAL or os.getenv('TFSC_MAIL_PRIVATE_HOSTS', 'false') == 'true':
        return
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except OSError:
        return          # does not resolve: the connection itself will report it
    for raw in found:
        address = ipaddress.ip_address(raw.split('%')[0])
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved or address.is_multicast or address.is_unspecified:
            raise ValueError('Enter the public mail server of the mailbox provider (for Google: smtp.gmail.com and imap.gmail.com).')


def save(c, actor: dict, entity_name: str, payload: dict) -> dict:
    get_entity(entity_name)
    box = load(c, entity_name)
    text = lambda key, limit: str(payload.get(key, box[key]) or '').strip()[:limit]  # noqa: E731
    box['mode'] = payload.get('mode', box['mode'])
    if box['mode'] not in ('mailbox', 'relay', 'off'):
        raise ValueError('Choose how this company sends email.')
    previous = dict(box)
    box['address'] = valid_email(text('address', 200)) if text('address', 200) else ''
    box['display_name'] = text('display_name', 150) or get_entity(entity_name)['display']
    if re.search(r'[\r\n<>"]', box['display_name']):
        raise ValueError('The sender name cannot contain line breaks, quotes or angle brackets.')
    box['auth'] = payload.get('auth', box['auth'])
    if box['auth'] not in ('password', 'google_sa'):
        raise ValueError('Choose app password or Google service account.')
    # The sign-in name follows the address unless it was set to something else on purpose.
    login = str(payload.get('login') or '').strip()[:200]
    box['login'] = box['address'] if not login or (login == previous['login'] and previous['login'] == previous['address']) else login
    for key in ('smtp_host', 'imap_host'):
        box[key] = text(key, 200)
        if box[key] and not re.fullmatch(r'[A-Za-z0-9.-]{1,200}', box[key]):
            raise ValueError('Enter a valid server name.')
    for key in ('smtp_port', 'imap_port'):
        try:
            box[key] = int(payload.get(key, box[key]))
        except (TypeError, ValueError):
            raise ValueError('Enter a valid port number.') from None
        if not 1 <= box[key] <= 65535:
            raise ValueError('Enter a valid port number.')
    box['smtp_security'] = payload.get('smtp_security', box['smtp_security'])
    box['imap_security'] = payload.get('imap_security', box['imap_security'])
    if box['smtp_security'] not in ('starttls', 'ssl', 'none') or box['imap_security'] not in ('ssl', 'starttls', 'none'):
        raise ValueError('Choose the connection security.')
    for key, security in (('smtp_host', 'smtp_security'), ('imap_host', 'imap_security')):
        if box[security] == 'none' and box[key] and not _plain_host_allowed(box[key]):
            raise ValueError('Unencrypted connections are allowed only to a test server on this machine or private network.')
    box['imap_enabled'] = bool(payload.get('imap_enabled', box['imap_enabled']))
    signer = text('signer_email', 200)
    box['signer_email'] = valid_email(signer) if signer else ''
    notify = payload.get('notify', box['notify'])
    if not isinstance(notify, list) or any(x not in NOTIFY_EVENTS for x in notify):
        raise ValueError('Choose valid notification events.')
    box['notify'] = list(dict.fromkeys(notify))
    if payload.get('secret'):
        secret = str(payload['secret']).replace(' ', '') if box['smtp_host'].endswith('gmail.com') else str(payload['secret'])
        if len(secret) > 500:
            raise ValueError('The password is too long.')
        box['secret'] = secretbox.seal(secret, 'smtp:' + entity_name)
    if payload.get('sa_key'):
        key = _validate_sa(payload['sa_key'])
        box['sa_key'] = secretbox.seal(json.dumps(key), 'sa:' + entity_name)
    if payload.get('clear_secret'):
        box['secret'] = None
    if box['mode'] == 'mailbox':
        if not box['address'] or not box['smtp_host']:
            raise ValueError('Enter the mailbox address and its SMTP server.')
        if box['auth'] == 'password' and not box['secret']:
            raise ValueError('Enter the app password for this mailbox.')
        if box['auth'] == 'google_sa' and not box['sa_key']:
            raise ValueError('Upload the Google service account key (JSON).')
    if box['mode'] == 'relay' and not box['address']:
        raise ValueError('Enter the address that receives replies.')
    if box['address'] != previous['address'] or box['login'] != previous['login'] or not box['imap_enabled'] or box['mode'] != previous['mode']:
        box['imap_uidvalidity'] = box['imap_last_uid'] = box['imap_last_poll'] = None
    for key in ('smtp_host', 'imap_host'):
        if box['mode'] == 'mailbox' and box[key]:
            refuse_internal_host(box[key])
    box.update(updated=time.time(), updated_by=actor['id'], smtp_error=None, imap_error=None, paused_until=None, pause_kind=None, pause_reason=None, pause_count=0)
    values = {k: v for k, v in box.items() if k in mailboxes.c}
    if c.execute(select(mailboxes.c.entity).where(mailboxes.c.entity == entity_name)).first():
        c.execute(update(mailboxes).where(mailboxes.c.entity == entity_name).values(**values))
    else:
        c.execute(mailboxes.insert().values(**values))
    db.log(c, actor, 'mailbox.updated', detail={'entity': entity_name, 'mode': box['mode'], 'address': box['address'],
                                                 'credentials_changed': bool(payload.get('secret') or payload.get('sa_key'))})
    return box


def _validate_sa(raw) -> dict:
    try:
        key = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        raise ValueError('The service account key is not valid JSON.') from None
    if not isinstance(key, dict) or key.get('type') != 'service_account' or not key.get('client_email') or 'PRIVATE KEY' not in str(key.get('private_key', '')):
        raise ValueError('Upload the JSON key of a Google service account.')
    if key.get('token_uri', 'https://oauth2.googleapis.com/token') != 'https://oauth2.googleapis.com/token':
        raise ValueError('The service account key must use Google\'s token endpoint.')
    return {k: key[k] for k in ('type', 'client_email', 'private_key', 'private_key_id', 'client_id') if k in key}


# ------------------------------------------------------------------ Google service account (XOAUTH2)
_tokens: dict[tuple[str, str], tuple[str, float]] = {}
_token_lock = threading.Lock()


def google_token(sa: dict, user: str) -> str:
    """Access token for `user` via domain-wide delegation (JWT bearer grant, scope https://mail.google.com/)."""
    import httpx
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    cache_key = (sa['client_email'], user)
    with _token_lock:
        token = _tokens.get(cache_key)
        if token and token[1] > time.time() + 120:
            return token[0]
    now = int(time.time())
    b64 = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b'=')  # noqa: E731
    header = {'alg': 'RS256', 'typ': 'JWT'}
    if sa.get('private_key_id'):
        header['kid'] = sa['private_key_id']
    claims = {'iss': sa['client_email'], 'sub': user, 'scope': 'https://mail.google.com/', 'aud': 'https://oauth2.googleapis.com/token', 'iat': now, 'exp': now + 3600}
    signing_input = b64(json.dumps(header, separators=(',', ':')).encode()) + b'.' + b64(json.dumps(claims, separators=(',', ':')).encode())
    key = serialization.load_pem_private_key(sa['private_key'].encode(), password=None)
    assertion = signing_input + b'.' + b64(key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256()))
    response = httpx.post('https://oauth2.googleapis.com/token', timeout=20,
                          data={'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer', 'assertion': assertion.decode()})
    if response.status_code != 200:
        detail = response.json().get('error_description', '') if response.headers.get('content-type', '').startswith('application/json') else ''
        raise MailboxNotReady(f'Google refused the service account sign-in ({response.status_code}). {detail} '
                              'Check domain-wide delegation for scope https://mail.google.com/ in the Google Admin console.')
    data = response.json()
    with _token_lock:
        _tokens[cache_key] = (data['access_token'], time.time() + int(data.get('expires_in', 3600)))
    return data['access_token']


def _xoauth2(user: str, token: str) -> str:
    return f'user={user}\x01auth=Bearer {token}\x01\x01'


# ------------------------------------------------------------------ sending
def transport(c, entity_name: str) -> dict:
    box = load(c, entity_name)
    if box['mode'] == 'off' or not ready(box):
        raise MailboxNotReady(f"The {get_entity(entity_name)['short']} mailbox is not connected. A Super Admin can connect it under Company mailboxes.")
    return box


def _context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    bundle = os.getenv('TFSC_MAIL_CA_BUNDLE')
    if bundle:
        context.load_verify_locations(bundle)
    return context


def _smtp_session(box: dict):
    if box['mode'] == 'relay':
        host, port = os.getenv('SMTP_HOST', ''), int(os.getenv('SMTP_PORT', '587'))
        security = 'ssl' if os.getenv('SMTP_SSL', 'false') == 'true' else 'starttls' if os.getenv('SMTP_STARTTLS', 'false') == 'true' else 'none'
        user, password = os.getenv('SMTP_USER', ''), os.getenv('SMTP_PASSWORD', '')
        auth = 'password' if os.getenv('SMTP_AUTH', 'false') == 'true' and user else 'none'
    else:
        host, port, security = box['smtp_host'], box['smtp_port'], box['smtp_security']
        user, auth = box['login'] or box['address'], box['auth']
        password = secretbox.open_(box['secret'], 'smtp:' + box['entity']) if auth == 'password' else ''
    if box['mode'] != 'relay':
        refuse_internal_host(host)
    if security == 'ssl':
        smtp = smtplib.SMTP_SSL(host, port, timeout=SMTP_TIMEOUT, context=_context())
    else:
        smtp = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT)
        if security == 'starttls':
            smtp.starttls(context=_context())
    try:
        smtp.ehlo()
        if auth == 'password':
            smtp.login(user, password)
        elif auth == 'google_sa':
            sa = json.loads(secretbox.open_(box['sa_key'], 'sa:' + box['entity']))
            token = google_token(sa, user)
            smtp.auth('XOAUTH2', lambda challenge=None: _xoauth2(user, token), initial_response_ok=True)
    except Exception:
        smtp.close()
        raise
    return smtp


def sender_addresses(box: dict) -> tuple[str, str]:
    """(From, Reply-To). Relay mode cannot send as the company domain (SPF/DMARC), so it uses the platform sender."""
    if box['mode'] == 'relay':
        return formataddr((box['display_name'], os.getenv('SMTP_FROM', 'no-reply@localhost'))), box['address']
    return formataddr((box['display_name'], box['address'])), box['address']


def build_message(box: dict, row: dict, attachments: list[tuple[str, bytes]]) -> EmailMessage:
    msg = EmailMessage(policy=email.policy.SMTP)
    sender, reply_to = sender_addresses(box)
    msg['From'] = sender
    msg['Reply-To'] = reply_to
    msg['To'] = ', '.join(row['to_addrs'])
    if row['cc_addrs']:
        msg['Cc'] = ', '.join(row['cc_addrs'])
    msg['Subject'] = re.sub(r'[\r\n]+', ' ', row['subject'])[:300]
    msg['Message-ID'] = row['message_id']
    msg['Date'] = format_datetime(dt.datetime.now(dt.UTC))
    msg['Auto-Submitted'] = 'auto-generated'
    msg['X-TFSC-Mail'] = row['id']
    if row.get('envelope_ref'):
        msg['X-TFSC-Envelope'] = row['envelope_ref']
    msg.set_content(row['text'])
    msg.add_alternative(row['html'], subtype='html')
    if 'cid:' in row['html'] and box.get('entity') in ENTITIES:
        html_part = msg.get_payload()[-1]
        for cid, image in inline_images(box['entity']):
            if f'cid:{cid}' in row['html']:
                html_part.add_related(image, maintype='image', subtype='png', cid=f'<{cid}>', disposition='inline', filename=cid.split('@')[0] + '.png')
    for name, body in attachments:
        msg.add_attachment(body, maintype='application', subtype='pdf', filename=name)
    return msg


def _tracked_data(smtp, msg, on_handover=None):
    """smtplib's DATA step, recording how far it got (release 5.4).

    Once the whole message, with its closing ".", has been sent, the mail server may deliver it even if its "250 OK" never
    arrives (a slow server, a dropped connection). From that moment the email must never be sent again by itself: doing
    that is what sent signers the same email over and over. `_tfsc_stage` tells the caller which side of that line a
    failure happened on; `on_handover` stores the moment in the database first, so a crash right after is safe too."""
    smtp.putcmd('data')
    code, repl = smtp.getreply()
    if code != 354:
        raise smtplib.SMTPDataError(code, repl)
    if isinstance(msg, str):
        msg = smtplib._fix_eols(msg).encode('ascii')
    q = smtplib._quote_periods(msg)
    if q[-2:] != smtplib.bCRLF:
        q = q + smtplib.bCRLF
    q = q + b'.' + smtplib.bCRLF
    if on_handover:
        on_handover()
    smtp._tfsc_stage = 'uploading'
    smtp.send(q)
    smtp._tfsc_stage = 'handed'
    return smtp.getreply()


def handover_timeout(size: int) -> float:
    """How long to wait for the server's answers on one message: longer for large ones (signed copies with PDFs), whose
    final "250 OK" can take a while because the provider scans the attachments first."""
    return min(300.0, SMTP_TIMEOUT + 15.0 * size / 1_000_000)


def _send_over(smtp, msg: EmailMessage, rcpts: list[str], on_handover=None) -> dict:
    """Send on an open connection. Returns the addresses the server refused (when at least one was accepted)."""
    smtp._tfsc_stage = None
    smtp.data = lambda body: _tracked_data(smtp, body, on_handover)
    try:
        size = len(msg.as_bytes())
    except Exception:  # noqa: BLE001  (sizing is only for the timeout)
        size = 0
    sock = getattr(smtp, 'sock', None)
    if sock is not None:
        sock.settimeout(handover_timeout(size))
    refused = smtp.send_message(msg, to_addrs=rcpts)
    if refused and len(refused) == len(rcpts):
        raise smtplib.SMTPRecipientsRefused(refused)
    return refused or {}


def deliver(box: dict, msg: EmailMessage, rcpts: list[str]) -> None:
    smtp = _smtp_session(box)
    try:
        _send_over(smtp, msg, rcpts)
    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001
            smtp.close()


def message_id(box_address: str, outbox_id: str) -> str:
    domain = (box_address.rsplit('@', 1)[-1] if box_address else '') or re.sub(r':\d+$', '', origin().split('//', 1)[-1]) or 'localhost'
    return f'<tfsc.{outbox_id}.{base64.b32encode(os.urandom(5)).decode().lower()}@{domain}>'


TEST_PREFIX = '[TEST] '
TEST_NOTICE = 'This is a practice run (a TEST envelope). It is not a real agreement and is not legally binding.'


def mark_test(subject: str, text: str, html_body: str) -> tuple[str, str, str]:
    """Emails about a test envelope say so: "[TEST]" first in the subject and a practice-run notice above the message."""
    if not subject.startswith(TEST_PREFIX):
        subject = TEST_PREFIX + subject
    if TEST_NOTICE not in (text or ''):
        text = TEST_NOTICE + '\n\n' + (text or '')
    if html_body and TEST_NOTICE not in html_body:
        banner = ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#FFF4DB;"><tr>'
                  '<td align="center" style="padding:10px 16px;border-bottom:2px solid #F0B441;font-family:\'Segoe UI\',Roboto,Helvetica,Arial,sans-serif;'
                  'font-size:13px;line-height:19px;color:#7A4B00;"><strong style="letter-spacing:.8px;">TEST ENVELOPE</strong>&nbsp;&middot;&nbsp;'
                  f'{html.escape(TEST_NOTICE)}</td></tr></table>')
        html_body, found = re.subn(r'(<body\b[^>]*>)', lambda m: m.group(1) + banner, html_body, count=1)
        if not found:
            html_body = banner + html_body
    return subject, text, html_body


def enqueue(c, entity_name: str, kind: str, to: list[str], subject: str, text: str, html_body: str, *, envelope_id=None, recipient_id=None,
            cc=(), bcc=(), attachments=()) -> str:
    """Queue an email in the caller's transaction. Addresses are de-duplicated (To wins over Cc wins over Bcc)."""
    to = list(dict.fromkeys(a.strip() for a in to if a and a.strip()))
    seen = {a.casefold() for a in to}
    cc_list = [a for a in dict.fromkeys(cc) if a and a.casefold() not in seen]
    seen |= {a.casefold() for a in cc_list}
    bcc_list = [a for a in dict.fromkeys(bcc) if a and a.casefold() not in seen]
    if not to:
        to, bcc_list = bcc_list[:1], bcc_list[1:]
    if not to:
        return ''
    if envelope_id and c.execute(select(envelopes.c.test).where(envelopes.c.id == envelope_id)).scalar():
        subject, text, html_body = mark_test(subject, text, html_body)
    box = load(c, entity_name)
    oid = db.uid()
    now = time.time()
    c.execute(outbox.insert().values(id=oid, entity=entity_name, envelope_id=envelope_id, recipient_id=recipient_id, kind=kind, to_addrs=to, cc_addrs=cc_list,
                                     bcc_addrs=bcc_list, subject=subject[:300], text=text, html=html_body, attachments=list(attachments),
                                     message_id=message_id(box['address'], oid), state='queued', attempts=0, next_attempt=now, created=now))
    wake.set()
    return oid


def _reply_text(exc: Exception) -> str:
    raw = getattr(exc, 'smtp_error', b'')
    return (raw.decode(errors='replace') if isinstance(raw, bytes) else str(raw or ''))[:300]


def _quota(exc: Exception) -> bool:
    """The mail server says "not now": a daily or hourly sending limit, or too many connections. The mailbox waits; no email is lost."""
    if not isinstance(exc, smtplib.SMTPResponseException) or isinstance(exc, smtplib.SMTPAuthenticationError):
        return False
    text = _reply_text(exc).lower()
    if 'size' in text or 'too large' in text or 'too big' in text:
        return False            # this one message is too large: waiting does not help
    if exc.smtp_code in (421, 450, 451, 452):
        return True
    return bool(re.search(r'5\.4\.5|4\.7\.\d|\brate\b|rate.?limit|sending limit|quota|too many|try again later|temporarily (deferred|blocked)|throttl', text))


def _auth_problem(exc: Exception) -> bool:
    return isinstance(exc, smtplib.SMTPAuthenticationError) or (isinstance(exc, MailboxNotReady) and 'sign-in' in str(exc))


def _connection_problem(exc: Exception) -> bool:
    """The mail server could not be reached or dropped the connection (as opposed to answering with a refusal)."""
    if isinstance(exc, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, smtplib.SMTPHeloError)):
        return True
    if isinstance(exc, smtplib.SMTPException):
        return False
    return isinstance(exc, OSError)        # timeouts, refused connections, unknown server names, TLS failures


def _permanent(exc: Exception) -> bool:
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return all(code >= 500 for code, _ in exc.recipients.values())
    if isinstance(exc, smtplib.SMTPResponseException):
        return exc.smtp_code >= 500 and not isinstance(exc, smtplib.SMTPAuthenticationError) and not _quota(exc)
    return False


def _describe(exc: Exception) -> str:
    """What went wrong, in words a person can act on. The technical detail goes to the server log, not to the screen."""
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return 'The mail server rejected the sign-in. Check the app password (Google: 16-character app password with 2-Step Verification on).'
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return 'The mail server refused the recipient: ' + '; '.join(f'{k} ({v[0]} {v[1].decode(errors="replace")[:120]})' for k, v in exc.recipients.items())
    if _quota(exc):
        text = _reply_text(exc)
        if re.search(r'5\.4\.5|daily', text, re.I):
            return 'The mailbox reached its daily sending limit. Sending resumes automatically; nothing is lost.'
        return 'The mail server asked to slow down. Sending resumes automatically; nothing is lost.'
    if isinstance(exc, smtplib.SMTPResponseException):
        return f'The mail server refused the message ({exc.smtp_code}): {_reply_text(exc)}'
    if isinstance(exc, imaplib.IMAP4.error):
        detail = str(exc)
        detail = detail[2:-1] if detail.startswith(("b'", 'b"')) else detail
        return 'The mail server refused the request: ' + detail[:300]
    if isinstance(exc, ScannerUnavailable):
        return str(exc)
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return 'The mail server did not respond in time.'
    if isinstance(exc, ConnectionRefusedError):
        return 'The mail server refused the connection. Check the server name and port.'
    if isinstance(exc, socket.gaierror):
        return 'The mail server name could not be found. Check the server name.'
    if isinstance(exc, ssl.SSLError):
        return 'A secure connection to the mail server could not be made. Check the port and the connection security.'
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return 'The mail server closed the connection.'
    if isinstance(exc, (MailboxNotReady, ValueError)):
        return str(exc)[:500] or exc.__class__.__name__
    if isinstance(exc, (OSError, smtplib.SMTPException)):
        return 'The mail server could not be reached.'
    return 'An unexpected problem stopped this (details are in the server log).'


def attachment_bytes(c, refs: list[dict]) -> list[tuple[str, bytes]]:
    from esign_db import documents
    out = []
    for ref in refs:
        if ref['kind'] == 'final':
            row = c.execute(select(documents.c.name, documents.c.final_pdf).where(documents.c.id == ref['id'])).first()
            if row and row[1]:
                out.append((ref.get('name') or row[0], bytes(row[1])))
        elif ref['kind'] == 'certificate':
            row = c.execute(select(envelopes.c.ref, envelopes.c.certificate).where(envelopes.c.id == ref['id'])).first()
            if row and row[1]:
                out.append((f'Certificate of Completion {row[0]}.pdf', bytes(row[1])))
    return out


def dispatch_once(limit: int = LANE_BATCH) -> int:
    """Send due emails. Returns how many were handled.

    Each company mailbox is a lane of its own: one connection per lane per pass, lanes side by side. A mailbox that is
    paused (sign-in refused, sending limit reached, server unreachable) keeps its queue untouched and never holds up the
    others. An email is only ever given up on for a reason that concerns that email itself (the address does not exist,
    the message was refused), never because the mailbox had a bad hour.
    """
    now = time.time()
    with db.engine.begin() as c:
        # an email whose sending was cut off (a restart) goes back in line; that try counts. One that had already been handed to
        # the mail server may have been delivered: it is never sent again by itself, a person decides (Reminder centre).
        c.execute(update(outbox).where(outbox.c.state == 'sending', outbox.c.lease_until < now, outbox.c.handed_at.isnot(None))
                  .values(state='uncertain', attempts=outbox.c.attempts + 1, lease_until=None,
                          last_error='Sending was interrupted after the email was handed to the mail server; it may have been delivered.'))
        c.execute(update(outbox).where(outbox.c.state == 'sending', outbox.c.lease_until < now).values(state='queued', attempts=outbox.c.attempts + 1))
        paused = {r[0] for r in c.execute(select(mailboxes.c.entity).where(mailboxes.c.paused_until > now))}
        due = [r[0] for r in c.execute(select(outbox.c.entity).where(outbox.c.state == 'queued', outbox.c.next_attempt <= now).distinct())]
        lanes = {}
        for entity in due:
            if entity in paused:
                continue
            q = select(outbox).where(outbox.c.state == 'queued', outbox.c.next_attempt <= now, outbox.c.entity == entity).order_by(outbox.c.next_attempt, outbox.c.created).limit(limit)
            if db.engine.dialect.name == 'postgresql':
                q = q.with_for_update(skip_locked=True)
            rows = [dict(r) for r in c.execute(q).mappings()]
            if rows:
                c.execute(update(outbox).where(outbox.c.id.in_([r['id'] for r in rows])).values(state='sending', lease_until=now + 600))
                lanes[entity] = rows
    if len(lanes) == 1:
        for entity, rows in lanes.items():
            _send_lane(entity, rows)
    elif lanes:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(6, len(lanes)), thread_name_prefix='tfsc-mail') as pool:
            for future in [pool.submit(_send_lane, entity, rows) for entity, rows in lanes.items()]:
                try:
                    future.result()
                except Exception:  # noqa: BLE001  (one lane never stops the others)
                    log.exception('a mail lane failed')
    return sum(len(rows) for rows in lanes.values())


PAUSES = {'auth': 1800, 'quota': 600, 'daily': 3600, 'connect': 120}


def _release(c, rows: list[dict], reason: str) -> None:
    """Back in the queue, without counting a try: the mailbox was the problem, not these emails."""
    ids = [r['id'] for r in rows]
    if not ids:
        return
    c.execute(update(outbox).where(outbox.c.id.in_(ids), outbox.c.state == 'sending').values(state='queued', lease_until=None, last_error=reason[:2000]))
    waiting = [r['recipient_id'] for r in rows if r['recipient_id']]
    if waiting:      # the envelope shows "not delivered yet" with the reason, from the first failed try
        c.execute(update(recipients).where(recipients.c.id.in_(waiting), recipients.c.delivery == 'pending').values(delivery_error=reason[:1000]))


def _pause(entity: str, kind: str, reason: str, rows: list[dict]) -> None:
    now = time.time()
    with db.engine.begin() as c:
        count = (c.execute(select(mailboxes.c.pause_count).where(mailboxes.c.entity == entity)).scalar() or 0) + 1
        if kind == 'connect':
            seconds = min(1800, PAUSES['connect'] * 2 ** min(count - 1, 4))      # 2, 4, 8, 16, 30 minutes
        elif kind == 'cap':
            tomorrow = dt.datetime.now(dt.UTC).replace(hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(days=1)
            seconds = max(60, tomorrow.timestamp() - now)
        else:
            seconds = PAUSES[kind]
        c.execute(update(mailboxes).where(mailboxes.c.entity == entity).values(paused_until=now + seconds, pause_kind=kind, pause_reason=reason[:1000],
                                                                                 pause_count=count, smtp_error=reason[:1000]))
        _release(c, rows, reason)
    log.warning('sending for %s is paused for %d minutes (%s): %s', entity, round(seconds / 60), kind, reason)


def _send_lane(entity: str, rows: list[dict]) -> None:
    today = dt.datetime.now(dt.UTC).strftime('%Y-%m-%d')
    try:
        with db.engine.connect() as c:
            box = transport(c, entity)
    except Exception as exc:  # noqa: BLE001  (mailbox not connected: each email is retried later and reported after the last try)
        for r in rows:
            _failed(r, exc, mailbox_error=False)
        return
    already = (box.get('sent_count') or 0) if box.get('sent_day') == today else 0
    if DAILY_CAP and box['mode'] == 'mailbox' and already >= DAILY_CAP:
        _pause(entity, 'cap', f'This mailbox sent {already} emails today, the daily limit set for it. Sending resumes tomorrow; nothing is lost.', rows)
        return
    try:
        smtp = _smtp_session(box)
    except Exception as exc:  # noqa: BLE001
        if not (_auth_problem(exc) or _quota(exc) or _connection_problem(exc) or isinstance(exc, (smtplib.SMTPException, OSError))):
            log.exception('mail lane for %s could not start', entity)
        _pause(entity, 'auth' if _auth_problem(exc) else 'quota' if _quota(exc) else 'connect', _describe(exc), rows)
        return
    sent = 0
    try:
        for i, r in enumerate(rows):
            if r['attempts'] >= MAX_ATTEMPTS:
                _failed(r, RuntimeError('Sending was interrupted too many times.'), final=True)
                continue
            if DAILY_CAP and box['mode'] == 'mailbox' and already + sent >= DAILY_CAP:
                _pause(entity, 'cap', f'This mailbox sent {already + sent} emails today, the daily limit set for it. Sending resumes tomorrow; nothing is lost.', rows[i:])
                break
            try:
                with db.engine.connect() as c:
                    files = attachment_bytes(c, r['attachments'])
                    ref = c.execute(select(envelopes.c.ref).where(envelopes.c.id == r['envelope_id'])).scalar() if r['envelope_id'] else None
                msg = build_message(box, dict(r, envelope_ref=ref), files)
                refused = _send_over(smtp, msg, r['to_addrs'] + r['cc_addrs'] + r['bcc_addrs'], on_handover=lambda rid=r['id']: _mark_handed(rid))
            except Exception as exc:  # noqa: BLE001
                stage = getattr(smtp, '_tfsc_stage', None)
                if stage == 'handed' and not isinstance(exc, smtplib.SMTPResponseException):
                    # the server has the whole message but never confirmed it: probably delivered, so never resent by itself
                    _uncertain(r, exc)
                    sent += 1
                    if rows[i + 1:]:          # the connection is gone: the rest wait for the next pass, not counted
                        _pause(entity, 'connect', _describe(exc), rows[i + 1:])
                    break
                if stage in (None, 'uploading') or isinstance(exc, smtplib.SMTPResponseException):
                    _clear_handed(r['id'])      # the closing "." never reached the server, or the server answered "not accepted"
                if _quota(exc):
                    daily = bool(re.search(r'5\.4\.5|daily', _reply_text(exc), re.I))
                    _pause(entity, 'daily' if daily else 'quota', _describe(exc), rows[i:])
                    break
                if _auth_problem(exc):
                    _pause(entity, 'auth', _describe(exc), rows[i:])
                    break
                if _connection_problem(exc) or isinstance(exc, (socket.timeout, TimeoutError)):
                    _pause(entity, 'connect', _describe(exc), rows[i:])
                    break
                _failed(r, exc)
                continue
            _sent(r, refused)
            sent += 1
    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001
            smtp.close()
        if sent:
            with db.engine.begin() as c:
                c.execute(update(mailboxes).where(mailboxes.c.entity == entity).values(sent_day=today, sent_count=already + sent))


def _mark_handed(outbox_id: str) -> None:
    with db.engine.begin() as c:
        c.execute(update(outbox).where(outbox.c.id == outbox_id).values(handed_at=time.time()))


def _clear_handed(outbox_id: str) -> None:
    with db.engine.begin() as c:
        c.execute(update(outbox).where(outbox.c.id == outbox_id, outbox.c.state == 'sending').values(handed_at=None))


def _uncertain(r: dict, exc: Exception) -> None:
    """Handed to the mail server, but its confirmation never came. Not sent again by itself: it waits in the Reminder centre
    under "Needs a look" for a person to mark it delivered or send it once more."""
    reason = 'Accepted by the mail server, but it did not confirm delivery: ' + _describe(exc)
    log.warning('email %s (%s) was handed to the mail server without a confirmation: %s', r['id'], r['kind'], _describe(exc))
    with db.engine.begin() as c:
        c.execute(update(outbox).where(outbox.c.id == r['id']).values(state='uncertain', attempts=r['attempts'] + 1, lease_until=None, last_error=reason[:2000]))
        if r['recipient_id']:
            c.execute(update(recipients).where(recipients.c.id == r['recipient_id'], recipients.c.delivery.in_(['pending', 'failed']))
                      .values(delivery='sent', delivery_error=None))
        if r['envelope_id']:
            import esign
            esign.record(c, r['envelope_id'], 'mail_uncertain', 'TFSC Agreements', recipient_id=r['recipient_id'],
                         detail={'to': ', '.join(r['to_addrs']), 'kind': r['kind']})


def _failed(r: dict, exc: Exception, *, final: bool = False, mailbox_error: bool = True) -> None:
    attempts = r['attempts'] + 1
    final = final or _permanent(exc) or attempts >= MAX_ATTEMPTS
    reason = _describe(exc) if not final or not isinstance(exc, RuntimeError) else str(exc)
    log.warning('email %s (%s) failed: %s', r['id'], r['kind'], reason, exc_info=not isinstance(exc, (smtplib.SMTPException, OSError, MailboxNotReady, RuntimeError)))
    with db.engine.begin() as c:
        c.execute(update(outbox).where(outbox.c.id == r['id']).values(
            state='failed' if final else 'queued', attempts=attempts, last_error=reason[:2000], lease_until=None,
            next_attempt=time.time() + min(6 * 3600, 60 * 2 ** attempts)))
        if mailbox_error and not isinstance(exc, smtplib.SMTPRecipientsRefused):
            c.execute(update(mailboxes).where(mailboxes.c.entity == r['entity']).values(smtp_error=reason[:1000]))
        if r['recipient_id']:
            if final:
                c.execute(update(recipients).where(recipients.c.id == r['recipient_id']).values(delivery='failed', delivery_error=reason[:1000]))
                import esign
                esign.mail_failed(c, r, reason)
            else:
                c.execute(update(recipients).where(recipients.c.id == r['recipient_id'], recipients.c.delivery == 'pending').values(delivery_error=reason[:1000]))


def _sent(r: dict, refused: dict | None = None) -> None:
    link = re.compile(r'/sign/[A-Za-z0-9_-]{30,60}')
    # some addresses of a message can be refused while others are accepted: the email counts as sent, and the refusals are kept
    note = ('Sent, but the mail server refused: ' + '; '.join(f'{k} ({v[0]})' for k, v in refused.items()))[:2000] if refused else None
    with db.engine.begin() as c:
        # The stored copy keeps no working signing link once the email is out.
        c.execute(update(outbox).where(outbox.c.id == r['id']).values(state='sent', attempts=r['attempts'] + 1, sent_at=time.time(), lease_until=None, last_error=note,
                                                                      text=link.sub('/sign/[link removed after sending]', r['text']),
                                                                      html=link.sub('/sign/[link removed after sending]', r['html'])))
        c.execute(update(mailboxes).where(mailboxes.c.entity == r['entity']).values(smtp_error=None, paused_until=None, pause_kind=None, pause_reason=None, pause_count=0))
        if r['recipient_id']:
            c.execute(update(recipients).where(recipients.c.id == r['recipient_id'], recipients.c.delivery.in_(['pending', 'failed'])).values(delivery='sent', delivery_error=None))


def _send_one(r: dict) -> None:
    """Send one claimed email on a connection of its own (kept for callers that send a single message)."""
    _send_lane(r['entity'], [r])


def resume(c, entity_name: str) -> None:
    """Lift a pause (the Super Admin fixed the mailbox, or a test email went through)."""
    c.execute(update(mailboxes).where(mailboxes.c.entity == entity_name).values(paused_until=None, pause_kind=None, pause_reason=None, pause_count=0, smtp_error=None))
    wake.set()


def send_test(c, entity_name: str, to: str) -> None:
    """Send a test email right away (not queued), so the Super Admin sees the real result."""
    box = transport(c, entity_name)
    entity = get_entity(entity_name)
    row = {'id': db.uid(), 'to_addrs': [valid_email(to)], 'cc_addrs': [], 'subject': f"Test email from {box['display_name']}",
           'text': f"This is a test email from TFSC Agreements for {entity['name'].rstrip('.')}.\n\nIf you can read this, sending from {box['address']} works.",
           'html': layout(entity, 'Your mailbox is connected.', f"<p>This is a test email from TFSC Agreements for {esc(entity['name'].rstrip('.'))}.</p><p>Sending from {esc(box['address'])} works.</p>", box=box),
           'message_id': message_id(box['address'], db.uid())}
    deliver(box, build_message(box, row, []), row['to_addrs'])


# ------------------------------------------------------------------ email templates
def esc(value) -> str:
    return html.escape(str(value or ''), quote=True)


def _paragraphs(text: str) -> str:
    return ''.join(f'<p style="margin:0 0 12px 0;">{esc(p).replace(chr(10), "<br>")}</p>' for p in str(text).split('\n\n') if p.strip())


# Each company's logo and a document icon travel inside the email (multipart/related, cid: links), so they show even when
# the mail client blocks images from the web. The layout follows the familiar e-signature email: logo, a banner in the
# company colour with the call to action, the sender and their message, then guidance on security and questions.
BRAND_DIR = db.APP / 'assets' / 'brand'
INK = '#0B1F33'


def logo_png(entity: dict) -> bytes:
    path = entity.get('logo_path')
    if path and Path(path).is_file():
        return Path(path).read_bytes()
    return (BRAND_DIR / 'scribe.png').read_bytes()   # fallback if a custom company has no logo yet


@functools.lru_cache(maxsize=8)
def document_icon(accent: str) -> bytes:
    """A white document with a signature line, drawn once per accent colour (PNG, 2x for sharp display)."""
    from PIL import Image, ImageDraw
    s = 2
    image = Image.new('RGBA', (60 * s, 64 * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(image)
    d.rounded_rectangle((8 * s, 2 * s, 46 * s, 58 * s), radius=3 * s, fill=(255, 255, 255, 255))
    d.polygon([(36 * s, 2 * s), (46 * s, 12 * s), (36 * s, 12 * s)], fill=(214, 222, 232, 255))
    for i, width in enumerate((28, 24, 28, 18)):
        y = (19 + i * 7) * s
        d.rounded_rectangle((14 * s, y, (14 + width) * s, y + 2 * s), radius=s, fill=(196, 205, 216, 255))
    rgb = tuple(int(accent[i:i + 2], 16) for i in (1, 3, 5))
    d.line([(14 * s, 52 * s), (18 * s, 47 * s), (21 * s, 51 * s), (25 * s, 46 * s), (28 * s, 51 * s), (33 * s, 48 * s)], fill=rgb + (255,), width=2 * s, joint='curve')
    d.polygon([(40 * s, 40 * s), (56 * s, 24 * s), (60 * s, 28 * s), (44 * s, 44 * s), (39 * s, 45 * s)], fill=rgb + (255,))
    out = io.BytesIO()
    image.save(out, format='PNG', optimize=True)
    return out.getvalue()


def inline_images(entity_name: str) -> list[tuple[str, bytes]]:
    entity = get_entity(entity_name)
    return [(f"logo.{entity['key']}@tfsc", logo_png(entity)), (f"doc.{entity['key']}@tfsc", document_icon(entity['accent']))]


def _workspace() -> dict:
    import companies
    return companies.cached_workspace()


def layout(entity: dict, headline: str, body_html: str, *, box: dict | None = None, button: tuple[str, str] | None = None, security_note: bool = False,
           link_text: bool = False, badge: str = '', stop_url: str = '') -> str:
    """The branded email: logo and a secure-document badge, a hero in the company's website colours with the call to action, the
    message, a security panel, then contacts and the company footer. Tables and inline styles, so Gmail and Outlook render it."""
    key, color, accent, dark = entity['key'], entity['color'], entity['accent'], entity.get('dark', INK)
    contact = esc(box['address']) if box and box.get('address') else ''
    company = esc(entity.get('display') or entity['name'])
    ws = _workspace()
    font = "font-family:'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
    button_html = ''
    if button:
        button_html = (f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:26px auto 2px auto;"><tr>'
                       f'<td align="center" bgcolor="{accent}" style="background:{accent};border-radius:8px;box-shadow:0 6px 16px rgba(0,0,0,.25);">'
                       f'<a href="{esc(button[1])}" target="_blank" style="display:inline-block;padding:15px 38px;{font}font-size:15px;font-weight:700;'
                       f'color:{INK};text-decoration:none;letter-spacing:.4px;border-radius:8px;">{esc(button[0])}</a></td></tr></table>')
    panel = ''
    if security_note:
        rows = [('Your private link', f'This email contains a secure link to documents from {company.rstrip(".")}. It is unique to you: please do not forward this email or share the link or any access code.'),
                ('Protected at every step', 'The link opens an encrypted (HTTPS) page. Every view and signature is recorded in a tamper-evident audit trail, and the completed documents come with a Certificate of Completion.')]
        items = ''.join(f'<tr><td valign="top" width="26" style="padding:0 10px 12px 0;"><div style="width:22px;height:22px;border-radius:11px;background:{color};color:#FFFFFF;'
                        f'{font}font-size:12px;line-height:22px;text-align:center;font-weight:700;">&#10003;</div></td>'
                        f'<td style="padding:0 0 12px 0;{font}font-size:13px;line-height:20px;color:#3D4B63;"><strong style="color:#0F1B2D;">{t}</strong><br>{x}</td></tr>' for t, x in rows)
        panel = (f'<tr><td style="padding:4px 32px 8px 32px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
                 f'style="background:#F4F7FB;border:1px solid #E2E8F1;border-radius:10px;"><tr><td style="padding:18px 18px 6px 18px;">'
                 f'<div style="{font}font-size:11px;letter-spacing:1.2px;font-weight:700;color:{color};text-transform:uppercase;margin:0 0 12px 0;">Secure document</div>'
                 f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">{items}</table></td></tr></table></td></tr>')
    extras = []
    if security_note and link_text and button:
        extras.append(('Button not working?', f'Copy this address into your browser:<br><span style="word-break:break-all;color:#30476B;">{esc(button[1])}</span>'))
    if contact:
        extras.append(('Questions about the documents?', f'Reply to this email or write to <a href="mailto:{contact}" style="color:{color};text-decoration:none;">{contact}</a>.'))
    if ws.get('help_email'):
        help_email = esc(ws['help_email'])
        extras.append(('Trouble opening or signing?', f'Please email <a href="mailto:{help_email}" style="color:{color};text-decoration:none;">{help_email}</a> with your concern.'))
    if stop_url:
        extras.append(('Already in touch with us about this, or not the right person?',
                       f'<a href="{esc(stop_url)}" style="color:{color};">Stop reminders for this envelope</a>. You can still review and sign at any time with the button above.'))
    extra_html = ''.join(f'<p style="margin:0 0 14px 0;"><strong style="color:#0F1B2D;">{t}</strong><br>{x}</p>' for t, x in extras)
    badge_html = (f'<div style="margin:0 0 12px 0;"><span style="display:inline-block;padding:4px 12px;border-radius:999px;background:rgba(255,255,255,.14);'
                  f'border:1px solid rgba(255,255,255,.35);color:#FFFFFF;{font}font-size:12px;font-weight:700;letter-spacing:.3px;">{esc(badge)}</span></div>') if badge else ''
    trust = esc(ws.get('trust_line') or '')
    year = time.gmtime().tm_year
    return f'''<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light"><meta name="supported-color-schemes" content="light"><title>{esc(headline)}</title></head>
<body style="margin:0;padding:0;background:#EEF1F5;">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;">{esc(headline)} Secure document from {company.rstrip(".")}.</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#EEF1F5;"><tr><td align="center" style="padding:28px 10px;">
<table role="presentation" width="640" cellpadding="0" cellspacing="0" border="0" style="max-width:640px;width:100%;background:#FFFFFF;border-radius:14px;overflow:hidden;{font}color:#0F1B2D;box-shadow:0 10px 30px rgba(15,27,45,.08);">
<tr><td height="5" style="height:5px;line-height:5px;font-size:0;background:{color};background-image:linear-gradient(90deg,{color},{accent});">&nbsp;</td></tr>
<tr><td style="padding:20px 32px 18px 32px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
<td valign="middle"><img src="cid:logo.{key}@tfsc" alt="{company}" height="46" style="display:block;height:46px;width:auto;max-width:250px;border:0;"></td>
<td valign="middle" align="right"><span style="display:inline-block;padding:6px 12px;border-radius:14px;background:#EAF7EF;color:#137A43;{font}font-size:11px;font-weight:700;letter-spacing:.6px;">&#128274;&nbsp;SECURE DOCUMENT</span></td>
</tr></table></td></tr>
<tr><td style="padding:0 20px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
<td align="center" bgcolor="{color}" style="background:{color};background-image:linear-gradient(135deg,{dark} 0%,{color} 70%);border-radius:12px;padding:36px 30px 34px 30px;">
<img src="cid:doc.{key}@tfsc" alt="" width="60" height="64" style="display:block;margin:0 auto 18px auto;border:0;">
{badge_html}<div style="{font}font-size:21px;line-height:29px;font-weight:600;color:#FFFFFF;">{esc(headline)}</div>{button_html}</td></tr></table></td></tr>
<tr><td style="padding:28px 32px 14px 32px;font-size:14px;line-height:22px;color:#1F2A3D;">{body_html}</td></tr>
{panel}
<tr><td style="padding:14px 32px 10px 32px;font-size:12.5px;line-height:19px;color:#5B6475;">{extra_html}</td></tr>
<tr><td style="padding:16px 32px 20px 32px;border-top:1px solid #E8ECF2;background:#FAFBFD;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
<td style="{font}font-size:12px;line-height:18px;color:#5B6475;"><strong style="color:#0F1B2D;">{company}</strong><br>{esc(entity.get("address", ""))}</td>
<td align="right" valign="top" style="{font}font-size:11px;line-height:17px;color:#137A43;">&#128274; {trust}</td></tr></table></td></tr>
</table>
<table role="presentation" width="640" cellpadding="0" cellspacing="0" border="0" style="max-width:640px;width:100%;{font}">
<tr><td align="center" style="padding:16px 20px 4px 20px;font-size:11px;line-height:17px;color:#6B7485;">&copy; {year} {company.rstrip(".")}. All rights reserved.</td></tr>
<tr><td align="center" style="padding:0 20px 6px 20px;font-size:11px;line-height:17px;color:#8A93A3;">Sent from the {company} secure document portal, powered by TFSC Agreements.</td></tr>
</table></td></tr></table></body></html>'''


def text_footer(entity: dict, box: dict | None, security_note: bool) -> str:
    lines = []
    if security_note:
        lines.append('This email contains a secure link that is unique to you. Please do not forward it or share the link or any access code. '
                     'The link opens an encrypted page; every view and signature is recorded in a tamper-evident audit trail.')
    if box and box.get('address'):
        lines.append(f"Questions about these documents? Reply to this email or contact {box['address']}.")
    help_email = _workspace().get('help_email')
    if help_email:
        lines.append(f"Trouble opening or signing? Please email {help_email} with your concern.")
    company = entity.get('display') or entity['name']
    lines.append(f"{company} · {entity.get('address', '')}")
    lines.append(f"© {time.gmtime().tm_year} {company.rstrip('.')}. All rights reserved. Sent from the {company} secure document portal.")
    return '\n\n' + '\n'.join(lines)


def _doc_rows(entity: dict, docs: list) -> str:
    rows = ''.join(f'<tr><td width="34" style="padding:9px 0 9px 12px;"><div style="width:24px;height:30px;border:1px solid #CBD5E1;border-radius:3px;background:#FFFFFF;'
                   f'font-family:Arial,sans-serif;font-size:8px;line-height:30px;text-align:center;font-weight:700;color:{entity["color"]};">PDF</div></td>'
                   f'<td style="padding:9px 12px;font-size:13.5px;line-height:19px;color:#0F1B2D;">{esc(d)}</td></tr>' for d in docs)
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border:1px solid #E2E8F1;border-radius:10px;margin:4px 0 14px 0;">'
            f'{rows}</table>')


def compose(kind: str, ctx: dict) -> tuple[str, str, str]:
    """Subject, plain text and HTML for each kind of email. Every value from users or clients is escaped."""
    entity, box = ctx['entity'], ctx.get('box')
    subject = ctx.get('subject', '')
    sender = ctx.get('sender_name', entity['short'])
    lines, body, button, headline, security = [], '', None, '', False
    docs = ctx.get('documents', [])
    if kind in ('invite', 'reminder', 'corrected', 'expiring', 'copy'):
        security = True
        action = {'signer': 'review and sign', 'viewer': 'review', 'cc': 'view'}.get(ctx['role'], 'review and sign')
        what = 'documents' if len(docs) > 1 else 'a document'     # "sent you documents" when the envelope holds more than one
        headline = {'invite': f'{sender} sent you {what} to {action}.', 'reminder': f'Reminder: {sender} sent you {what} to {action}.',
                    'corrected': f'{sender} updated {what} for you to {action}.',
                    'expiring': f'{"Documents" if len(docs) > 1 else "A document"} waiting for you {"expire" if len(docs) > 1 else "expires"} on {ctx.get("expires", "")}.',
                    'copy': f'{sender} sent you a copy of documents for your records.'}[kind]
        if kind == 'reminder':
            subject = 'Reminder: ' + subject
        elif kind == 'expiring':
            subject = 'Expiring soon: ' + subject
        elif kind == 'corrected':
            subject = 'Corrected: ' + subject
        review = 'REVIEW DOCUMENTS' if len(docs) > 1 else 'REVIEW DOCUMENT'
        button = ({'signer': review, 'viewer': review, 'cc': 'VIEW DOCUMENTS', 'in_person': 'START IN-PERSON SIGNING'}.get(ctx['role'], review), ctx['url'])
        initials = ''.join(w[0] for w in str(sender).split()[:2]).upper() or '·'
        body = (f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 16px 0;"><tr>'
                f'<td width="44" valign="middle"><div style="width:38px;height:38px;border-radius:19px;background:{entity["color"]};color:#FFFFFF;font-family:Arial,sans-serif;'
                f'font-size:14px;line-height:38px;text-align:center;font-weight:700;">{esc(initials)}</div></td>'
                f'<td valign="middle" style="padding-left:10px;"><strong style="font-size:15px;color:#0F1B2D;">{esc(sender)}</strong><br>'
                f'<a href="mailto:{esc(ctx.get("sender_email", ""))}" style="color:#5B6475;text-decoration:none;font-size:13px;">{esc(ctx.get("sender_email", ""))}</a></td></tr></table>')
        if ctx.get('message'):
            body += _paragraphs(ctx['message'])
        if ctx.get('note'):
            body += f'<p style="margin:0 0 12px 0;padding:10px 12px;background:#F2F6FC;border-left:3px solid {entity["color"]};"><strong>Note for you:</strong><br>{esc(ctx["note"]).replace(chr(10), "<br>")}</p>'
        if kind == 'corrected' and ctx.get('correction'):
            body += (f'<p style="margin:0 0 12px 0;padding:10px 12px;background:#FFF8E8;border-left:3px solid #B76E00;"><strong>What changed:</strong><br>'
                     f'{esc(ctx["correction"]).replace(chr(10), "<br>")}</p>')
            if ctx.get('sign_again'):
                body += '<p style="margin:0 0 12px 0;"><strong>Your earlier signature no longer applies to the corrected documents.</strong> Please review them and sign again.</p>'
        if docs:
            body += _doc_rows(entity, docs)
        if ctx.get('access_code'):
            body += '<p style="margin:0 0 12px 0;">You will need the <strong>access code</strong> the sender gave you to open these documents.</p>'
        if ctx.get('expires') and kind != 'expiring':
            body += f'<p style="margin:0 0 12px 0;color:#5B6475;">Please complete this by {esc(ctx["expires"])}.</p>'
        lines = [headline, '', f"{sender} ({ctx.get('sender_email', '')})"]
        if ctx.get('message'):
            lines += ['', ctx['message']]
        if ctx.get('note'):
            lines += ['', 'Note for you: ' + ctx['note']]
        if kind == 'corrected' and ctx.get('correction'):
            lines += ['', 'What changed: ' + ctx['correction']]
            if ctx.get('sign_again'):
                lines += ['Your earlier signature no longer applies to the corrected documents. Please review them and sign again.']
        if docs:
            lines += ['', 'Documents:'] + [f'- {d}' for d in docs]
        if ctx.get('access_code'):
            lines += ['', 'You will need the access code the sender gave you to open these documents.']
        lines += ['', f"Open the documents: {ctx['url']}"]
        if kind == 'reminder' and ctx.get('reminder_number'):
            lines.insert(0, f"Reminder {ctx['reminder_number']}" + (f" of {ctx['reminder_max']}" if ctx.get('reminder_max') else ''))
        if kind == 'reminder' and ctx.get('stop_url'):
            lines += ['', f"Already in touch with us about this, or not the right person? Stop reminders for this envelope: {ctx['stop_url']}"]
    elif kind == 'reminder_digest':
        security = True
        items = ctx['items']
        subject = 'Reminder: ' + ctx.get('subject', f'{len(items)} documents are waiting for you')
        headline = f'Reminder: {sender} is waiting for your signature on {len(items)} envelopes.'
        initials = ''.join(w[0] for w in str(sender).split()[:2]).upper() or '·'
        body = (f'<p style="margin:0 0 14px 0;">Hello <strong>{esc(ctx["recipient_name"])}</strong>, these documents are waiting for you. '
                'Each has its own button.</p>')
        lines = [headline, '', f"{ctx['recipient_name']}, these documents are waiting for you:"]
        for n, item in enumerate(items, 1):
            label = f"Reminder {item['number']}" + (f" of {item['max']}" if item.get('max') and item['number'] <= item['max'] else '')
            stop = (f'<br><a href="{esc(item["stop_url"])}" style="color:#5B6475;font-size:12px;">Stop reminders for this envelope</a>' if item.get('stop_url') else '')
            due = f'<br><span style="color:#5B6475;font-size:12.5px;">Please complete this by {esc(item["expires"])}.</span>' if item.get('expires') else ''
            body += (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border:1px solid #E2E8F1;border-radius:10px;margin:0 0 12px 0;">'
                     f'<tr><td style="padding:14px 16px;"><div style="font-size:11.5px;color:#5B6475;font-weight:700;letter-spacing:.3px;">{esc(label)}</div>'
                     f'<div style="font-size:15px;font-weight:700;color:#0F1B2D;margin:4px 0 6px 0;">{esc(item["subject"])}</div>'
                     f'<div style="font-size:13px;color:#3D4B63;">{esc(", ".join(item["documents"]))}</div>{due}'
                     f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:12px 0 4px 0;"><tr><td bgcolor="{entity["accent"]}" '
                     f'style="background:{entity["accent"]};border-radius:7px;"><a href="{esc(item["url"])}" target="_blank" style="display:inline-block;padding:10px 22px;'
                     f'font-size:13px;font-weight:700;color:{INK};text-decoration:none;">REVIEW AND SIGN</a></td></tr></table>{stop}</td></tr></table>')
            lines += ['', f"{n}. {item['subject']} ({label})", '   ' + ', '.join(item['documents']), f"   Open: {item['url']}"]
            if item.get('stop_url'):
                lines.append(f"   Stop reminders for this envelope: {item['stop_url']}")
        body = (f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 16px 0;"><tr>'
                f'<td width="44" valign="middle"><div style="width:38px;height:38px;border-radius:19px;background:{entity["color"]};color:#FFFFFF;font-family:Arial,sans-serif;'
                f'font-size:14px;line-height:38px;text-align:center;font-weight:700;">{esc(initials)}</div></td>'
                f'<td valign="middle" style="padding-left:10px;"><strong style="font-size:15px;color:#0F1B2D;">{esc(sender)}</strong><br>'
                f'<a href="mailto:{esc(ctx.get("sender_email", ""))}" style="color:#5B6475;text-decoration:none;font-size:13px;">{esc(ctx.get("sender_email", ""))}</a></td></tr></table>') + body
    elif kind == 'completed':
        subject = 'Completed: ' + subject
        headline = 'All parties have completed the documents.'
        button = ('VIEW COMPLETED DOCUMENTS', ctx['url']) if ctx.get('url') else None
        attached = 'Your copy of the completed documents and the Certificate of Completion is attached.' if ctx.get('attached') else \
            'The completed documents are too large to attach. Use the button to download them.'
        body = f'<p style="margin:0 0 12px 0;">Hello <strong>{esc(ctx["recipient_name"])}</strong>,</p><p style="margin:0 0 14px 0;">{esc(attached)}</p>' + _doc_rows(entity, docs)
        lines = [headline, '', f"{ctx['recipient_name']},", '', attached] + [f'- {d}' for d in docs] + ([f"\nDownload: {ctx['url']}"] if ctx.get('url') else [])
        security = bool(ctx.get('url'))
    elif kind == 'host':
        subject = 'Host in-person signing: ' + subject
        headline = f"It is time for {ctx['actor']} to sign in person."
        button = ('OPEN IN TFSC AGREEMENTS', ctx['url'])
        body = (f'<p style="margin:0 0 12px 0;">You are the host for <strong>{esc(ctx["actor"])}</strong> on envelope {esc(ctx["ref"])}: "{esc(ctx["subject"])}".</p>'
                '<p style="margin:0 0 12px 0;">When you are together, sign in to TFSC Agreements, open the envelope and select <strong>Start in-person '
                'signing</strong>. Then hand your device to the signer.</p>')
        lines = [headline, '', f'You are the host for {ctx["actor"]} on envelope {ctx["ref"]}: "{ctx["subject"]}".',
                 'When you are together, sign in to TFSC Agreements, open the envelope and select Start in-person signing. Then hand your device to the signer.',
                 '', f"Open: {ctx['url']}"]
    elif kind == 'answer':
        # A person of the team answering a client's email reply from the portal (the replies inbox, release 5.6).
        subject = subject if subject.lower().startswith('re:') else 'Re: ' + subject
        headline = f'A reply from {sender}'
        body = f'<p style="margin:0 0 12px 0;">Hello <strong>{esc(ctx["recipient_name"])}</strong>,</p>' + _paragraphs(ctx['message'])
        body += f'<p style="margin:14px 0 0 0;color:#5B6475;">{esc(ctx.get("by_name", ""))}<br>{esc(sender)}</p>'
        if ctx.get('quoted'):
            body += (f'<p style="margin:16px 0 0 0;padding:10px 12px;border-left:3px solid #D5DCE6;color:#5B6475;font-size:13px;">'
                     f'{esc(ctx.get("quoted_from", ""))} wrote:<br>{esc(ctx["quoted"]).replace(chr(10), "<br>")}</p>')
        lines = [f"Hello {ctx['recipient_name']},", '', ctx['message'], '', ctx.get('by_name', ''), sender]
        if ctx.get('quoted'):
            lines += ['', f"{ctx.get('quoted_from', '')} wrote:"] + ['> ' + x for x in ctx['quoted'].splitlines()]
    elif kind == 'removed':
        subject = 'No longer needed: ' + subject
        headline = f'{sender} removed you from these documents.'
        body = (f'<p style="margin:0 0 12px 0;"><strong>{esc(ctx["recipient_name"])}</strong>,</p>'
                f'<p style="margin:0 0 12px 0;">No action is needed from you for "{esc(ctx["subject"])}". Earlier links to these documents no longer work.</p>')
        lines = [headline, '', f"{ctx['recipient_name']},", '', f'No action is needed from you for "{ctx["subject"]}". Earlier links to these documents no longer work.']
    elif kind in ('voided', 'declined_info'):
        subject = ('Voided: ' if kind == 'voided' else 'Declined: ') + subject
        headline = f'{sender} voided this envelope.' if kind == 'voided' else 'This envelope was declined and is now closed.'
        reason = ctx.get('reason', '')
        body = f'<p style="margin:0 0 12px 0;"><strong>{esc(ctx["recipient_name"])}</strong>,</p><p style="margin:0 0 12px 0;">No further action is needed from you for "{esc(ctx["subject"])}".</p>'
        if reason:
            body += f'<p style="margin:0 0 12px 0;"><strong>Reason:</strong> {esc(reason)}</p>'
        lines = [headline, '', f"{ctx['recipient_name']},", '', f'No further action is needed from you for "{ctx["subject"]}".'] + ([f'Reason: {reason}'] if reason else [])
    elif kind.startswith('notify_'):
        event = kind[7:]
        who = ctx.get('actor', '')
        headline = {'viewed': f'{who} viewed the documents.', 'signed': f'{who} signed the documents.', 'completed': 'All parties completed the documents.',
                    'declined': f'{who} declined to sign.', 'bounced': f'The email to {who} could not be delivered.',
                    'failed': f'The email to {who} could not be sent.', 'replied': f'{who} replied by email.', 'voided': 'The envelope was voided.',
                    'expired': 'The envelope expired before it was completed.', 'auth_failed': f'{who} entered a wrong access code too many times.',
                    'reassigned': f'{who} assigned the documents to someone else.', 'reminders_stopped': f'{who} stopped reminders for this envelope.',
                    'reminders_exhausted': f'{who} has not signed after the last reminder.'}[event]
        subject = {'viewed': 'Viewed: ', 'signed': 'Signed: ', 'completed': 'Completed: ', 'declined': 'Declined: ', 'bounced': 'Undeliverable: ',
                   'failed': 'Not sent: ', 'replied': 'Reply received: ', 'voided': 'Voided: ', 'expired': 'Expired: ', 'auth_failed': 'Access code failed: ',
                   'reassigned': 'Reassigned: ', 'reminders_stopped': 'Reminders stopped: ', 'reminders_exhausted': 'Not signed after reminders: '}[event] + subject
        button = ('OPEN IN TFSC AGREEMENTS', ctx['url'])
        body = f'<p style="margin:0 0 12px 0;">Envelope {esc(ctx["ref"])}: "{esc(ctx["subject"])}"</p>'
        if ctx.get('detail'):
            body += f'<p style="margin:0 0 12px 0;padding:10px 12px;background:#F7F8FB;">{esc(ctx["detail"]).replace(chr(10), "<br>")}</p>'
        if event == 'completed' and ctx.get('attached'):
            body += '<p style="margin:0 0 12px 0;">The completed documents and the Certificate of Completion are attached.</p>'
        lines = [headline, '', f'Envelope {ctx["ref"]}: "{ctx["subject"]}"'] + ([ctx['detail']] if ctx.get('detail') else []) + ['', f"Open: {ctx['url']}"]
    else:
        raise ValueError('Unknown email kind.')
    badge = ''
    if kind == 'reminder' and ctx.get('reminder_number'):
        badge = f"Reminder {ctx['reminder_number']}" + (f" of {ctx['reminder_max']}" if ctx.get('reminder_max') else '')
    html_body = layout(entity, headline, body, box=box, button=button, security_note=security, link_text=kind in ('invite', 'reminder', 'corrected', 'expiring'),
                       badge=badge, stop_url=(ctx.get('stop_url') or '') if kind == 'reminder' else '')
    return subject[:300], '\n'.join(lines) + text_footer(entity, box, security), html_body


# ------------------------------------------------------------------ incoming mail (IMAP)
def _imap_session(box: dict):
    host, port, security = box['imap_host'], box['imap_port'], box['imap_security']
    refuse_internal_host(host)
    if security == 'ssl':
        imap = imaplib.IMAP4_SSL(host, port, ssl_context=_context(), timeout=30)
    else:
        imap = imaplib.IMAP4(host, port, timeout=30)
        if security == 'starttls':
            imap.starttls(ssl_context=_context())
    user = box['login'] or box['address']
    try:
        if box['auth'] == 'google_sa':
            sa = json.loads(secretbox.open_(box['sa_key'], 'sa:' + box['entity']))
            token = google_token(sa, user)
            imap.authenticate('XOAUTH2', lambda _: _xoauth2(user, token).encode())
        else:
            imap.login(user, secretbox.open_(box['secret'], 'smtp:' + box['entity']))
    except Exception:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass
        raise
    return imap


def check_inbox(c, entity_name: str) -> int:
    """Sign in and open the inbox read-only. Returns the message count (for the settings screen's test button)."""
    box = transport(c, entity_name)
    if box['mode'] != 'mailbox':
        raise MailboxNotReady('Reading replies needs the company mailbox itself (not the platform mail server).')
    imap = _imap_session(box)
    try:
        status, data = imap.select('INBOX', readonly=True)
        if status != 'OK':
            raise MailboxNotReady('The inbox could not be opened.')
        return int(data[0])
    finally:
        imap.logout()


def poll_inboxes() -> int:
    processed = 0
    now = time.time()
    with db.engine.connect() as c:
        names = [r[0] for r in c.execute(select(mailboxes.c.entity).where(mailboxes.c.mode == 'mailbox', mailboxes.c.imap_enabled.is_(True),
                                                                          or_(mailboxes.c.imap_last_poll.is_(None), mailboxes.c.imap_last_poll < now - poll_interval())))]
    for name in names:
        with db.engine.begin() as c:
            claimed = c.execute(update(mailboxes).where(mailboxes.c.entity == name, or_(mailboxes.c.imap_lease.is_(None), mailboxes.c.imap_lease < now))
                                .values(imap_lease=now + 600))
        if claimed.rowcount != 1:
            continue
        try:
            processed += _poll(name)
            error = None
        except Exception as exc:  # noqa: BLE001
            error = _describe(exc) if not isinstance(exc, imaplib.IMAP4.error) else f'The mail server refused: {str(exc)[:300]}'
            known = isinstance(exc, (imaplib.IMAP4.error, OSError, MailboxNotReady, ScannerUnavailable, smtplib.SMTPException))
            log.warning('inbox poll for %s failed: %s', name, error, exc_info=not known)
        with db.engine.begin() as c:
            c.execute(update(mailboxes).where(mailboxes.c.entity == name).values(imap_lease=None, imap_last_poll=time.time(), imap_error=error))
    return processed


def clean_text(value, limit: int, keep_newlines: bool = False) -> str:
    """Text from an email as it is stored: without NUL and other control characters (PostgreSQL refuses NUL in text, and a
    single message with one would otherwise stop the whole mailbox from being read)."""
    text = str(value or '')
    allowed = '\n\t' if keep_newlines else ''
    text = ''.join(ch if (ch in allowed or (ch.isprintable() and ch != '\x00')) else ' ' for ch in text)
    return (text if keep_newlines else re.sub(r'\s+', ' ', text)).strip()[:limit]


def poll_interval() -> float:
    return float(os.getenv('TFSC_IMAP_POLL_SECONDS', '90'))


def _poll(name: str) -> int:
    with db.engine.connect() as c:
        box = load(c, name)
    if not ready(box):
        return 0
    imap = _imap_session(box)
    count = 0
    try:
        status, _ = imap.select('INBOX', readonly=True)
        if status != 'OK':
            raise MailboxNotReady('The inbox could not be opened.')
        validity = int(imap.response('UIDVALIDITY')[1][0])
        last = box['imap_last_uid']
        if box['imap_uidvalidity'] != validity or last is None:
            # First connection (or the mailbox was rebuilt): start where the settings were saved. Older mail is never
            # imported; mail that arrived since then (a reply before this first check) is read below.
            last = _starting_uid(imap, box['updated'])
            with db.engine.begin() as c:
                c.execute(update(mailboxes).where(mailboxes.c.entity == name).values(imap_uidvalidity=validity, imap_last_uid=last))
        status, data = imap.uid('SEARCH', None, f'UID {last + 1}:*')
        uids = sorted(int(x) for x in (data[0] or b'').split() if int(x) > last)[:100]
        for uid in uids:
            status, data = imap.uid('FETCH', str(uid), '(RFC822.SIZE BODY.PEEK[HEADER])')
            header, size = b'', 0
            for item in data:
                if isinstance(item, tuple):
                    header = item[1]
                    match = re.search(rb'RFC822\.SIZE (\d+)', item[0])
                    size = int(match.group(1)) if match else 0
            raw = None
            if size <= 25_000_000 and _maybe_ours(header):
                status, data = imap.uid('FETCH', str(uid), '(BODY.PEEK[])')
                raw = next((item[1] for item in data if isinstance(item, tuple)), None)
            # Every message is handled on its own. One that cannot be processed is set aside for a person to look at and
            # reading goes on with the next one: a single message can never block a company's inbox.
            try:
                with db.engine.begin() as c:
                    if raw:
                        count += process_inbound(c, box, validity, uid, raw)
                    c.execute(update(mailboxes).where(mailboxes.c.entity == name).values(imap_last_uid=uid))
            except ScannerUnavailable:
                raise           # nothing is skipped while the virus scanner is away; this message is read again next time
            except Exception as exc:  # noqa: BLE001
                log.exception('message %s in the %s inbox could not be processed; it was set aside', uid, name)
                _quarantine(box, validity, uid, raw, exc)
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass
    return count


def _quarantine(box: dict, validity: int, uid: int, raw: bytes | None, exc: Exception) -> None:
    sender = subject = ''
    try:
        msg = email.message_from_bytes(raw or b'', policy=email.policy.default)
        sender, subject = clean_text(parseaddr(str(msg.get('From', '')))[1], 250), clean_text(msg.get('Subject', ''), 300)
    except Exception:  # noqa: BLE001
        pass
    with db.engine.begin() as c:
        if not c.execute(select(inbound.c.id).where(inbound.c.entity == box['entity'], inbound.c.uidvalidity == validity, inbound.c.uid == uid)).first():
            c.execute(inbound.insert().values(id=db.uid(), entity=box['entity'], uidvalidity=validity, uid=uid, kind='quarantined', message_id='', from_addr=sender,
                                              subject=subject, received=time.time(), envelope_id=None, recipient_id=None, outbox_id=None, created=time.time(),
                                              snippet=clean_text(f'This message could not be processed automatically ({exc.__class__.__name__}). '
                                                                 f'Open the {box["address"]} mailbox to read it.', 1000)))
        c.execute(update(mailboxes).where(mailboxes.c.entity == box['entity']).values(imap_last_uid=uid))


def _starting_uid(imap, since: float) -> int:
    """Highest UID that arrived before `since` (only the latest 200 messages are examined)."""
    status, data = imap.uid('SEARCH', None, 'ALL')
    uids = sorted(int(x) for x in (data[0] or b'').split())
    if not uids:
        return 0
    recent = uids[-200:]
    status, data = imap.uid('FETCH', f'{recent[0]}:{recent[-1]}', '(INTERNALDATE)')
    arrived = {}
    for item in data or []:
        raw = item[0] if isinstance(item, tuple) else item
        if not isinstance(raw, bytes):
            continue
        uid = re.search(rb'UID (\d+)', raw)
        when = imaplib.Internaldate2tuple(raw)
        if uid and when:
            arrived[int(uid.group(1))] = time.mktime(when)
    older = [u for u in recent if u in arrived and arrived[u] < since]
    return max(older) if older else (recent[0] - 1 if len(uids) <= 200 else recent[0])


def _maybe_ours(header: bytes) -> bool:
    text = header.decode('utf-8', errors='replace')
    if OUR_ID.search(text):
        return True
    msg = email.message_from_string(text, policy=email.policy.default)
    content_type = (msg.get('Content-Type') or '').lower()
    sender = parseaddr(str(msg.get('From', '')))[1].lower()
    return 'multipart/report' in content_type or sender.split('@')[0] in ('mailer-daemon', 'postmaster')


def _body_text(msg) -> str:
    part = msg.get_body(preferencelist=('plain', 'html'))
    if part is None:
        return ''
    try:
        content = part.get_content()
    except (LookupError, ValueError):
        return ''
    if part.get_content_subtype() == 'html':
        content = re.sub(r'(?is)<(script|style).*?</\1>', ' ', content)
        content = html.unescape(re.sub(r'<[^>]+>', ' ', content))
    kept = []
    for line in content.splitlines():
        if line.startswith('>') or re.match(r'^On .{5,200} wrote:\s*$', line.strip()) or line.strip() in ('-----Original Message-----',):
            if re.match(r'^On .{5,200} wrote:\s*$', line.strip()) or line.strip() == '-----Original Message-----':
                break
            continue
        kept.append(line)
    text = re.sub(r'\n{3,}', '\n\n', '\n'.join(kept)).strip()
    return ''.join(ch for ch in text if ch in '\n\t' or ch.isprintable())[:3000]


def _dsn(msg) -> dict | None:
    """Parse a delivery status notification; only permanent failures count as a bounce."""
    content_type = msg.get_content_type()
    report = None
    if content_type == 'multipart/report':
        for part in msg.walk():
            if part.get_content_type() == 'message/delivery-status':
                report = part
                break
    sender = parseaddr(str(msg.get('From', '')))[1].lower()
    if report is None and sender.split('@')[0] not in ('mailer-daemon', 'postmaster'):
        return None
    failed, status, diagnostic, rcpt = report is None, '', '', ''
    if report is not None:
        blocks = []
        for sub in report.iter_parts() if report.is_multipart() else []:
            blocks.append(sub)
        raw = report.get_payload()
        texts = [str(b) for b in blocks] if blocks else [raw if isinstance(raw, str) else str(raw)]
        joined = '\n'.join(texts)
        failed = bool(re.search(r'(?im)^Action:\s*failed', joined))
        m = re.search(r'(?im)^Status:\s*([245]\.\d+\.\d+)', joined)
        status = m.group(1) if m else ''
        m = re.search(r'(?im)^Diagnostic-Code:\s*(.+(?:\n[ \t].+)*)', joined)
        diagnostic = re.sub(r'\s+', ' ', m.group(1)).strip()[:500] if m else ''
        m = re.search(r'(?im)^Final-Recipient:\s*[^;]*;\s*(\S+)', joined)
        rcpt = m.group(1).strip('<>') if m else ''
    if not failed:
        return None
    return {'status': status, 'diagnostic': diagnostic, 'recipient': rcpt}


ALLOWED_ATTACHMENTS = {'application/pdf': '.pdf', 'image/png': '.png', 'image/jpeg': '.jpg',
                       'application/vnd.openxmlformats-officedocument.wordprocessingml.document': '.docx'}


def scan(body: bytes) -> str:
    """'clean', 'infected' or 'not_scanned' (no scanner configured). Raises if a configured scanner is unreachable."""
    target = os.getenv('TFSC_CLAMAV', '')
    if not target:
        return 'not_scanned'
    host, _, port = target.rpartition(':')
    with socket.create_connection((host, int(port)), timeout=30) as s:
        s.sendall(b'zINSTREAM\0')
        for i in range(0, len(body), 65536):
            chunk = body[i:i + 65536]
            s.sendall(struct.pack('>I', len(chunk)) + chunk)
        s.sendall(struct.pack('>I', 0))
        reply = b''
        while not reply.endswith(b'\0'):
            data = s.recv(4096)
            if not data:
                break
            reply += data
    text = reply.decode(errors='replace')
    if 'FOUND' in text:
        return 'infected'
    if text.rstrip('\0').endswith('OK'):
        return 'clean'
    raise RuntimeError('The virus scanner returned an error: ' + text[:200])


def process_inbound(c, box: dict, validity: int, uid: int, raw: bytes) -> int:
    """Attach a bounce or a client's reply to its envelope. Returns 1 when the message was ours."""
    import esign
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    sender = parseaddr(str(msg.get('From', '')))[1]
    if sender.casefold() == box['address'].casefold():
        return 0  # our own copies
    if c.execute(select(inbound.c.id).where(inbound.c.entity == box['entity'], inbound.c.uidvalidity == validity, inbound.c.uid == uid)).first():
        return 0
    bounce = _dsn(msg)
    if bounce is not None:
        ids = OUR_ID.findall(raw.decode('utf-8', errors='replace'))
    else:
        if str(msg.get('Auto-Submitted', 'no')).lower() not in ('no', ''):
            return 0  # out-of-office and other automatic replies
        ids = OUR_ID.findall(' '.join(str(msg.get(h, '')) for h in ('In-Reply-To', 'References')))
    row = None
    for full, outbox_id in reversed(ids):
        row = c.execute(select(outbox).where(outbox.c.id == outbox_id)).mappings().first()
        if row and row['entity'] == box['entity'] and row['message_id'].strip('<>').startswith(full):
            break
        row = None
    if row is None or not row['envelope_id']:
        return 0
    record = dict(id=db.uid(), entity=box['entity'], uidvalidity=validity, uid=uid, kind='bounce' if bounce else 'reply',
                  message_id=clean_text(msg.get('Message-ID', ''), 250), from_addr=clean_text(sender, 250), subject=clean_text(msg.get('Subject', ''), 300),
                  received=time.time(), envelope_id=row['envelope_id'], recipient_id=row['recipient_id'], outbox_id=row['id'], created=time.time(),
                  snippet=clean_text(f"{bounce['status']} {bounce['diagnostic']}" if bounce else _body_text(msg), 3000, keep_newlines=True))
    c.execute(inbound.insert().values(**record))
    if bounce:
        c.execute(update(outbox).where(outbox.c.id == row['id']).values(state='bounced', last_error=record['snippet'][:2000]))
        if row['recipient_id']:
            c.execute(update(recipients).where(recipients.c.id == row['recipient_id']).values(delivery='bounced', delivery_error=record['snippet'][:1000] or 'Undeliverable'))
        esign.mail_bounced(c, row, record)
        return 1
    files, skipped = [], []
    for part in msg.iter_attachments():
        content_type = part.get_content_type()
        name = clean_text(re.sub(r'[^\w .()-]', '_', part.get_filename() or 'attachment'), 150) or 'attachment'
        body = part.get_payload(decode=True) or b''
        if content_type not in ALLOWED_ATTACHMENTS or not 0 < len(body) <= 10_000_000 or len(files) >= 5:
            skipped.append(name)
            continue
        try:
            verdict = scan(body)
        except Exception as exc:  # noqa: BLE001
            # A file is never stored unscanned and never thrown away: the whole message waits until the scanner answers.
            log.warning('attachment scan failed: %s', exc)
            raise ScannerUnavailable('The virus scanner is not reachable, so replies with attachments are waiting. They are read as soon as it is back.') from None
        if verdict == 'infected':
            skipped.append(name + ' (blocked: malware detected)')
            continue
        files.append(dict(id=db.uid(), inbound_id=record['id'], name=name, content_type=content_type, size=len(body),
                          sha256=hashlib.sha256(body).hexdigest(), scan=verdict, body=body))
    for f in files:
        c.execute(inbound_files.insert().values(**f))
    esign.mail_replied(c, row, record, [f['name'] for f in files], skipped)
    return 1


# ------------------------------------------------------------------ worker loop
wake = threading.Event()


def addresses(value: str) -> list[str]:
    return [a for _, a in getaddresses([value]) if a]


def known_entities() -> list[str]:
    return list(ENTITIES)
