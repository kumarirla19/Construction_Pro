import os, io, json, sqlite3, random, string, base64, re
from pathlib import Path
from datetime import date, datetime, timedelta
from functools import wraps
from flask import Flask, request, redirect, url_for, session, flash, render_template_string, send_file, abort, Response
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from jinja2 import DictLoader
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
DB = Path(os.getenv('DATABASE_PATH', str(ROOT / 'construction_workers.db')))
UPLOADS = ROOT / 'static' / 'uploads'
UPLOADS.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.secret_key = os.getenv('APP_SECRET_KEY', 'change-this-secret-key-before-deployment')
app.config['MAX_CONTENT_LENGTH'] = 5 * 1024 * 1024
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
if os.getenv('RENDER') == 'true' or os.getenv('SESSION_COOKIE_SECURE') == '1':
    app.config['SESSION_COOKIE_SECURE'] = True

APP_BRAND = 'Construction Pro'
JOBS = ['Helper', 'Mason', 'Carpenter', 'Electrician', 'Plumber', 'Painter', 'Welder', 'Supervisor', 'Material Lifting', 'Other']
STATUSES = ['Present', 'Half-day', 'Absent']
OTP_EXPIRY_MINUTES = 10
DEV_LOGIN_OTP_PHONE = os.getenv('DEV_LOGIN_OTP_PHONE', '9392058905').strip() or '9392058905'
SMS_GATEWAY_MODES = {
    'traccar': 'Traccar SMS Gateway (Android SIM)',
    'smsgate': 'Android SMS Gateway (sms-gate.app)',
    'smsgateway_app': 'SMS Gateway (app.sms-gateway.app)',
    'generic': 'Generic JSON Webhook (Bearer)',
}


def conn():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    return c


def _backfill_settlement_links(c):
    """Link historical attendance rows to existing settlements so only new/unsettled days remain pending."""
    settlements_rows = c.execute(
        'SELECT id, worker_id, period, settlement_date, days, from_date, to_date FROM settlements ORDER BY period ASC, settlement_date ASC, id ASC'
    ).fetchall()
    for s in settlements_rows:
        linked_count = c.execute('SELECT COUNT(*) FROM attendance WHERE settlement_id=?', (s['id'],)).fetchone()[0]
        if linked_count > 0:
            if not s['from_date'] or not s['to_date']:
                bounds = c.execute('SELECT MIN(work_date) f, MAX(work_date) t FROM attendance WHERE settlement_id=?', (s['id'],)).fetchone()
                if bounds and bounds['f']:
                    c.execute('UPDATE settlements SET from_date=?, to_date=? WHERE id=?', (bounds['f'], bounds['t'], s['id']))
            continue
        candidates = c.execute(
            """SELECT id, work_date, status
               FROM attendance
               WHERE worker_id=? AND substr(work_date,1,7)=? AND settlement_id IS NULL
               ORDER BY CASE WHEN work_date <= ? THEN 0 ELSE 1 END, work_date ASC, id ASC""",
            (s['worker_id'], s['period'], s['settlement_date'])
        ).fetchall()
        if not candidates:
            continue
        target_days = float(s['days'] or 0)
        acc = 0.0
        chosen = []
        for row in candidates:
            val = 1.0 if row['status'] == 'Present' else (0.5 if row['status'] == 'Half-day' else 0.0)
            if target_days > 0 and acc >= target_days - 1e-6:
                break
            chosen.append(row)
            acc += val
            if target_days > 0 and acc >= target_days - 1e-6:
                break
        if chosen:
            chosen_ids = [r['id'] for r in chosen]
            placeholders = ','.join('?' for _ in chosen_ids)
            c.execute(f'UPDATE attendance SET settlement_id=? WHERE id IN ({placeholders})', [s['id']] + chosen_ids)
            dates = [r['work_date'] for r in chosen]
            c.execute('UPDATE settlements SET from_date=?, to_date=? WHERE id=?', (min(dates), max(dates), s['id']))


def _next_owner_code(c):
    """Generate the next unique OWN-### code for newly added construction owners."""
    rows = c.execute("SELECT code FROM owners WHERE code LIKE 'OWN-%'").fetchall()
    max_num = 0
    for r in rows:
        m = re.fullmatch(r'OWN-(\d+)', (r['code'] or '').strip(), re.IGNORECASE)
        if m:
            max_num = max(max_num, int(m.group(1)))
    num = max_num + 1
    while c.execute('SELECT 1 FROM owners WHERE code=?', (f'OWN-{num:03d}',)).fetchone():
        num += 1
    return f'OWN-{num:03d}'


def _next_worker_code(c, owner_id):
    """Generate the next unique CW-### code scoped to an owner."""
    rows = c.execute("SELECT code FROM workers WHERE owner_id=? AND code LIKE 'CW-%'", (owner_id,)).fetchall()
    max_num = 0
    for r in rows:
        m = re.fullmatch(r'CW-(\d+)', (r['code'] or '').strip(), re.IGNORECASE)
        if m:
            max_num = max(max_num, int(m.group(1)))
    num = max_num + 1
    while c.execute('SELECT 1 FROM workers WHERE owner_id=? AND code=?', (owner_id, f'CW-{num:03d}')).fetchone():
        num += 1
    return f'CW-{num:03d}'


def init_db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    try:
        c.execute('PRAGMA foreign_keys=ON')
        c.executescript('''
            CREATE TABLE IF NOT EXISTS owners(
                id INTEGER PRIMARY KEY,
                code TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                owner_name TEXT NOT NULL,
                phone TEXT,
                location TEXT,
                active INTEGER DEFAULT 1,
                created_at TEXT NOT NULL,
                deactivate_after TEXT
            );
            CREATE TABLE IF NOT EXISTS owner_settings(
                owner_id INTEGER NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY(owner_id, key),
                FOREIGN KEY(owner_id) REFERENCES owners(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS app_settings(
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
        ''')

        users_row = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
        workers_row = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='workers'").fetchone()

        if not users_row or not workers_row:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS users(
                    id INTEGER PRIMARY KEY,
                    username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('developer','owner','worker')),
                    owner_id INTEGER,
                    phone TEXT,
                    FOREIGN KEY(owner_id) REFERENCES owners(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS workers(
                    id INTEGER PRIMARY KEY,
                    owner_id INTEGER NOT NULL,
                    user_id INTEGER,
                    code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    job TEXT NOT NULL,
                    phone TEXT,
                    wage REAL NOT NULL,
                    photo TEXT,
                    active INTEGER DEFAULT 1,
                    UNIQUE(owner_id, code),
                    FOREIGN KEY(owner_id) REFERENCES owners(id) ON DELETE CASCADE,
                    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS settlements(
                    id INTEGER PRIMARY KEY,
                    worker_id INTEGER NOT NULL,
                    period TEXT NOT NULL,
                    settlement_date TEXT NOT NULL,
                    days REAL NOT NULL,
                    salary REAL NOT NULL,
                    from_date TEXT,
                    to_date TEXT,
                    FOREIGN KEY(worker_id) REFERENCES workers(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS attendance(
                    id INTEGER PRIMARY KEY,
                    worker_id INTEGER NOT NULL,
                    work_date TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('Present','Half-day','Absent')),
                    settlement_id INTEGER,
                    UNIQUE(worker_id,work_date),
                    FOREIGN KEY(worker_id) REFERENCES workers(id) ON DELETE CASCADE,
                    FOREIGN KEY(settlement_id) REFERENCES settlements(id) ON DELETE SET NULL
                );
                CREATE TABLE IF NOT EXISTS otp_tokens(
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    otp TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used INTEGER DEFAULT 0,
                    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
                );
            ''')
        else:
            # Migrate legacy single-owner schema cleanly if needed
            users_sql = (users_row['sql'] or '').upper()
            worker_cols = {r['name'] for r in c.execute('PRAGMA table_info(workers)').fetchall()}
            user_cols = {r['name'] for r in c.execute('PRAGMA table_info(users)').fetchall()}
            needs_migration = (
                "'ADMIN'" in users_sql
                or 'owner_id' not in worker_cols
                or 'user_id' not in worker_cols
                or 'owner_id' not in user_cols
            )
            if needs_migration:
                existing_owner = c.execute('SELECT id FROM owners ORDER BY id LIMIT 1').fetchone()
                if existing_owner:
                    default_owner_id = existing_owner['id']
                else:
                    old_admin = c.execute("SELECT * FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
                    admin_phone = old_admin['phone'] if (old_admin and 'phone' in old_admin.keys()) else None
                    cur = c.execute(
                        'INSERT INTO owners(code, name, owner_name, phone, location, active, created_at) VALUES(?,?,?,?,?,1,?)',
                        ('OWN-001', 'Viswakarma Constructions', 'Administrator', admin_phone, '', date.today().isoformat()),
                    )
                    default_owner_id = cur.lastrowid

                worker_to_user = {}
                if 'worker_id' in user_cols:
                    for r in c.execute('SELECT id, worker_id FROM users WHERE worker_id IS NOT NULL').fetchall():
                        worker_to_user[r['worker_id']] = r['id']

                old_worker_phones = {
                    r['id']: r['phone']
                    for r in c.execute('SELECT id, phone FROM workers').fetchall()
                }

                c.commit()
                c.execute('PRAGMA foreign_keys=OFF')

                c.execute('''CREATE TABLE users_new(
                    id INTEGER PRIMARY KEY,
                    username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('developer','owner','worker')),
                    owner_id INTEGER,
                    phone TEXT,
                    FOREIGN KEY(owner_id) REFERENCES owners(id) ON DELETE CASCADE
                )''')
                for u in c.execute('SELECT * FROM users').fetchall():
                    u_keys = set(u.keys())
                    old_role = u['role']
                    new_role = 'owner' if old_role == 'admin' else old_role
                    new_owner_id = default_owner_id if new_role == 'owner' else (u['owner_id'] if 'owner_id' in u_keys else None)
                    u_phone = u['phone'] if 'phone' in u_keys else None
                    if not u_phone and new_role == 'worker' and 'worker_id' in u_keys and u['worker_id']:
                        u_phone = old_worker_phones.get(u['worker_id'])
                    c.execute(
                        'INSERT INTO users_new(id, username, password_hash, role, owner_id, phone) VALUES(?,?,?,?,?,?)',
                        (u['id'], u['username'], u['password_hash'], new_role, new_owner_id, u_phone),
                    )
                c.execute('DROP TABLE users')
                c.execute('ALTER TABLE users_new RENAME TO users')

                c.execute('''CREATE TABLE workers_new(
                    id INTEGER PRIMARY KEY,
                    owner_id INTEGER NOT NULL,
                    user_id INTEGER,
                    code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    job TEXT NOT NULL,
                    phone TEXT,
                    wage REAL NOT NULL,
                    photo TEXT,
                    active INTEGER DEFAULT 1,
                    UNIQUE(owner_id, code),
                    FOREIGN KEY(owner_id) REFERENCES owners(id) ON DELETE CASCADE,
                    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
                )''')
                for w in c.execute('SELECT * FROM workers').fetchall():
                    w_keys = set(w.keys())
                    w_owner_id = w['owner_id'] if ('owner_id' in w_keys and w['owner_id']) else default_owner_id
                    w_user_id = w['user_id'] if 'user_id' in w_keys else worker_to_user.get(w['id'])
                    c.execute(
                        'INSERT INTO workers_new(id, owner_id, user_id, code, name, job, phone, wage, photo, active) VALUES(?,?,?,?,?,?,?,?,?,?)',
                        (w['id'], w_owner_id, w_user_id, w['code'], w['name'], w['job'], w['phone'], w['wage'], w['photo'], w['active']),
                    )
                c.execute('DROP TABLE workers')
                c.execute('ALTER TABLE workers_new RENAME TO workers')
                c.commit()
                c.execute('PRAGMA foreign_keys=ON')

            # Ensure settlements / attendance columns are up to date
            settle_sql_row = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='settlements'").fetchone()
            settle_sql = (settle_sql_row['sql'] or '').upper() if settle_sql_row else ''
            if 'UNIQUE' in settle_sql:
                c.commit()
                c.execute('PRAGMA foreign_keys=OFF')
                c.execute('''CREATE TABLE settlements_new(
                    id INTEGER PRIMARY KEY,
                    worker_id INTEGER NOT NULL,
                    period TEXT NOT NULL,
                    settlement_date TEXT NOT NULL,
                    days REAL NOT NULL,
                    salary REAL NOT NULL,
                    from_date TEXT,
                    to_date TEXT,
                    FOREIGN KEY(worker_id) REFERENCES workers(id) ON DELETE CASCADE
                )''')
                existing_cols = {r['name'] for r in c.execute('PRAGMA table_info(settlements)').fetchall()}
                from_expr = 'from_date' if 'from_date' in existing_cols else 'NULL'
                to_expr = 'to_date' if 'to_date' in existing_cols else 'NULL'
                c.execute(f'''INSERT INTO settlements_new(id, worker_id, period, settlement_date, days, salary, from_date, to_date)
                              SELECT id, worker_id, period, settlement_date, days, salary, {from_expr}, {to_expr} FROM settlements''')
                c.execute('DROP TABLE settlements')
                c.execute('ALTER TABLE settlements_new RENAME TO settlements')
                c.commit()
                c.execute('PRAGMA foreign_keys=ON')
            else:
                settle_cols = {r['name'] for r in c.execute('PRAGMA table_info(settlements)').fetchall()}
                if 'from_date' not in settle_cols:
                    c.execute('ALTER TABLE settlements ADD COLUMN from_date TEXT')
                if 'to_date' not in settle_cols:
                    c.execute('ALTER TABLE settlements ADD COLUMN to_date TEXT')

            att_cols = {r['name'] for r in c.execute('PRAGMA table_info(attendance)').fetchall()}
            if 'settlement_id' not in att_cols:
                c.execute('ALTER TABLE attendance ADD COLUMN settlement_id INTEGER REFERENCES settlements(id) ON DELETE SET NULL')

        _backfill_settlement_links(c)

        owner_cols = {r['name'] for r in c.execute('PRAGMA table_info(owners)').fetchall()}
        if 'deactivate_after' not in owner_cols:
            c.execute('ALTER TABLE owners ADD COLUMN deactivate_after TEXT')
        _sync_expired_owners(c)

        if not c.execute("SELECT id FROM users WHERE role='developer'").fetchone():
            c.execute(
                'INSERT INTO users(username,password_hash,role,phone) VALUES(?,?,?,?)',
                (
                    os.getenv('DEV_USERNAME', 'developer'),
                    generate_password_hash(os.getenv('DEV_PASSWORD', 'DevPassword123')),
                    'developer',
                    os.getenv('DEV_PHONE', '').strip() or None,
                ),
            )
        elif os.getenv('DEV_PHONE', '').strip():
            dev_row = c.execute("SELECT id, phone FROM users WHERE role='developer' ORDER BY id LIMIT 1").fetchone()
            if dev_row and not dev_row['phone']:
                c.execute('UPDATE users SET phone=? WHERE id=?', (os.getenv('DEV_PHONE', '').strip(), dev_row['id']))

        c.commit()
    finally:
        c.close()


def _sync_expired_owners(c):
    """Automatically deactivate construction owners whose deactivate_after date has passed."""
    today_iso = date.today().isoformat()
    c.execute(
        "UPDATE owners SET active=0 WHERE active=1 AND trim(COALESCE(deactivate_after, '')) <> '' AND deactivate_after < ?",
        (today_iso,),
    )


def protect(*roles):
    def deco(fn):
        @wraps(fn)
        def wrapped(*a, **kw):
            uid = session.get('user_id')
            role = session.get('role')
            if not uid:
                return redirect(url_for('login'))
            if role not in roles:
                abort(403)
            if role == 'developer' and not session.get('dev_otp_verified'):
                session.clear()
                flash('Developer login requires OTP verification.', 'warning')
                return redirect(url_for('login'))
            with conn() as c:
                _sync_expired_owners(c)
                u = c.execute('SELECT * FROM users WHERE id=? AND role=?', (uid, role)).fetchone()
                if not u:
                    session.clear()
                    flash('Your session is no longer valid. Please sign in again.', 'warning')
                    return redirect(url_for('login'))
                if role == 'owner':
                    owner = c.execute('SELECT * FROM owners WHERE id=?', (u['owner_id'],)).fetchone()
                    if not owner or not owner['active']:
                        session.clear()
                        flash('Your construction owner account is deactivated. Contact the developer.', 'danger')
                        return redirect(url_for('login'))
                    session['owner_id'] = owner['id']
                    session['owner_name'] = owner['name']
            return fn(*a, **kw)
        return wrapped
    return deco


def valid_period(p):
    try:
        datetime.strptime(p, '%Y-%m')
        return True
    except (ValueError, TypeError):
        return False


def calc(c, wid, period):
    w = c.execute('SELECT * FROM workers WHERE id=?', (wid,)).fetchone()
    if not w:
        return 0, 0, 0, 0, 0
    rows = c.execute(
        'SELECT status,COUNT(*) n FROM attendance WHERE worker_id=? AND substr(work_date,1,7)=? GROUP BY status',
        (wid, period),
    ).fetchall()
    d = {r['status']: r['n'] for r in rows}
    p, h, a = d.get('Present', 0), d.get('Half-day', 0), d.get('Absent', 0)
    days = p + h * 0.5
    return p, h, a, days, days * w['wage']


def calc_unsettled(c, wid, period):
    w = c.execute('SELECT * FROM workers WHERE id=?', (wid,)).fetchone()
    if not w:
        return 0, 0, 0, 0.0, 0.0, None, None
    rows = c.execute(
        'SELECT work_date, status FROM attendance WHERE worker_id=? AND substr(work_date,1,7)=? AND settlement_id IS NULL ORDER BY work_date ASC',
        (wid, period),
    ).fetchall()
    if not rows:
        return 0, 0, 0, 0.0, 0.0, None, None
    p = sum(1 for r in rows if r['status'] == 'Present')
    h = sum(1 for r in rows if r['status'] == 'Half-day')
    a = sum(1 for r in rows if r['status'] == 'Absent')
    days = p + h * 0.5
    return p, h, a, days, days * w['wage'], rows[0]['work_date'], rows[-1]['work_date']


def _parse_sms_rows(rows, use_env=True):
    env_url = os.getenv('SMS_GATEWAY_URL', '').strip() if use_env else ''
    default_mode = 'generic' if (env_url and not rows.get('sms_gateway_mode')) else 'traccar'
    mode = (rows.get('sms_gateway_mode') or (os.getenv('SMS_GATEWAY_MODE', default_mode) if use_env else 'traccar')).strip().lower()
    if mode not in SMS_GATEWAY_MODES:
        mode = 'traccar'
    return {
        'mode': mode,
        'url': (rows.get('sms_gateway_url') if 'sms_gateway_url' in rows else env_url).strip(),
        'token': (rows.get('sms_gateway_token') if 'sms_gateway_token' in rows else (os.getenv('SMS_GATEWAY_TOKEN', '') if use_env else '')).strip(),
        'username': (rows.get('sms_gateway_user') if 'sms_gateway_user' in rows else (os.getenv('SMS_GATEWAY_USER', '') if use_env else '')).strip(),
        'password': (rows.get('sms_gateway_pass') if 'sms_gateway_pass' in rows else (os.getenv('SMS_GATEWAY_PASS', '') if use_env else '')).strip(),
        'country_code': (rows.get('sms_country_code') or (os.getenv('SMS_COUNTRY_CODE', '+91') if use_env else '+91')).strip() or '+91',
        'sim_slot': (rows.get('sms_sim_slot') if 'sms_sim_slot' in rows else (os.getenv('SMS_SIM_SLOT', '') if use_env else '')).strip(),
    }


def get_sms_config():
    with conn() as c:
        global_rows = {r['key']: r['value'] for r in c.execute('SELECT key, value FROM app_settings').fetchall()}
    return _parse_sms_rows(global_rows, use_env=True)


def save_sms_config(cfg):
    with conn() as c:
        for k, v in cfg.items():
            c.execute(
                'INSERT INTO app_settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (k, v),
            )


def normalize_phone_digits(phone):
    digits = re.sub(r'\D', '', phone or '')
    if len(digits) > 10:
        return digits[-10:]
    return digits


def format_sms_phone(phone, country_code='+91'):
    raw = re.sub(r'[\s\-()]', '', (phone or '').strip())
    if not raw:
        return ''
    if raw.startswith('+'):
        return raw
    digits = re.sub(r'\D', '', raw)
    if digits.startswith('0') and len(digits) == 11:
        digits = digits[1:]
    cc = country_code if country_code.startswith('+') else ('+' + re.sub(r'\D', '', country_code))
    if len(digits) == 10 and cc and cc != '+':
        return f'{cc}{digits}'
    return raw


def generate_otp():
    return ''.join(random.choices(string.digits, k=6))


def store_otp(user_id, purpose):
    otp = generate_otp()
    expires = (datetime.utcnow() + timedelta(minutes=OTP_EXPIRY_MINUTES)).strftime('%Y-%m-%dT%H:%M:%S')
    with conn() as c:
        c.execute('UPDATE otp_tokens SET used=1 WHERE user_id=? AND purpose=? AND used=0', (user_id, purpose))
        c.execute('INSERT INTO otp_tokens(user_id,otp,purpose,expires_at) VALUES(?,?,?,?)', (user_id, otp, purpose, expires))
    return otp


def send_sms(phone, message):
    cfg = get_sms_config()
    url = cfg['url']
    if not url:
        raise RuntimeError('Android SIM Gateway URL is not configured')
    to_phone = format_sms_phone(phone, cfg['country_code'])
    if not to_phone:
        raise ValueError('Recipient phone number is empty')

    headers = {'Content-Type': 'application/json', 'Accept': 'application/json', 'User-Agent': 'ConstructionPro/1.0'}
    mode = cfg['mode']
    if mode == 'smsgate':
        body = {
            'textMessage': {'text': message},
            'phoneNumbers': [to_phone],
        }
        if cfg['sim_slot'] in ('1', '2'):
            body['simNumber'] = int(cfg['sim_slot'])
        if cfg['username'] or cfg['password']:
            creds = base64.b64encode(f"{cfg['username']}:{cfg['password']}".encode('utf-8')).decode('ascii')
            headers['Authorization'] = f'Basic {creds}'
        elif cfg['token']:
            headers['Authorization'] = f"Bearer {cfg['token']}"
    elif mode == 'smsgateway_app':
        body = {'to': [to_phone], 'text': message, 'type': 'sms'}
        if cfg['sim_slot'] in ('1', '2'):
            body['simSlot'] = int(cfg['sim_slot'])
        if cfg['token']:
            headers['Authorization'] = f"Bearer {cfg['token']}"
    elif mode == 'traccar':
        body = {'to': to_phone, 'message': message}
        if cfg['sim_slot'] in ('1', '2'):
            body['slot'] = int(cfg['sim_slot']) - 1
        if cfg['token']:
            headers['Authorization'] = cfg['token']
    else:
        body = {'to': to_phone, 'message': message}
        if cfg['token']:
            headers['Authorization'] = f"Bearer {cfg['token']}"

    payload = json.dumps(body).encode('utf-8')
    req = Request(url, data=payload, headers=headers, method='POST')
    with urlopen(req, timeout=12) as response:
        if not 200 <= response.status < 300:
            raise OSError(f'SMS gateway returned HTTP {response.status}')


def invalidate_otp(user_id, purpose):
    with conn() as c:
        c.execute('UPDATE otp_tokens SET used=1 WHERE user_id=? AND purpose=? AND used=0', (user_id, purpose))


def verify_otp(user_id, otp_input, purpose):
    with conn() as c:
        row = c.execute(
            'SELECT * FROM otp_tokens WHERE user_id=? AND otp=? AND purpose=? AND used=0 ORDER BY id DESC LIMIT 1',
            (user_id, otp_input.strip(), purpose),
        ).fetchone()
        if not row:
            return False
        if datetime.utcnow() > datetime.strptime(row['expires_at'], '%Y-%m-%dT%H:%M:%S'):
            return False
        c.execute('UPDATE otp_tokens SET used=1 WHERE id=?', (row['id'],))
    return True


def _send_dev_login_otp(user_id):
    """Generate and send a 6-digit Developer login OTP to DEV_LOGIN_OTP_PHONE. Returns (ok, error_msg)."""
    if not get_sms_config()['url']:
        return False, 'Android SIM SMS gateway is not configured. Cannot send Developer login OTP.'
    otp = store_otp(user_id, 'dev_login')
    try:
        send_sms(
            DEV_LOGIN_OTP_PHONE,
            f'{APP_BRAND}: Your Developer login OTP is {otp}. Valid for {OTP_EXPIRY_MINUTES} minutes. Do not share.',
        )
    except (HTTPError, URLError, OSError, RuntimeError, ValueError) as exc:
        app.logger.exception('Failed to send Developer login OTP by SMS')
        invalidate_otp(user_id, 'dev_login')
        return False, f'Could not send Developer login OTP to {mask_phone(DEV_LOGIN_OTP_PHONE)}: {exc}'
    return True, None


def get_user_phone(c, user_row):
    if not user_row:
        return None
    if user_row['phone'] and user_row['phone'].strip():
        return user_row['phone'].strip()
    if user_row['role'] == 'owner' and user_row['owner_id']:
        o = c.execute('SELECT phone FROM owners WHERE id=?', (user_row['owner_id'],)).fetchone()
        if o and o['phone'] and o['phone'].strip():
            return o['phone'].strip()
    if user_row['role'] == 'worker':
        w = c.execute(
            """SELECT w.phone FROM workers w
               JOIN owners o ON o.id=w.owner_id
               WHERE w.user_id=? AND w.active=1 AND o.active=1 AND trim(COALESCE(w.phone,'')) <> ''
               ORDER BY w.id LIMIT 1""",
            (user_row['id'],),
        ).fetchone()
        if w and w['phone'] and w['phone'].strip():
            return w['phone'].strip()
    return None


def find_user_by_phone(phone, role_filter=None):
    norm = normalize_phone_digits(phone)
    if not norm:
        return None
    with conn() as c:
        _sync_expired_owners(c)
        rows = c.execute(
            """SELECT u.*,
                COALESCE(
                    NULLIF(trim(u.phone), ''),
                    NULLIF(trim(o.phone), ''),
                    (SELECT NULLIF(trim(w.phone), '') FROM workers w JOIN owners wo ON wo.id=w.owner_id
                     WHERE w.user_id=u.id AND w.active=1 AND wo.active=1 AND trim(COALESCE(w.phone,'')) <> ''
                     ORDER BY w.id LIMIT 1)
                ) AS resolved_phone
               FROM users u
               LEFT JOIN owners o ON o.id = u.owner_id
               WHERE (
                   u.role = 'developer'
                   OR (u.role = 'owner' AND o.active = 1)
                   OR (u.role = 'worker' AND EXISTS(
                       SELECT 1 FROM workers w JOIN owners wo ON wo.id=w.owner_id
                       WHERE w.user_id=u.id AND w.active=1 AND wo.active=1
                   ))
               )
               ORDER BY u.id ASC"""
        ).fetchall()
        for r in rows:
            if role_filter and r['role'] != role_filter:
                continue
            if r['resolved_phone'] and normalize_phone_digits(r['resolved_phone']) == norm:
                return r
    return None


def mask_phone(phone):
    return '*' * len(phone[:-4]) + phone[-4:] if phone and len(phone) > 4 else (phone or 'N/A')


ICONS = {
    'building': "<path d='M3 21h18M5 21V7l8-4v18M19 21V11l-6-4M9 9v.01M9 12v.01M9 15v.01M9 18v.01'/>",
    'users': "<path d='M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2'/><circle cx='9' cy='7' r='4'/><path d='M22 21v-2a4 4 0 0 0-3-3.87'/><path d='M16 3.13a4 4 0 0 1 0 7.75'/>",
    'user': "<path d='M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2'/><circle cx='12' cy='7' r='4'/>",
    'check': "<path d='M20 6 9 17l-5-5'/>",
    'check_circle': "<circle cx='12' cy='12' r='10'/><path d='m9 12 2 2 4-4'/>",
    'wallet': "<path d='M19 7V4a1 1 0 0 0-1-1H5a2 2 0 0 0 0 4h15a1 1 0 0 1 1 1v4h-3a2 2 0 0 0 0 4h3a1 1 0 0 0 1-1v-2a1 1 0 0 0-1-1'/><path d='M3 5v14a2 2 0 0 0 2 2h15a1 1 0 0 0 1-1v-4'/>",
    'clock': "<circle cx='12' cy='12' r='10'/><polyline points='12 6 12 12 16 14'/>",
    'calendar': "<rect width='18' height='18' x='3' y='4' rx='2' ry='2'/><line x1='16' x2='16' y1='2' y2='6'/><line x1='8' x2='8' y1='2' y2='6'/><line x1='3' x2='21' y1='10' y2='10'/>",
    'plus': "<path d='M5 12h14'/><path d='M12 5v14'/>",
    'edit': "<path d='M12 20h9'/><path d='M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z'/>",
    'trash': "<path d='M3 6h18'/><path d='M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6'/><path d='M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2'/>",
    'lock': "<rect width='18' height='11' x='3' y='11' rx='2' ry='2'/><path d='M7 11V7a5 5 0 0 1 10 0v4'/>",
    'key': "<circle cx='7.5' cy='15.5' r='5.5'/><path d='m21 2-9.6 9.6'/><path d='m15.5 7.5 3 3L22 7l-3-3'/>",
    'phone': "<rect width='14' height='20' x='5' y='2' rx='2' ry='2'/><path d='M12 18h.01'/>",
    'download': "<path d='M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4'/><polyline points='7 10 12 15 17 10'/><line x1='12' x2='12' y1='15' y2='3'/>",
    'arrow_right': "<path d='M5 12h14'/><path d='m12 5 7 7-7 7'/>",
    'arrow_left': "<path d='m12 19-7-7 7-7'/><path d='M19 12H5'/>",
    'shield': "<path d='M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10'/>",
    'search': "<circle cx='11' cy='11' r='8'/><path d='m21 21-4.3-4.3'/>",
    'settings': "<path d='M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z'/><circle cx='12' cy='12' r='3'/>",
    'send': "<path d='m22 2-7 20-4-9-9-4Z'/><path d='M22 2 11 13'/>",
    'logout': "<path d='M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4'/><polyline points='16 17 21 12 16 7'/><line x1='21' x2='9' y1='12' y2='12'/>",
    'layers': "<polygon points='12 2 2 7 12 12 22 7 12 2'/><polyline points='2 17 12 22 22 17'/><polyline points='2 12 12 17 22 12'/>",
    'grid': "<rect width='7' height='7' x='3' y='3' rx='1'/><rect width='7' height='7' x='14' y='3' rx='1'/><rect width='7' height='7' x='14' y='14' rx='1'/><rect width='7' height='7' x='3' y='14' rx='1'/>",
    'message': "<path d='M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z'/>",
    'eye': "<path d='M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z'/><circle cx='12' cy='12' r='3'/>",
}


@app.template_filter('dmy')
def fmt_dmy(val):
    """Format an ISO YYYY-MM-DD date string as DD/MM/YYYY for UI display."""
    if not val:
        return val or ''
    s = str(val).strip()
    try:
        return datetime.strptime(s[:10], '%Y-%m-%d').strftime('%d/%m/%Y')
    except ValueError:
        return s


def ui_icon(name, size=16):
    body = ICONS.get(name, ICONS['grid'])
    return (
        f"<svg width='{size}' height='{size}' viewBox='0 0 24 24' fill='none' "
        f"stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>{body}</svg>"
    )


BASE = """<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name='theme-color' content='#f59e0b'><meta name='apple-mobile-web-app-capable' content='yes'><meta name='apple-mobile-web-app-status-bar-style' content='black-translucent'><meta name='apple-mobile-web-app-title' content='{{app_brand}}'><title>{% block title %}{{app_brand}}{% endblock %}</title><link rel='manifest' href='{{url_for("pwa_manifest")}}'><link rel='icon' type='image/png' sizes='192x192' href='{{url_for("static",filename="icon-192.png")}}'><link rel='apple-touch-icon' href='{{url_for("static",filename="apple-touch-icon.png")}}'><link href='https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css' rel='stylesheet'><link href='{{url_for('static',filename='style.css',v='9')}}' rel='stylesheet'></head><body><nav class='navbar navbar-expand-lg navbar-dark topbar'><div class='container-fluid px-3 px-lg-4'><a class='navbar-brand fw-bold' href='{{url_for('home')}}'><span class='brandmark'>{{ui_icon('building', 18)|safe}}</span> <span class='brand-text'>{% if session.get('role')=='owner' and session.get('owner_name') %}{{session.get('owner_name')}}{% else %}{{app_brand}}{% endif %}</span></a>{% if session.get('user_id') %}<div class='d-flex d-lg-none align-items-center gap-2'><button type='button' class='nav-action-btn pwa-install-btn' data-pwa-install aria-label='Install App' title='Download App'>{{ui_icon('download', 15)|safe}}</button><span class='role-badge'>{{session.get('role')}}</span>{% if session.get('role')=='owner' %}<a class='nav-action-btn' href='{{url_for('owner_account')}}' aria-label='Account'>{{ui_icon('settings', 15)|safe}}</a>{% elif session.get('role')=='developer' %}<a class='nav-action-btn' href='{{url_for('developer_account')}}' aria-label='Account'>{{ui_icon('settings', 15)|safe}}</a>{% endif %}<form method='post' action='{{url_for('logout')}}' class='m-0'><button class='nav-action-btn' aria-label='Sign out'>{{ui_icon('logout', 15)|safe}}</button></form></div><div class='collapse navbar-collapse d-none d-lg-flex' id='nav'><div class='navbar-nav me-auto'>{% if session.get('role')=='developer' %}<a class='nav-link {% if request.endpoint in ("developer_home","edit_owner") %}active{% endif %}' href='{{url_for('developer_home')}}'>{{ui_icon('layers', 15)|safe}} Construction Owners</a><a class='nav-link {% if request.endpoint=="add_owner" %}active{% endif %}' href='{{url_for('add_owner')}}'>{{ui_icon('plus', 15)|safe}} Add Owner</a><a class='nav-link {% if request.endpoint=="developer_sms_settings" %}active{% endif %}' href='{{url_for('developer_sms_settings')}}'>{{ui_icon('message', 15)|safe}} SMS Gateway</a>{% elif session.get('role')=='owner' %}<a class='nav-link {% if request.endpoint=="owner_home" %}active{% endif %}' href='{{url_for('owner_home')}}'>{{ui_icon('grid', 15)|safe}} Dashboard</a><a class='nav-link {% if request.endpoint in ("add_worker","edit_worker") %}active{% endif %}' href='{{url_for('add_worker')}}'>{{ui_icon('plus', 15)|safe}} Add worker</a><a class='nav-link {% if request.endpoint=="attendance" %}active{% endif %}' href='{{url_for('attendance')}}'>{{ui_icon('calendar', 15)|safe}} Attendance</a><a class='nav-link {% if request.endpoint=="settlements" %}active{% endif %}' href='{{url_for('settlements')}}'>{{ui_icon('wallet', 15)|safe}} Settlements</a>{% else %}<a class='nav-link {% if request.endpoint=="worker_home" %}active{% endif %}' href='{{url_for('worker_home')}}'>{{ui_icon('building', 15)|safe}} My Constructions</a>{% endif %}</div><div class='nav-user-bar'><button type='button' class='nav-action-btn pwa-install-btn' data-pwa-install>{{ui_icon('download', 14)|safe}} Install App</button><span class='user-chip'><span class='role-badge'>{{session.get('role')}}</span><span>{{session.get('username')}}</span></span>{% if session.get('role')=='developer' %}<a class='nav-action-btn' href='{{url_for('developer_account')}}'>{{ui_icon('settings', 14)|safe}} Account</a>{% elif session.get('role')=='owner' %}<a class='nav-action-btn' href='{{url_for('owner_account')}}'>{{ui_icon('settings', 14)|safe}} Account</a>{% endif %}<a class='nav-action-btn warn' href='{{url_for('change_password')}}'>{{ui_icon('lock', 14)|safe}} Password</a><form method='post' action='{{url_for('logout')}}' class='m-0'><button class='nav-action-btn'>{{ui_icon('logout', 14)|safe}} Sign out</button></form></div></div>{% else %}<div class='ms-auto d-flex align-items-center gap-2'><button type='button' class='nav-action-btn pwa-install-btn' data-pwa-install>{{ui_icon('download', 14)|safe}} Install App</button></div>{% endif %}</div></nav><main class='container-fluid page px-3 px-lg-4'>{% with ms=get_flashed_messages(with_categories=true) %}{% for cat,msg in ms %}<div class='alert alert-{{cat}} alert-dismissible fade show'>{{msg}}<button class='btn-close' data-bs-dismiss='alert'></button></div>{% endfor %}{% endwith %}{% block body %}{% endblock %}</main><footer class='footer'><div>{% if session.get('role')=='owner' and session.get('owner_name') %}{{session.get('owner_name')}} <span>· Powered by {{app_brand}}</span>{% else %}{{app_brand}} <span>· Multi-owner construction workforce platform</span>{% endif %}</div><span>Workforce · Attendance · Settlements</span></footer>{% if session.get('user_id') %}<nav class='mobile-bottom-nav d-lg-none' aria-label='Mobile navigation'>{% if session.get('role')=='developer' %}<a class='mbn-item {% if request.endpoint in ("developer_home","edit_owner") %}active{% endif %}' href='{{url_for('developer_home')}}'>{{ui_icon('layers', 19)|safe}}<span>Owners</span></a><a class='mbn-item {% if request.endpoint=="add_owner" %}active{% endif %}' href='{{url_for('add_owner')}}'>{{ui_icon('plus', 19)|safe}}<span>Add Owner</span></a><a class='mbn-item {% if request.endpoint=="developer_sms_settings" %}active{% endif %}' href='{{url_for('developer_sms_settings')}}'>{{ui_icon('message', 19)|safe}}<span>SMS</span></a><a class='mbn-item {% if request.endpoint in ("developer_account","change_password") %}active{% endif %}' href='{{url_for('developer_account')}}'>{{ui_icon('settings', 19)|safe}}<span>Account</span></a>{% elif session.get('role')=='owner' %}<a class='mbn-item {% if request.endpoint=="owner_home" %}active{% endif %}' href='{{url_for('owner_home')}}'>{{ui_icon('grid', 19)|safe}}<span>Home</span></a><a class='mbn-item {% if request.endpoint in ("add_worker","edit_worker") %}active{% endif %}' href='{{url_for('add_worker')}}'>{{ui_icon('plus', 19)|safe}}<span>Worker</span></a><a class='mbn-item {% if request.endpoint=="attendance" %}active{% endif %}' href='{{url_for('attendance')}}'>{{ui_icon('calendar', 19)|safe}}<span>Attend</span></a><a class='mbn-item {% if request.endpoint=="settlements" %}active{% endif %}' href='{{url_for('settlements')}}'>{{ui_icon('wallet', 19)|safe}}<span>Settle</span></a><a class='mbn-item {% if request.endpoint in ("owner_account","change_password") %}active{% endif %}' href='{{url_for('owner_account')}}'>{{ui_icon('settings', 19)|safe}}<span>Account</span></a>{% else %}<a class='mbn-item {% if request.endpoint=="worker_home" %}active{% endif %}' href='{{url_for('worker_home')}}'>{{ui_icon('building', 19)|safe}}<span>Sites</span></a><a class='mbn-item {% if request.endpoint=="change_password" %}active{% endif %}' href='{{url_for('change_password')}}'>{{ui_icon('lock', 19)|safe}}<span>Password</span></a>{% endif %}</nav>{% endif %}<div class='modal fade' id='pwaInstallModal' tabindex='-1' aria-hidden='true'><div class='modal-dialog modal-dialog-centered'><div class='modal-content pwa-modal-content'><div class='modal-header border-0 pb-1'><h5 class='modal-title d-flex align-items-center gap-2'>{{ui_icon('download', 18)|safe}} Download {{app_brand}} App</h5><button type='button' class='btn-close btn-close-white' data-bs-dismiss='modal' aria-label='Close'></button></div><div class='modal-body pt-2'><p class='muted small mb-3'>Install {{app_brand}} directly from Google Chrome onto your phone or laptop for full-screen app access from your Home Screen or Desktop.</p><div id='pwaDirectPromptRow' class='mb-3' hidden><button type='button' id='pwaModalInstallTrigger' class='btn btn-primary w-100'>{{ui_icon('download', 16)|safe}} Install {{app_brand}} Now</button></div><div class='pwa-guide-card mb-2'><div class='pwa-guide-title'>Android Mobile (Google Chrome)</div><div class='pwa-guide-step'>Tap the <b>⋮</b> menu at top-right → select <b>Install app</b> or <b>Add to Home screen</b>.</div></div><div class='pwa-guide-card mb-2'><div class='pwa-guide-title'>Laptop / Desktop (Google Chrome or Edge)</div><div class='pwa-guide-step'>Click the <b>Install icon</b> in the right side of the address bar, or open <b>⋮ → Cast, save, and share → Install {{app_brand}}</b>.</div></div><div class='pwa-guide-card'><div class='pwa-guide-title'>iPhone / iPad (Safari)</div><div class='pwa-guide-step'>Tap the <b>Share</b> icon at the bottom → select <b>Add to Home Screen</b>.</div></div></div></div></div></div><script src='https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js'></script><script>
function initWorkerSearch(opts) {
  const input = document.getElementById(opts.inputId);
  if (!input) return;
  const clearBtn = opts.clearId ? document.getElementById(opts.clearId) : null;
  const targets = opts.targets || [];

  function applyFilter() {
    const raw = (input.value || '').trim();
    const terms = raw.toLowerCase().split(/\\s+/).filter(Boolean);
    for (const t of targets) {
      const rows = Array.from(document.querySelectorAll(t.rowSelector));
      const countEl = t.countId ? document.getElementById(t.countId) : null;
      const noMatch = t.noMatchId ? document.getElementById(t.noMatchId) : null;
      const noMatchQuery = t.noMatchQueryId ? document.getElementById(t.noMatchQueryId) : null;
      let visible = 0;
      for (const row of rows) {
        const hay = row.dataset.search || '';
        const match = terms.every((term) => hay.includes(term));
        row.hidden = !match;
        if (match) visible += 1;
      }
      if (countEl) {
        if (rows.length > 0 && raw) {
          countEl.textContent = visible + ' of ' + rows.length;
          countEl.hidden = false;
        } else {
          countEl.hidden = true;
        }
      }
      if (noMatch) {
        noMatch.hidden = !(rows.length > 0 && raw && visible === 0);
        if (noMatchQuery) noMatchQuery.textContent = raw;
      }
    }
    if (clearBtn) clearBtn.hidden = !raw;
  }

  input.addEventListener('input', applyFilter);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') e.preventDefault();
  });
  if (clearBtn) {
    clearBtn.addEventListener('click', () => {
      input.value = '';
      applyFilter();
      input.focus();
    });
  }
  applyFilter();
}

(function animateStatValues() {
  if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const nodes = document.querySelectorAll('.stat-value');
  nodes.forEach((el, idx) => {
    const raw = (el.textContent || '').trim();
    const m = raw.match(/^([^0-9-]*)(-?[0-9][0-9,]*(\\.[0-9]+)?)(.*)$/);
    if (!m) return;
    const prefix = m[1] || '';
    const numStr = m[2];
    const decimals = m[3] ? (m[3].length - 1) : 0;
    const suffix = m[4] || '';
    const hasComma = numStr.includes(',');
    const target = parseFloat(numStr.replace(/,/g, ''));
    if (!isFinite(target) || target === 0) return;
    const duration = 680 + idx * 90;
    const start = performance.now();
    function tick(now) {
      const p = Math.min(1, (now - start) / duration);
      const eased = 1 - Math.pow(1 - p, 3);
      const current = target * eased;
      let formatted = current.toFixed(decimals);
      if (hasComma) {
        const parts = formatted.split('.');
        parts[0] = Number(parts[0]).toLocaleString('en-US');
        formatted = parts.join('.');
      }
      el.textContent = prefix + formatted + suffix;
      if (p < 1) {
        requestAnimationFrame(tick);
      } else {
        el.textContent = raw;
      }
    }
    requestAnimationFrame(tick);
  });
})();

(function initDmyDateInputs() {
  const inputs = document.querySelectorAll('input[type="date"]');
  inputs.forEach((input) => {
    if (input.dataset.dmyReady) return;
    input.dataset.dmyReady = '1';
    const isSmall = input.classList.contains('form-control-sm');
    const wrap = document.createElement('div');
    wrap.className = 'date-dmy-wrap' + (isSmall ? ' date-dmy-sm' : '');
    const display = document.createElement('div');
    display.className = 'form-control date-dmy-display' + (isSmall ? ' form-control-sm' : '');
    display.setAttribute('aria-hidden', 'true');
    const textEl = document.createElement('span');
    textEl.className = 'date-dmy-text';
    const iconWrap = document.createElement('span');
    iconWrap.className = 'date-dmy-icon';
    iconWrap.innerHTML = "<svg width='15' height='15' viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><rect width='18' height='18' x='3' y='4' rx='2' ry='2'/><line x1='16' x2='16' y1='2' y2='6'/><line x1='8' x2='8' y1='2' y2='6'/><line x1='3' x2='21' y1='10' y2='10'/></svg>";
    display.appendChild(textEl);
    display.appendChild(iconWrap);

    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(display);
    wrap.appendChild(input);
    input.classList.add('date-dmy-native');

    function sync() {
      const v = (input.value || '').trim();
      const parts = v.split('-');
      if (parts.length === 3 && parts[0].length === 4) {
        textEl.textContent = parts[2] + '/' + parts[1] + '/' + parts[0];
        textEl.classList.remove('is-empty');
      } else {
        textEl.textContent = 'dd/mm/yyyy';
        textEl.classList.add('is-empty');
      }
    }
    input.addEventListener('change', sync);
    input.addEventListener('input', sync);
    input.addEventListener('click', () => {
      try {
        if (typeof input.showPicker === 'function') input.showPicker();
      } catch (_) {}
    });
    sync();
  });
})();

(function initPwaInstall() {
  if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
    });
  }
  const btns = Array.from(document.querySelectorAll('[data-pwa-install]'));
  const modalEl = document.getElementById('pwaInstallModal');
  const directRow = document.getElementById('pwaDirectPromptRow');
  const directTrigger = document.getElementById('pwaModalInstallTrigger');
  let deferredPrompt = null;

  const isStandalone = () =>
    (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) ||
    window.navigator.standalone === true;

  function syncButtons() {
    const installed = isStandalone();
    btns.forEach((b) => { b.hidden = installed; });
    if (directRow) directRow.hidden = installed || !deferredPrompt;
  }

  async function triggerInstall() {
    if (deferredPrompt) {
      deferredPrompt.prompt();
      try {
        const res = await deferredPrompt.userChoice;
        if (res && res.outcome === 'accepted') {
          deferredPrompt = null;
          syncButtons();
          return;
        }
      } catch (_) {}
      deferredPrompt = null;
      syncButtons();
      return;
    }
    if (modalEl && window.bootstrap) {
      window.bootstrap.Modal.getOrCreateInstance(modalEl).show();
    }
  }

  window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault();
    deferredPrompt = e;
    syncButtons();
  });

  window.addEventListener('appinstalled', () => {
    deferredPrompt = null;
    btns.forEach((b) => { b.hidden = true; });
    if (modalEl && window.bootstrap) {
      const inst = window.bootstrap.Modal.getInstance(modalEl);
      if (inst) inst.hide();
    }
  });

  btns.forEach((b) => b.addEventListener('click', triggerInstall));
  if (directTrigger) directTrigger.addEventListener('click', triggerInstall);
  syncButtons();
})();
</script>{% block scripts %}{% endblock %}</body></html>"""
app.jinja_loader = DictLoader({'base.html': BASE})

LOGIN = """{% extends 'base.html' %}{% block title %}Sign in · {{app_brand}}{% endblock %}{% block body %}<div class='login-shell'><section class='hero'><div><div class='eyebrow'>{{ui_icon('layers', 12)|safe}} MULTI-OWNER WORKFORCE PLATFORM</div><h1>Every site.<br><span>Every worker.</span><br>Every payment.</h1><p>One precision workspace for construction owners, developer provisioning, and a unified worker portal across all sites.</p></div><div class='hero-points'><div class='hero-feature'><span class='hero-feature-icon'>{{ui_icon('layers', 16)|safe}}</span><div><b>Developer Console</b> · Provision &amp; manage construction owners</div></div><div class='hero-feature'><span class='hero-feature-icon'>{{ui_icon('building', 16)|safe}}</span><div><b>Owner Workspace</b> · Isolated workers, daily attendance &amp; settlements</div></div><div class='hero-feature'><span class='hero-feature-icon'>{{ui_icon('wallet', 16)|safe}}</span><div><b>Worker Portal</b> · Track stats &amp; PDF slips across every construction</div></div><div class='hero-feature'><span class='hero-feature-icon'>{{ui_icon('shield', 16)|safe}}</span><div><b>OTP Security</b> · Login via username or 10-digit mobile number</div></div></div></section><section class='login-card'><div class='logo'>{{ui_icon('building', 24)|safe}}</div><h2>Welcome back</h2><p class='muted'>Sign in with your Developer, Owner, or Worker credentials.</p><form method='post' class='mt-4'><label class='form-label'>Username or Phone Number</label><div class='input-group mb-1'><span class='input-group-text'>{{ui_icon('phone', 16)|safe}}</span><input name='username' class='form-control form-control-lg' autocomplete='username' required autofocus placeholder='Username or 10-digit phone'></div><div class='form-text mb-3' style='font-size:12px'>Use your assigned username or registered mobile number</div><label class='form-label'>Password</label><div class='input-group'><span class='input-group-text'>{{ui_icon('lock', 16)|safe}}</span><input type='password' id='pwdInput' name='password' class='form-control form-control-lg' autocomplete='current-password' required><button class='btn btn-outline-secondary' type='button' id='togglePwd' onclick='const i=document.getElementById("pwdInput");i.type=i.type==="password"?"text":"password";this.textContent=i.type==="password"?"Show":"Hide";'>Show</button></div><button class='btn btn-primary btn-lg w-100 mt-4 btn-arrow'>Sign in securely {{ui_icon('arrow_right', 16)|safe}}</button></form><div class='text-center mt-3'><a href='{{url_for("forgot_password")}}' class='d-inline-flex align-items-center gap-1' style='color:#fbbf24;font-size:13px;font-weight:700;text-decoration:none'>{{ui_icon('key', 14)|safe}} Forgot password? Reset via phone OTP</a></div><button type='button' class='btn btn-outline-primary w-100 mt-3 pwa-install-btn' data-pwa-install>{{ui_icon('download', 16)|safe}} Download App (Mobile &amp; Laptop)</button><div class='muted small mt-3 pt-3 border-top'>Role-based access routes you directly to your authorized workspace.</div></section></div>{% endblock %}"""

DEV_DASH = """{% extends 'base.html' %}
{% block title %}Developer Console · {{app_brand}}{% endblock %}
{% block body %}
<div class='heading'>
  <div>
    <div class='eyebrow'>{{ui_icon('layers', 12)|safe}} DEVELOPER CONSOLE</div>
    <h1>Construction Owners</h1>
    <p>Provision construction companies and manage multi-owner platform access.</p>
  </div>
  <a class='btn btn-primary' href='{{url_for('add_owner')}}'>{{ui_icon('plus', 16)|safe}} Add Construction Owner</a>
</div>
<div class='row g-3 mb-4'>
  {% for label,value,foot,icon_key,tone in stats %}
  <div class='col-6 col-xl-3'>
    <div class='stat tone-{{tone}}'>
      <div class='stat-label'>{{label}}</div>
      <div class='stat-value'>{{value}}</div>
      <div class='stat-foot'>{{foot}}</div>
      <span class='stat-icon'>{{ui_icon(icon_key, 20)|safe}}</span>
    </div>
  </div>
  {% endfor %}
</div>
<div class='panel'>
  <div class='panelhead'>
    <div>
      <h2>Registered Construction Owners</h2>
      <p>Each owner gets an isolated workspace for their workers, attendance, and wage settlements.</p>
    </div>
    <div class='panelhead-actions'>
      <div class='payroll-search'>
        <span class='payroll-search-icon' aria-hidden='true'>{{ui_icon('search', 15)|safe}}</span>
        <input type='search' id='ownerSearch' class='form-control form-control-sm' placeholder='Search construction, owner, code...' aria-label='Search construction owners' autocomplete='off'>
        <button type='button' id='ownerSearchClear' class='payroll-search-clear' aria-label='Clear search' hidden>&times;</button>
      </div>
      <span id='ownerSearchCount' class='muted small' hidden></span>
    </div>
  </div>
  <div class='table-responsive'>
    <table class='table app-table align-middle'>
      <thead>
        <tr><th>Construction</th><th>Owner Name</th><th>Login Username</th><th>Phone</th><th>Workers</th><th>Today Att.</th><th>Status</th><th></th></tr>
      </thead>
      <tbody id='ownerTableBody'>
        {% for o in owners %}
        <tr class='owner-row' data-search='{{(o.name ~ " " ~ o.owner_name ~ " " ~ o.code ~ " " ~ (o.username or "") ~ " " ~ (o.phone or "") ~ " " ~ (o.location or ""))|lower}}'>
          <td class='td-primary' data-label=''>
            <div class='person'>
              <span class='avatar'>{{o.name[:1]|upper}}</span>
              <div><b>{{o.name}}</b><small>{{o.code}}{% if o.location %} · {{o.location}}{% endif %}</small></div>
            </div>
          </td>
          <td data-label='Owner'>{{o.owner_name}}</td>
          <td data-label='Username'><span class='code-chip'>{{o.username or '—'}}</span></td>
          <td data-label='Phone'>{{o.phone or '—'}}</td>
          <td data-label='Workers'><b>{{o.worker_count or 0}}</b></td>
          <td data-label='Today Att.'>{{o.today_att or 0}}</td>
          <td data-label='Status'>
            {% if o.active %}<span class='pill paid'><span class='dot'></span> Active</span>{% else %}<span class='pill absent'><span class='dot'></span> Inactive</span>{% endif %}
            {% if o.deactivate_after %}<small class='d-block mt-1 muted'>{% if o.active %}Auto-off after {{o.deactivate_after|dmy}}{% else %}Deactivated after {{o.deactivate_after|dmy}}{% endif %}</small>{% endif %}
          </td>
          <td class='td-action' data-label=''><a class='action-link' href='{{url_for('edit_owner',oid=o.id)}}'>{{ui_icon('edit', 13)|safe}} Edit</a></td>
        </tr>
        {% else %}
        <tr><td colspan='8' class='empty'>No construction owners added yet. Click "Add Construction Owner" to create one.</td></tr>
        {% endfor %}
        {% if owners %}
        <tr id='ownerNoMatch' hidden><td colspan='8' class='empty'>No owners match "<span id='ownerNoMatchQuery'></span>".</td></tr>
        {% endif %}
      </tbody>
    </table>
  </div>
</div>
{% endblock %}
{% block scripts %}
<script>
initWorkerSearch({
  inputId: 'ownerSearch',
  clearId: 'ownerSearchClear',
  targets: [{
    rowSelector: '#ownerTableBody tr.owner-row',
    countId: 'ownerSearchCount',
    noMatchId: 'ownerNoMatch',
    noMatchQueryId: 'ownerNoMatchQuery'
  }]
});
</script>
{% endblock %}"""

OWNER_FORM = """{% extends 'base.html' %}{% block title %}{{'Edit Construction Owner' if owner else 'Add Construction Owner'}} · {{app_brand}}{% endblock %}{% block body %}<div class='heading'><div><div class='eyebrow'>{{ui_icon('layers', 12)|safe}} DEVELOPER CONSOLE</div><h1>{{'Edit construction owner' if owner else 'Add construction owner'}}</h1><p>{{'Update construction company details, status, or reset login password.' if owner else 'Create a new construction company workspace and owner login credentials.'}}</p></div><a class='btn btn-outline-secondary' href='{{url_for('developer_home')}}'>{{ui_icon('arrow_left', 15)|safe}} Back to Owners</a></div><div class='panel form-panel'><form method='post'><h2 class='form-section'>{{ui_icon('building', 17)|safe}} Construction &amp; Owner Details</h2><div class='row g-3'>{% if owner %}<div class='col-md-6'><label class='form-label'>Owner code</label><input class='form-control' value='{{owner.code}}' disabled></div>{% endif %}<div class='col-md-6'><label class='form-label'>Construction / Company Name *</label><input name='name' class='form-control' value='{{owner.name if owner else ""}}' placeholder='e.g. Sri Sai Constructions' required></div><div class='col-md-6'><label class='form-label'>Owner Full Name *</label><input name='owner_name' class='form-control' value='{{owner.owner_name if owner else ""}}' placeholder='e.g. Ramesh Kumar' required></div><div class='col-md-6'><label class='form-label'>Phone Number</label><input name='phone' class='form-control' value='{{owner.phone if owner else ""}}' placeholder='10-digit mobile for login &amp; OTP'></div><div class='col-md-6'><label class='form-label'>Site / Location (optional)</label><input name='location' class='form-control' value='{{owner.location if owner else ""}}' placeholder='e.g. Hyderabad'></div><div class='col-md-6'><label class='form-label' for='deactivateAfter'>Auto-Deactivate After Date (optional)</label><div class='d-flex align-items-center gap-2'><div class='flex-grow-1'><input type='date' id='deactivateAfter' name='deactivate_after' class='form-control' value='{{owner.deactivate_after or "" if owner else ""}}' min='{{today}}'></div><button type='button' class='btn btn-outline-secondary btn-sm' onclick='const i=document.getElementById("deactivateAfter");if(i){i.value="";i.dispatchEvent(new Event("change"));}'>Clear</button></div><div class='form-text'>Stays active through this date and automatically deactivates the next day. Leave blank for no expiry.</div></div>{% if owner %}<div class='col-md-6 d-flex align-items-end'><div class='form-check form-switch mb-2'><input class='form-check-input' type='checkbox' id='ownerActive' name='active' value='1' {% if owner.active %}checked{% endif %}><label class='form-check-label fw-bold' for='ownerActive'>Active construction owner account</label></div></div>{% endif %}</div><hr class='my-4'><h2 class='form-section'>{{ui_icon('key', 17)|safe}} Owner Login Credentials</h2><div class='row g-3'><div class='col-md-6'><label class='form-label'>Login Username *</label><input name='username' class='form-control' value='{{owner_user.username if owner_user else ""}}' required></div><div class='col-md-6'><label class='form-label'>{% if owner %}Reset Password (leave blank to keep current){% else %}Password * (8+ characters){% endif %}</label><input name='password' type='password' {% if not owner %}minlength='8' required{% endif %} class='form-control' placeholder='{% if owner %}Optional new password (min 8 chars){% else %}Minimum 8 characters{% endif %}'></div></div><div class='d-flex gap-2 mt-4'><button class='btn btn-primary'>{{ui_icon('check', 16)|safe}} {{'Save changes' if owner else 'Create Construction Owner'}}</button><a class='btn btn-light' href='{{url_for('developer_home')}}'>Cancel</a></div></form></div>{% if owner %}<div class='panel form-panel mt-3'><h2 class='form-section text-danger'>{{ui_icon('trash', 17)|safe}} Delete construction owner</h2><p class='muted'>Deleting this owner removes their workers, attendance records, settlements, and owner login. Worker logins shared with other active constructions are preserved.</p><form method='post' action='{{url_for("delete_owner",oid=owner.id)}}' onsubmit='return confirm("Delete this construction owner and all its site records? This cannot be undone.");'><button class='btn btn-outline-danger'>{{ui_icon('trash', 15)|safe}} Delete construction owner</button></form></div>{% endif %}{% endblock %}"""

DEV_ACCOUNT = """{% extends 'base.html' %}{% block title %}Developer Account · {{app_brand}}{% endblock %}{% block body %}<div class='heading'><div><div class='eyebrow'>{{ui_icon('shield', 12)|safe}} SECURITY</div><h1>Developer account</h1><p>Manage your developer username and registered mobile number for OTP verification.</p></div><a class='btn btn-outline-secondary' href='{{url_for("developer_home")}}'>{{ui_icon('arrow_left', 15)|safe}} Console</a></div><div class='panel form-panel mb-4'><h2 class='form-section'>{{ui_icon('user', 17)|safe}} Profile &amp; Phone Number</h2><form method='post'><div class='mb-3'><label class='form-label' for='username'>Developer username</label><input id='username' name='username' class='form-control' value='{{username}}' autocomplete='username' required></div><div class='mb-3'><label class='form-label' for='phone'>Developer mobile number (for OTP)</label><input id='phone' name='phone' type='tel' class='form-control' value='{{phone or ""}}' placeholder='e.g. 9392058905' required><div class='form-text'>OTP codes for resetting or changing the developer password will be sent here via SMS Gateway.</div></div><div class='mb-3'><label class='form-label' for='current-password'>Current password (required to save)</label><input id='current-password' name='current_password' type='password' class='form-control' autocomplete='current-password' required></div><button class='btn btn-primary'>{{ui_icon('check', 16)|safe}} Save username &amp; phone</button></form></div><div class='panel form-panel'><h2 class='form-section'>{{ui_icon('lock', 17)|safe}} Password &amp; Platform SMS Gateway</h2><p class='muted mb-3'>Changing password requires an OTP sent via your configured SMS Gateway.</p><div class='d-flex gap-2 flex-wrap'><a class='btn btn-warning' href='{{url_for("change_password")}}'>{{ui_icon('lock', 15)|safe}} Change Password via OTP</a><a class='btn btn-outline-primary' href='{{url_for("developer_sms_settings")}}'>{{ui_icon('message', 15)|safe}} Platform SMS Gateway</a></div></div>{% endblock %}"""

OWNER_DASH = """{% extends 'base.html' %}
{% block title %}Dashboard · {{owner.name}}{% endblock %}
{% block body %}
<div class='heading'>
  <div>
    <div class='eyebrow'>{{ui_icon('building', 12)|safe}} {{owner.code}} · CONSTRUCTION OWNER</div>
    <h1>{{owner.name}}</h1>
    <p>Owner: {{owner.owner_name}}{% if owner.location %} · {{owner.location}}{% endif %} · Workforce &amp; payroll overview.</p>
  </div>
  <a class='btn btn-primary' href='{{url_for('add_worker')}}'>{{ui_icon('plus', 16)|safe}} Add worker</a>
</div>
<form class='filter' method='get'>
  <div>
    <label class='form-label'>Salary period</label>
    <input class='form-control' type='month' name='period' value='{{period}}'>
  </div>
  <button class='btn btn-outline-primary'>{{ui_icon('calendar', 15)|safe}} View period</button>
</form>
<div class='row g-3 mb-4'>
  {% for label,value,foot,icon_key,tone in stats %}
  <div class='col-6 col-xl-3'>
    <div class='stat tone-{{tone}}'>
      <div class='stat-label'>{{label}}</div>
      <div class='stat-value'>{{value}}</div>
      <div class='stat-foot'>{{foot}}</div>
      <span class='stat-icon'>{{ui_icon(icon_key, 20)|safe}}</span>
    </div>
  </div>
  {% endfor %}
</div>
<div class='panel'>
  <div class='panelhead'>
    <div>
      <h2>Worker payroll</h2>
      <p>Attendance-based estimates and settlement status for {{period}}.</p>
    </div>
    <div class='panelhead-actions'>
      <div class='payroll-search'>
        <span class='payroll-search-icon' aria-hidden='true'>{{ui_icon('search', 15)|safe}}</span>
        <input type='search' id='payrollSearch' class='form-control form-control-sm' placeholder='Search worker (name, code, job)...' aria-label='Search worker in payroll' value='{{q or ""}}' autocomplete='off'>
        <button type='button' id='payrollSearchClear' class='payroll-search-clear' aria-label='Clear search' hidden>&times;</button>
      </div>
      <span id='payrollSearchCount' class='muted small' hidden></span>
      <a class='btn btn-outline-primary btn-sm' href='{{url_for('settlements',period=period)}}'>{{ui_icon('wallet', 14)|safe}} Manage payments</a>
    </div>
  </div>
  <div class='table-responsive'>
    <table class='table app-table align-middle'>
      <thead>
        <tr><th>Worker</th><th>Job type</th><th>Daily wage</th><th>Attendance</th><th>Total earned</th><th>Payment status</th><th></th></tr>
      </thead>
      <tbody id='payrollTableBody'>
        {% for w in workers %}
        <tr class='payroll-row' data-search='{{(w.name ~ " " ~ w.code ~ " " ~ w.job ~ " " ~ (w.phone or ""))|lower}}'>
          <td class='td-primary' data-label=''>
            <div class='person'>
              {% if w.photo %}<img src='{{url_for('static',filename='uploads/'+w.photo)}}' alt=''>{% else %}<span class='avatar'>{{w.name[:1]|upper}}</span>{% endif %}
              <div><b>{{w.name}}</b><small><span class='code-chip'>{{w.code}}</span></small></div>
            </div>
          </td>
          <td data-label='Job'>{{w.job}}</td>
          <td data-label='Daily wage'>₹{{'%.2f'|format(w.wage)}}</td>
          <td data-label='Attendance'>{{w.entries or 0}}</td>
          <td data-label='Total earned'><b>₹{{'%.2f'|format(w.earned or 0)}}</b></td>
          <td data-label='Payment'>
            <div>
            {% if w.unsettled_days > 0 %}
            <span class='pill pending'><span class='dot'></span> Not settled</span>
            <small class='d-block mt-1 muted'>Pending: ₹{{'%.2f'|format(w.unsettled_earned or 0)}}</small>
            {% if w.latest_settlement_date %}<small class='d-block muted'>Prev settled: {{w.latest_settlement_date|dmy}}</small>{% endif %}
            {% elif w.settled_count > 0 %}
            <span class='pill paid'><span class='dot'></span> Settled</span>
            <small class='d-block mt-1 muted'>{{w.latest_settlement_date|dmy}}{% if w.settled_count > 1 %} ({{w.settled_count}}x){% endif %}</small>
            {% else %}
            <span class='pill pending'><span class='dot'></span> Not settled</span>
            {% endif %}
            </div>
          </td>
          <td class='td-action' data-label=''><a class='action-link' href='{{url_for('edit_worker',wid=w.id)}}'>{{ui_icon('edit', 13)|safe}} Edit</a></td>
        </tr>
        {% else %}
        <tr><td colspan='7' class='empty'>No workers yet. Add your first worker.</td></tr>
        {% endfor %}
        {% if workers %}
        <tr id='payrollNoMatch' hidden><td colspan='7' class='empty'>No workers match "<span id='payrollNoMatchQuery'></span>".</td></tr>
        {% endif %}
      </tbody>
    </table>
  </div>
</div>
{% endblock %}
{% block scripts %}
<script>
initWorkerSearch({
  inputId: 'payrollSearch',
  clearId: 'payrollSearchClear',
  targets: [{
    rowSelector: '#payrollTableBody tr.payroll-row',
    countId: 'payrollSearchCount',
    noMatchId: 'payrollNoMatch',
    noMatchQueryId: 'payrollNoMatchQuery'
  }]
});
</script>
{% endblock %}"""

WORKER_FORM = """{% extends 'base.html' %}{% block title %}{{'Edit worker' if worker else 'Add worker'}} · {{session.get('owner_name') or app_brand}}{% endblock %}{% block body %}<div class='heading'><div><div class='eyebrow'>{{ui_icon('users', 12)|safe}} WORKFORCE</div><h1>{{'Edit worker details' if worker else 'Add a worker'}}</h1><p>{{'Update worker profile for your construction site.' if worker else 'Create a worker profile with a new login or link an existing worker account.'}}</p></div><a class='btn btn-outline-secondary' href='{{url_for('owner_home')}}'>{{ui_icon('arrow_left', 15)|safe}} Dashboard</a></div><div class='panel form-panel'><form method='post' enctype='multipart/form-data'><h2 class='form-section'>{{ui_icon('user', 17)|safe}} Personal and work details</h2><div class='row g-3'>{% if worker %}<div class='col-md-6'><label class='form-label'>Worker code</label><input class='form-control' value='{{worker.code}}' disabled></div>{% endif %}<div class='col-md-6'><label class='form-label'>Full name *</label><input name='name' class='form-control' value='{{worker.name if worker else (form_data.get("name","") if form_data else "")}}' required></div><div class='col-md-6'><label class='form-label'>Job type *</label><select name='job' class='form-select' required>{% for j in jobs %}<option {% if (worker and worker.job==j) or (not worker and form_data and form_data.get('job')==j) %}selected{% endif %}>{{j}}</option>{% endfor %}</select></div><div class='col-md-6'><label class='form-label'>Phone number</label><input name='phone' class='form-control' value='{{worker.phone if worker else (form_data.get("phone","") if form_data else "")}}' placeholder='10-digit mobile for OTP &amp; wage SMS'></div><div class='col-md-6'><label class='form-label'>Daily wage (₹) *</label><input type='number' min='0' step='.01' name='wage' class='form-control' value='{{worker.wage if worker else (form_data.get("wage","") if form_data else "")}}' required></div><div class='col-md-6'><label class='form-label'>Worker photo (optional)</label><input type='file' name='photo' class='form-control' accept='.png,.jpg,.jpeg,.webp'><div class='form-text'>PNG, JPG, JPEG or WEBP · max 5 MB</div>{% if worker and worker.photo %}<img class='photo-preview mt-2' src='{{url_for('static',filename='uploads/'+worker.photo)}}' alt='Worker photo'>{% endif %}</div></div>{% if not worker %}<hr class='my-4'><h2 class='form-section'>{{ui_icon('key', 17)|safe}} Worker login access</h2><div class='mode-cards mb-3'><label class='mode-card' id='cardModeNew'><input class='form-check-input' type='radio' name='link_mode' id='modeNew' value='new' {% if not form_data or form_data.get('link_mode','new')=='new' %}checked{% endif %}><div><div class='mode-card-title'>Create new worker login</div><div class='mode-card-sub'>Assign a fresh username and temporary password for this worker.</div></div></label><label class='mode-card' id='cardModeExisting'><input class='form-check-input' type='radio' name='link_mode' id='modeExisting' value='existing' {% if form_data and form_data.get('link_mode')=='existing' %}checked{% endif %}><div><div class='mode-card-title'>Link existing worker account</div><div class='mode-card-sub'>Already works at another site — unify all constructions under one login.</div></div></label></div><div id='newLoginFields' class='row g-3'><div class='col-md-6'><label class='form-label'>Login username *</label><input id='newUsername' name='username' class='form-control' value='{{form_data.get("username","") if form_data else ""}}'></div><div class='col-md-6'><label class='form-label'>Temporary password * (8+ characters)</label><input id='newPassword' name='password' type='password' minlength='8' class='form-control'></div></div><div id='existingLoginFields' class='row g-3' hidden><div class='col-md-8'><label class='form-label'>Existing Worker Username or Registered Phone *</label><input id='existingLogin' name='existing_login' class='form-control' value='{{form_data.get("existing_login","") if form_data else ""}}' placeholder='Enter worker username or 10-digit mobile number'><div class='form-text'>Linking connects this site to the worker&rsquo;s existing account so they can view stats for all constructions in one login.</div></div></div>{% endif %}<div class='d-flex gap-2 mt-4'><button class='btn btn-primary'>{{ui_icon('check', 16)|safe}} {{'Save changes' if worker else 'Save worker'}}</button><a class='btn btn-light' href='{{url_for('owner_home')}}'>Cancel</a></div></form></div>{% if worker %}<div class='panel form-panel mt-3'><h2 class='form-section text-danger'>{{ui_icon('trash', 17)|safe}} Delete worker</h2><p class='muted'>Deleting this worker removes them from your construction along with their attendance and settlement records here. If they also work at another construction, their login for that site remains intact.</p><form method='post' action='{{url_for("delete_worker",wid=worker.id)}}' onsubmit='return confirm("Delete this worker and all linked records at your site? This cannot be undone.");'><button class='btn btn-outline-danger'>{{ui_icon('trash', 15)|safe}} Delete worker</button></form></div>{% endif %}{% endblock %}{% block scripts %}{% if not worker %}<script>
(function(){
  const modeNew = document.getElementById('modeNew');
  const modeExisting = document.getElementById('modeExisting');
  const cardNew = document.getElementById('cardModeNew');
  const cardEx = document.getElementById('cardModeExisting');
  const newBox = document.getElementById('newLoginFields');
  const exBox = document.getElementById('existingLoginFields');
  const u = document.getElementById('newUsername');
  const p = document.getElementById('newPassword');
  const ex = document.getElementById('existingLogin');
  function sync(){
    const isExisting = modeExisting && modeExisting.checked;
    newBox.hidden = isExisting;
    exBox.hidden = !isExisting;
    if (cardNew) cardNew.classList.toggle('selected', !isExisting);
    if (cardEx) cardEx.classList.toggle('selected', isExisting);
    u.required = !isExisting;
    p.required = !isExisting;
    ex.required = isExisting;
  }
  if (modeNew && modeExisting) {
    modeNew.addEventListener('change', sync);
    modeExisting.addEventListener('change', sync);
    sync();
  }
})();
</script>{% endif %}{% endblock %}"""

ATTEND = """{% extends 'base.html' %}
{% block title %}Attendance · {{session.get('owner_name') or app_brand}}{% endblock %}
{% block body %}
<div class='heading'>
  <div>
    <div class='eyebrow'>{{ui_icon('calendar', 12)|safe}} DAILY OPERATIONS</div>
    <h1>Attendance</h1>
    <p>Record each worker’s status separately once for today. Past and future dates cannot be marked.</p>
  </div>
</div>
<form class='filter' method='get'>
  <div>
    <label class='form-label'>Attendance date</label>
    <input type='date' name='day' class='form-control' value='{{day}}' max='{{today}}'>
  </div>
  <button class='btn btn-outline-primary'>{{ui_icon('calendar', 15)|safe}} Load date</button>
</form>
<div class='panel'>
  <div class='panelhead'>
    <div>
      <h2>Worker attendance</h2>
      <p>{{day|dmy}} · {% if not workers %}Add workers first.{% elif is_past %}Past date is read-only; attendance cannot be marked for past dates.{% elif has_unmarked %}Select status and save attendance separately for each worker.{% else %}All active workers are already marked and locked for today.{% endif %}</p>
    </div>
    <div class='panelhead-actions'>
      <div class='payroll-search'>
        <span class='payroll-search-icon' aria-hidden='true'>{{ui_icon('search', 15)|safe}}</span>
        <input type='search' id='attendanceSearch' class='form-control form-control-sm' placeholder='Search worker (name, code, job)...' aria-label='Search worker in attendance' value='{{q or ""}}' autocomplete='off'>
        <button type='button' id='attendanceSearchClear' class='payroll-search-clear' aria-label='Clear search' hidden>&times;</button>
      </div>
      <span id='attendanceSearchCount' class='muted small' hidden></span>
    </div>
  </div>
  <div class='table-responsive'>
    <table class='table app-table align-middle'>
      <thead>
        <tr><th>Worker</th><th>Job type</th><th>Daily wage</th><th>Wage status</th><th>Status</th><th>Action</th></tr>
      </thead>
      <tbody id='attendanceTableBody'>
        {% for w in workers %}
        <tr class='worker-row' data-search='{{(w.name ~ " " ~ w.code ~ " " ~ w.job ~ " " ~ (w.phone or ""))|lower}}'>
          <td class='td-primary' data-label=''><div><b>{{w.name}}</b><small class='d-block mt-1'><span class='code-chip'>{{w.code}}</span></small></div></td>
          <td data-label='Job'>{{w.job}}</td>
          <td data-label='Daily wage'>₹{{'%.2f'|format(w.wage)}}</td>
          <td data-label='Wage status'>{% if w.settlement_id %}<span class='pill paid'><span class='dot'></span> Settled ({{w.settlement_date|dmy}})</span>{% elif w.status %}<span class='pill pending'><span class='dot'></span> Non-settled</span>{% else %}<span class='muted'>Not marked</span>{% endif %}</td>
          <td data-label='Status'>
            {% if w.status %}
            <span class='pill {{'paid' if w.status=='Present' else 'pending' if w.status=='Half-day' else 'absent'}}'><span class='dot'></span> {{w.status}}</span>
            {% elif is_past %}
            <span class='muted'>Not marked</span>
            {% else %}
            <select class='form-select status-select' name='status' form='att-{{w.id}}'>
              {% for s in statuses %}<option {% if s=='Present' %}selected{% endif %}>{{s}}</option>{% endfor %}
            </select>
            {% endif %}
          </td>
          <td class='td-action' data-label=''>
            {% if w.status %}
            <span class='muted small d-inline-flex align-items-center gap-1'>{{ui_icon('lock', 13)|safe}} Already marked</span>
            {% elif is_past %}
            <span class='muted small d-inline-flex align-items-center gap-1'>{{ui_icon('lock', 13)|safe}} Past date locked</span>
            {% else %}
            <form method='post' id='att-{{w.id}}' class='settleform'>
              <input type='hidden' name='day' value='{{day}}'>
              <input type='hidden' name='wid' value='{{w.id}}'>
              <input type='hidden' name='q' class='att-search-sync' value='{{q or ""}}'>
              <button class='btn btn-primary btn-sm w-100'>{{ui_icon('check', 14)|safe}} Save attendance</button>
            </form>
            {% endif %}
          </td>
        </tr>
        {% else %}
        <tr><td colspan='6' class='empty'>Add workers before recording attendance.</td></tr>
        {% endfor %}
        {% if workers %}
        <tr id='attendanceNoMatch' hidden><td colspan='6' class='empty'>No workers match "<span id='attendanceNoMatchQuery'></span>".</td></tr>
        {% endif %}
      </tbody>
    </table>
  </div>
</div>
{% endblock %}
{% block scripts %}
<script>
initWorkerSearch({
  inputId: 'attendanceSearch',
  clearId: 'attendanceSearchClear',
  targets: [{
    rowSelector: '#attendanceTableBody tr.worker-row',
    countId: 'attendanceSearchCount',
    noMatchId: 'attendanceNoMatch',
    noMatchQueryId: 'attendanceNoMatchQuery'
  }]
});
const attSearch = document.getElementById('attendanceSearch');
const syncSearchInputs = () => {
  const val = attSearch ? attSearch.value : '';
  document.querySelectorAll('.att-search-sync').forEach((el) => { el.value = val; });
};
if (attSearch) {
  attSearch.addEventListener('input', syncSearchInputs);
  const attClear = document.getElementById('attendanceSearchClear');
  if (attClear) attClear.addEventListener('click', () => setTimeout(syncSearchInputs, 0));
  syncSearchInputs();
}
</script>
{% endblock %}"""

SETTLE = """{% extends 'base.html' %}
{% block title %}Settlements · {{session.get('owner_name') or app_brand}}{% endblock %}
{% block body %}
<div class='heading'>
  <div>
    <div class='eyebrow'>{{ui_icon('wallet', 12)|safe}} PAYROLL</div>
    <h1>Payment settlements</h1>
    <p>New attendance stays non-settled until you settle it. Settling sends an SMS alert to the worker.</p>
  </div>
</div>
<form class='filter' method='get'>
  <div>
    <label class='form-label'>Salary period</label>
    <input type='month' name='period' class='form-control' value='{{period}}'>
  </div>
  <button class='btn btn-outline-primary'>{{ui_icon('calendar', 15)|safe}} Load period</button>
  <div class='filter-search ms-md-auto'>
    <label class='form-label' for='settleSearch'>Search worker</label>
    <div class='payroll-search w-100'>
      <span class='payroll-search-icon' aria-hidden='true'>{{ui_icon('search', 15)|safe}}</span>
      <input type='search' id='settleSearch' name='q' class='form-control' placeholder='Name, code, job, phone...' aria-label='Search worker in settlements' value='{{q or ""}}' autocomplete='off'>
      <button type='button' id='settleSearchClear' class='payroll-search-clear' aria-label='Clear search' hidden>&times;</button>
    </div>
  </div>
</form>

<section class='panel mb-4'>
  <div class='panelhead'>
    <div>
      <h2>Non-Settled <span class='muted'>({{pending_rows|length}})</span></h2>
      <p>Only unsettled attendance for {{period}} is included below.</p>
    </div>
    <span id='pendingSearchCount' class='muted small' hidden></span>
  </div>
  <div class='table-responsive'>
    <table class='table app-table align-middle'>
      <thead>
        <tr>
          <th>Worker</th><th>Job type</th><th>Present</th><th>Half-day</th>
          <th>Absent</th><th>Dates</th><th>Salary</th><th>Settlement date</th><th>Action</th>
        </tr>
      </thead>
      <tbody id='pendingTableBody'>
        {% for w in pending_rows %}
        <tr class='worker-row' data-search='{{(w.name ~ " " ~ w.code ~ " " ~ w.job ~ " " ~ (w.phone or ""))|lower}}'>
          <td class='td-primary' data-label=''><div><b>{{w.name}}</b><small class='d-block muted mt-1'><span class='code-chip'>{{w.code}}</span>{% if w.phone %} · {{w.phone}}{% endif %}</small></div></td>
          <td data-label='Job'>{{w.job}}</td>
          <td data-label='Present'>{{w.present or 0}}</td>
          <td data-label='Half-day'>{{w.half or 0}}</td>
          <td data-label='Absent'>{{w.absent or 0}}</td>
          <td data-label='Dates'>{% if w.from_date %}<small>{{w.from_date|dmy}}{% if w.to_date and w.to_date != w.from_date %} to {{w.to_date|dmy}}{% endif %}</small>{% else %}<span class='muted'>—</span>{% endif %}</td>
          <td data-label='Salary'><b>₹{{'%.2f'|format(w.salary or 0)}}</b></td>
          <td data-label='Settlement date'>
            <input type='date' name='settled' value='{{today}}' class='form-control form-control-sm' form='settle-new-{{w.id}}' required>
          </td>
          <td class='td-action' data-label=''>
            <form method='post' id='settle-new-{{w.id}}' class='settleform'>
              <input type='hidden' name='action' value='settle'>
              <input type='hidden' name='wid' value='{{w.id}}'>
              <input type='hidden' name='period' value='{{period}}'>
              <button class='btn btn-primary btn-sm w-100'>{{ui_icon('check_circle', 14)|safe}} Settle payment</button>
            </form>
          </td>
        </tr>
        {% else %}
        <tr><td colspan='9' class='empty'>No non-settled attendance for this period.</td></tr>
        {% endfor %}
        {% if pending_rows %}
        <tr id='pendingNoMatch' hidden><td colspan='9' class='empty'>No non-settled workers match "<span id='pendingNoMatchQuery'></span>".</td></tr>
        {% endif %}
      </tbody>
    </table>
  </div>
</section>

<section class='panel mb-4'>
  <div class='panelhead'>
    <div>
      <h2>Settled <span class='muted'>({{settled_rows|length}})</span></h2>
      <p>Completed weekly/periodic settlements for {{period}}.</p>
    </div>
    <span id='settledSearchCount' class='muted small' hidden></span>
  </div>
  <div class='table-responsive'>
    <table class='table app-table align-middle'>
      <thead>
        <tr>
          <th>Worker</th><th>Job type</th><th>Present</th><th>Half-day</th>
          <th>Absent</th><th>Dates covered</th><th>Settled salary</th><th>Settlement date</th><th>Action</th>
        </tr>
      </thead>
      <tbody id='settledTableBody'>
        {% for s in settled_rows %}
        <tr class='worker-row' data-search='{{(s.name ~ " " ~ s.code ~ " " ~ s.job ~ " " ~ (s.phone or ""))|lower}}'>
          <td class='td-primary' data-label=''><div><b>{{s.name}}</b><small class='d-block muted mt-1'><span class='code-chip'>{{s.code}}</span></small></div></td>
          <td data-label='Job'>{{s.job}}</td>
          <td data-label='Present'>{{s.present or 0}}</td>
          <td data-label='Half-day'>{{s.half or 0}}</td>
          <td data-label='Absent'>{{s.absent or 0}}</td>
          <td data-label='Dates covered'>{% if s.from_date %}<small>{{s.from_date|dmy}}{% if s.to_date and s.to_date != s.from_date %} to {{s.to_date|dmy}}{% endif %}</small>{% else %}<span class='muted'>{{period}}</span>{% endif %}</td>
          <td data-label='Settled salary'><b>₹{{'%.2f'|format(s.salary or 0)}}</b></td>
          <td data-label='Settlement date'>
            <input type='date' name='settled' value='{{s.settlement_date}}' class='form-control form-control-sm' form='settle-upd-{{s.sid}}' required>
          </td>
          <td class='td-action' data-label=''>
            <form method='post' id='settle-upd-{{s.sid}}' class='settleform'>
              <input type='hidden' name='action' value='update_date'>
              <input type='hidden' name='sid' value='{{s.sid}}'>
              <input type='hidden' name='period' value='{{period}}'>
              <button class='btn btn-outline-primary btn-sm w-100'>Update date</button>
            </form>
          </td>
        </tr>
        {% else %}
        <tr><td colspan='9' class='empty'>No settled payments for this period.</td></tr>
        {% endfor %}
        {% if settled_rows %}
        <tr id='settledNoMatch' hidden><td colspan='9' class='empty'>No settled workers match "<span id='settledNoMatchQuery'></span>".</td></tr>
        {% endif %}
      </tbody>
    </table>
  </div>
</section>
{% endblock %}
{% block scripts %}
<script>
initWorkerSearch({
  inputId: 'settleSearch',
  clearId: 'settleSearchClear',
  targets: [
    {
      rowSelector: '#pendingTableBody tr.worker-row',
      countId: 'pendingSearchCount',
      noMatchId: 'pendingNoMatch',
      noMatchQueryId: 'pendingNoMatchQuery'
    },
    {
      rowSelector: '#settledTableBody tr.worker-row',
      countId: 'settledSearchCount',
      noMatchId: 'settledNoMatch',
      noMatchQueryId: 'settledNoMatchQuery'
    }
  ]
});
</script>
{% endblock %}"""

WORKER = """{% extends 'base.html' %}{% block title %}My Constructions · {{app_brand}}{% endblock %}{% block body %}
<div class='heading'>
  <div>
    <div class='eyebrow'>{{ui_icon('user', 12)|safe}} WORKER PORTAL</div>
    <h1>Hello, {{display_name.split(' ')[0]}}</h1>
    <p>View your attendance, wages, and settlements across every construction you work for.</p>
  </div>
  {% if selected_site %}
  <div class='profile'>
    {% if selected_site.photo %}<img src='{{url_for('static',filename='uploads/'+selected_site.photo)}}' alt=''>{% else %}<span class='avatar big'>{{selected_site.name[:1]|upper}}</span>{% endif %}
    <div><b>{{selected_site.name}}</b><small>{{selected_site.owner_name}} · {{selected_site.code}} · {{selected_site.job}}</small></div>
  </div>
  {% endif %}
</div>

<form class='filter' method='get'>
  {% if selected_site %}<input type='hidden' name='wid' value='{{selected_site.id}}'>{% endif %}
  <div>
    <label class='form-label'>Salary period</label>
    <input type='month' name='period' class='form-control' value='{{period}}'>
  </div>
  <button class='btn btn-outline-primary'>{{ui_icon('calendar', 15)|safe}} View period</button>
</form>

{% if not sites %}
<div class='panel p-4'>
  <h2 class='form-section'>{{ui_icon('building', 17)|safe}} No active construction sites</h2>
  <p class='muted mb-0'>You are not currently assigned to any active construction owner. Contact your construction owner to be added.</p>
</div>
{% else %}
<div class='row g-3 mb-4'>
  {% for label,value,foot,icon_key,tone in overall_stats %}
  <div class='col-6 col-xl-3'>
    <div class='stat tone-{{tone}}'>
      <div class='stat-label'>{{label}}</div>
      <div class='stat-value'>{{value}}</div>
      <div class='stat-foot'>{{foot}}</div>
      <span class='stat-icon'>{{ui_icon(icon_key, 20)|safe}}</span>
    </div>
  </div>
  {% endfor %}
</div>

<div class='panel mb-4'>
  <div class='panelhead'>
    <div>
      <h2>Constructions you work for <span class='muted'>({{sites|length}})</span></h2>
      <p>Select any construction below to inspect its attendance history and download PDF payment slips for {{period}}.</p>
    </div>
  </div>
  <div class='site-grid'>
    {% for site in sites %}
    <a class='site-card {% if selected_site and site.id == selected_site.id %}active{% endif %}' href='{{url_for("worker_home", period=period, wid=site.id)}}'>
      <div class='site-card-head'>
        <div>
          <div class='site-card-title'>{{site.owner_name}}</div>
          <div class='site-card-sub'>{{site.job}} · ₹{{'%.2f'|format(site.wage)}}/day{% if site.owner_location %} · {{site.owner_location}}{% endif %}</div>
        </div>
        {% if site.unsettled_days > 0 %}
        <span class='pill pending'><span class='dot'></span> Pending: ₹{{'%.0f'|format(site.unsettled_salary)}}</span>
        {% elif site.settled_count > 0 %}
        <span class='pill paid'><span class='dot'></span> Settled</span>
        {% else %}
        <span class='pill pending'>No entries</span>
        {% endif %}
      </div>
      <div class='site-card-metrics'>
        <div><div class='site-metric-label'>Paid Days</div><div class='site-metric-val'>{{'%.1f'|format(site.days)}}</div></div>
        <div><div class='site-metric-label'>Earned</div><div class='site-metric-val'>₹{{'%.0f'|format(site.salary)}}</div></div>
        <div><div class='site-metric-label'>Present / Half</div><div class='site-metric-val'>{{site.present}}P · {{site.half}}H</div></div>
      </div>
    </a>
    {% endfor %}
  </div>
</div>

<div class='panel mb-4'>
  <div class='panelhead'>
    <div>
      <h2>{{selected_site.owner_name}} — Payment status</h2>
      <p>Worker code: <span class='code-chip'>{{selected_site.code}}</span> · Job: {{selected_site.job}} · Daily wage: ₹{{'%.2f'|format(selected_site.wage)}} · Period: {{period}}</p>
    </div>
    {% if selected_site.unsettled_days > 0 %}
    <span class='pill pending'><span class='dot'></span> Unsettled: ₹{{'%.2f'|format(selected_site.unsettled_salary)}}</span>
    {% elif settlements %}
    <span class='pill paid'><span class='dot'></span> All settled</span>
    {% else %}
    <span class='pill pending'><span class='dot'></span> Payment pending</span>
    {% endif %}
  </div>
  {% if selected_site.unsettled_days > 0 %}
  <div class='pending-box'>
    <div>
      <b>Pending (Non-settled) wages: ₹{{'%.2f'|format(selected_site.unsettled_salary)}}</b>
      <div class='small mt-1'>{{'%.1f'|format(selected_site.unsettled_days)}} paid day(s){% if selected_site.unsettled_from %} ({{selected_site.unsettled_from|dmy}}{% if selected_site.unsettled_to and selected_site.unsettled_to != selected_site.unsettled_from %} to {{selected_site.unsettled_to|dmy}}{% endif %}){% endif %} waiting for owner settlement.</div>
    </div>
  </div>
  {% endif %}
  {% for s in settlements %}
  <div class='settled-box{% if not loop.last %} mb-3{% endif %}'>
    <div>
      <b>Payment settled on {{s.settlement_date|dmy}}</b>
      <p>₹{{'%.2f'|format(s.salary)}} for {{'%.1f'|format(s.days)}} day(s){% if s.from_date %} ({{s.from_date|dmy}}{% if s.to_date and s.to_date != s.from_date %} to {{s.to_date|dmy}}{% endif %}){% endif %}.</p>
    </div>
    <a class='btn btn-primary' href='{{url_for('slip',period=period,wid=selected_site.id,sid=s.id)}}'>{{ui_icon('download', 15)|safe}} Download PDF slip</a>
  </div>
  {% endfor %}
  {% if not settlements and selected_site.unsettled_days <= 0 %}
  <div class='pending-box'>Your PDF payment slip will be available after the construction owner records a settlement.</div>
  {% endif %}
</div>

<div class='panel'>
  <div class='panelhead'>
    <div>
      <h2>{{selected_site.owner_name}} — Attendance history</h2>
      <p>Your daily records for {{period}} ({{selected_site.present}} Present · {{selected_site.half}} Half-day · {{selected_site.absent}} Absent).</p>
    </div>
  </div>
  <div class='table-responsive'>
    <table class='table app-table align-middle'>
      <thead><tr><th>Date</th><th>Status</th><th>Wage credit</th><th>Settlement</th></tr></thead>
      <tbody>
        {% for a in attendance %}
        <tr>
          <td class='td-primary' data-label='Date'><b>{{a.work_date|dmy}}</b></td>
          <td data-label='Status'><span class='pill {{'paid' if a.status=='Present' else 'pending' if a.status=='Half-day' else 'absent'}}'><span class='dot'></span> {{a.status}}</span></td>
          <td data-label='Wage credit'><b>₹{{'%.2f'|format(selected_site.wage if a.status=='Present' else selected_site.wage * 0.5 if a.status=='Half-day' else 0)}}</b></td>
          <td data-label='Settlement'>{% if a.settlement_date %}<span class='pill paid'><span class='dot'></span> Settled ({{a.settlement_date|dmy}})</span>{% else %}<span class='pill pending'><span class='dot'></span> Non-settled</span>{% endif %}</td>
        </tr>
        {% else %}
        <tr><td colspan='4' class='empty'>No attendance records at {{selected_site.owner_name}} for this period.</td></tr>
        {% endfor %}
      </tbody>
    </table>
  </div>
</div>
{% endif %}
{% endblock %}"""

ERROR = """{% extends 'base.html' %}{% block body %}<div class='errorbox'><div class='error-code'>{{code}}</div><h1>Page unavailable</h1><p class='muted mb-4'>{{message}}</p><a class='btn btn-primary' href='{{url_for('home')}}'>{{ui_icon('arrow_left', 15)|safe}} Return to your page</a></div>{% endblock %}"""

FORGOT_PHONE_SMS = """{% extends 'base.html' %}{% block title %}Forgot Password · {{app_brand}}{% endblock %}{% block body %}<div class='auth-shell'><div class='auth-card'><div class='logo'>{{ui_icon('key', 22)|safe}}</div><h2>Reset Password</h2><p class='muted'>Enter your registered mobile phone number. A verification code will be sent via Android SIM SMS if the phone is registered.</p><form method='post' class='mt-4'><label class='form-label'>Registered Phone Number</label><div class='input-group'><span class='input-group-text'>{{ui_icon('phone', 16)|safe}}</span><input name='phone' type='tel' class='form-control form-control-lg' required autofocus placeholder='e.g. 9392058905' maxlength='15' inputmode='numeric'></div><button class='btn btn-primary btn-lg w-100 mt-4 btn-arrow'>Send OTP via SMS {{ui_icon('arrow_right', 16)|safe}}</button></form><div class='text-center mt-3'><a href='{{url_for("login")}}' class='d-inline-flex align-items-center gap-1' style='color:#fbbf24;font-size:13px;font-weight:600;text-decoration:none'>{{ui_icon('arrow_left', 14)|safe}} Back to Sign in</a></div></div></div>{% endblock %}"""

FORGOT_OTP_SMS = """{% extends 'base.html' %}{% block title %}Verify OTP · {{app_brand}}{% endblock %}{% block body %}<div class='auth-shell'><div class='auth-card'><div class='logo'>{{ui_icon('shield', 22)|safe}}</div><h2>Enter Verification Code</h2><p class='muted'>A 6-digit verification code was sent by SMS to <b>{{masked_phone}}</b>. It is valid for {{otp_minutes}} minutes.</p><form method='post' action='{{url_for("forgot_verify")}}' class='mt-3'><input type='hidden' name='user_id' value='{{user_id}}'><label class='form-label'>Enter the 6-digit OTP</label><input name='otp' type='text' class='form-control form-control-lg otp-input' required autofocus maxlength='6' placeholder='_ _ _ _ _ _' inputmode='numeric' pattern='[0-9]{6}'><button class='btn btn-primary btn-lg w-100 mt-4 btn-arrow'>Verify OTP {{ui_icon('arrow_right', 16)|safe}}</button></form><div class='text-center mt-3'><a href='{{url_for("forgot_password")}}' class='d-inline-flex align-items-center gap-1' style='color:#fbbf24;font-size:13px;font-weight:600;text-decoration:none'>{{ui_icon('arrow_left', 14)|safe}} Try a different phone</a></div></div></div>{% endblock %}"""

DEV_LOGIN_OTP = """{% extends 'base.html' %}{% block title %}Developer OTP Verification · {{app_brand}}{% endblock %}{% block body %}<div class='auth-shell'><div class='auth-card'><div class='logo'>{{ui_icon('shield', 22)|safe}}</div><h2>Developer OTP Verification</h2><p class='muted'>A 6-digit verification OTP has been sent via SMS to <b>{{masked_phone}}</b>. Enter it below to open the Developer Console (valid for {{otp_minutes}} minutes).</p><form method='post' action='{{url_for("developer_login_otp")}}' class='mt-3'><input type='hidden' name='token' value='{{token}}'><label class='form-label'>Enter 6-digit OTP</label><input name='otp' type='text' class='form-control form-control-lg otp-input' required autofocus maxlength='6' placeholder='_ _ _ _ _ _' inputmode='numeric' pattern='[0-9]{6}' autocomplete='one-time-code'><button class='btn btn-primary btn-lg w-100 mt-4 btn-arrow'>Verify OTP &amp; Open Developer {{ui_icon('arrow_right', 16)|safe}}</button></form><form method='post' action='{{url_for("developer_login_otp_resend")}}' class='mt-3'><input type='hidden' name='token' value='{{token}}'><button class='btn btn-outline-secondary w-100'>{{ui_icon('send', 14)|safe}} Resend OTP</button></form><div class='text-center mt-3'><a href='{{url_for("login")}}' class='d-inline-flex align-items-center gap-1' style='color:#fbbf24;font-size:13px;font-weight:600;text-decoration:none'>{{ui_icon('arrow_left', 14)|safe}} Back to Sign in</a></div></div></div>{% endblock %}"""

FORGOT_NEWPWD = """{% extends 'base.html' %}{% block title %}Set New Password · {{app_brand}}{% endblock %}{% block body %}<div class='auth-shell'><div class='auth-card'><div class='logo'>{{ui_icon('check', 22)|safe}}</div><h2>Set New Password</h2><p class='muted'>OTP verified! Choose a new strong password (min. 8 characters).</p><form method='post' action='{{url_for("forgot_reset")}}' class='mt-4'><input type='hidden' name='user_id' value='{{user_id}}'><input type='hidden' name='token' value='{{token}}'><label class='form-label'>New Password (8+ characters)</label><div class='input-group'><input type='password' id='p1' name='password' class='form-control form-control-lg' minlength='8' required placeholder='New password'><button class='btn btn-outline-secondary' type='button' onclick='const i=document.getElementById("p1");i.type=i.type==="password"?"text":"password";this.textContent=i.type==="password"?"Show":"Hide";'>Show</button></div><label class='form-label mt-3'>Confirm New Password</label><input type='password' id='p2' name='confirm' class='form-control form-control-lg' minlength='8' required placeholder='Confirm password'><button class='btn btn-success btn-lg w-100 mt-4'>{{ui_icon('check', 16)|safe}} Save New Password</button></form></div></div>{% endblock %}"""

CHANGE_PWD = """{% extends 'base.html' %}{% block title %}Change Password · {{app_brand}}{% endblock %}{% block body %}<div class='heading'><div><div class='eyebrow'>{{ui_icon('shield', 12)|safe}} SECURITY</div><h1>Change Password</h1><p>Verify via Android SIM SMS OTP sent to your registered mobile number.</p></div><a class='btn btn-outline-secondary' href='{{url_for("home")}}'>{{ui_icon('arrow_left', 15)|safe}} Back</a></div><div class='panel form-panel'><div class='stepper'><span class='step-pill {% if step=="request" %}active{% else %}done{% endif %}'>1. Send OTP</span><span class='step-pill {% if step=="verify" %}active{% elif step=="newpwd" %}done{% endif %}'>2. Verify Code</span><span class='step-pill {% if step=="newpwd" %}active{% endif %}'>3. New Password</span></div>{% if step=='request' %}<h2 class='form-section'>{{ui_icon('phone', 17)|safe}} Step 1 — Send Verification OTP</h2><p class='text-muted mb-3'>We will send a 6-digit OTP via Android SIM Gateway to your registered phone <b>{{masked_phone}}</b>.</p><form method='post'><input type='hidden' name='step' value='request'><button class='btn btn-primary' {% if not has_phone %}disabled{% endif %}>{{ui_icon('send', 15)|safe}} Send OTP to {{masked_phone}}</button></form>{% elif step=='verify' %}<h2 class='form-section'>{{ui_icon('shield', 17)|safe}} Step 2 — Enter Verification OTP</h2><p class='text-muted mb-3'>An SMS with a 6-digit code was sent to <b>{{masked_phone}}</b>. Valid for {{otp_minutes}} minutes.</p><form method='post' class='mt-3'><input type='hidden' name='step' value='verify'><label class='form-label'>Enter the 6-digit OTP</label><input name='otp' type='text' class='form-control otp-input' required maxlength='6' placeholder='_ _ _ _ _ _' inputmode='numeric' pattern='[0-9]{6}' autofocus><div class='d-flex gap-2 mt-3'><button class='btn btn-primary btn-arrow'>Verify OTP {{ui_icon('arrow_right', 15)|safe}}</button><a class='btn btn-light' href='{{url_for("change_password")}}'>Resend OTP</a></div></form>{% elif step=='newpwd' %}<h2 class='form-section'>{{ui_icon('lock', 17)|safe}} Step 3 — Set New Password</h2><form method='post'><input type='hidden' name='step' value='newpwd'><input type='hidden' name='token' value='{{token}}'><div class='row g-3'><div class='col-md-6'><label class='form-label'>New Password (8+ characters)</label><div class='input-group'><input type='password' id='cp1' name='password' class='form-control' minlength='8' required><button class='btn btn-outline-secondary' type='button' onclick='const i=document.getElementById("cp1");i.type=i.type==="password"?"text":"password";this.textContent=i.type==="password"?"Show":"Hide";'>Show</button></div></div><div class='col-md-6'><label class='form-label'>Confirm Password</label><input type='password' id='cp2' name='confirm' class='form-control' minlength='8' required></div></div><button class='btn btn-success mt-4'>{{ui_icon('check', 16)|safe}} Save New Password</button></form>{% endif %}</div>{% endblock %}"""

OWNER_ACCOUNT = """{% extends 'base.html' %}{% block title %}Owner Account · {{owner.name}}{% endblock %}{% block body %}<div class='heading'><div><div class='eyebrow'>{{ui_icon('settings', 12)|safe}} {{owner.code}} · ACCOUNT</div><h1>Owner account</h1><p>Manage your construction owner username, company display name, and OTP phone number.</p></div><a class='btn btn-outline-secondary' href='{{url_for("owner_home")}}'>{{ui_icon('arrow_left', 15)|safe}} Dashboard</a></div><div class='panel form-panel mb-4'><h2 class='form-section'>{{ui_icon('building', 17)|safe}} Construction &amp; Login Profile</h2><form method='post'><div class='row g-3 mb-3'><div class='col-md-6'><label class='form-label' for='cname'>Construction Name</label><input id='cname' name='construction_name' class='form-control' value='{{owner.name}}' required></div><div class='col-md-6'><label class='form-label' for='oname'>Owner Full Name</label><input id='oname' name='owner_name' class='form-control' value='{{owner.owner_name}}' required></div></div><div class='mb-3'><label class='form-label' for='username'>Owner username</label><input id='username' name='username' class='form-control' value='{{username}}' autocomplete='username' required></div><div class='mb-3'><label class='form-label' for='phone'>Owner mobile number (for OTP)</label><input id='phone' name='phone' type='tel' class='form-control' value='{{phone or ""}}' placeholder='e.g. 9392058905' required><div class='form-text'>OTP codes for changing or resetting your owner password will be sent to this number via Android SIM Gateway.</div></div><div class='mb-3'><label class='form-label' for='current-password'>Current password (required to save)</label><input id='current-password' name='current_password' type='password' class='form-control' autocomplete='current-password' required></div><button class='btn btn-primary'>{{ui_icon('check', 16)|safe}} Save account details</button></form></div><div class='panel form-panel'><h2 class='form-section'>{{ui_icon('lock', 17)|safe}} Password Security</h2><p class='muted mb-3'>Changing your password requires a 6-digit OTP sent to your registered phone via Android SIM Gateway.</p><div class='d-flex gap-2 flex-wrap'><a class='btn btn-warning' href='{{url_for("change_password")}}'>{{ui_icon('lock', 15)|safe}} Change Password via OTP</a></div></div>{% endblock %}"""

SMS_SETTINGS = """{% extends 'base.html' %}{% block title %}Android SIM SMS Gateway · {{app_brand}}{% endblock %}{% block body %}
<div class='heading'>
  <div>
    <div class='eyebrow'>{{ui_icon('message', 12)|safe}} INTEGRATIONS</div>
    <h1>Android SIM SMS Gateway</h1>
    <p>{{scope_note}}</p>
  </div>
  <a class='btn btn-outline-secondary' href='{{back_url}}'>{{ui_icon('arrow_left', 15)|safe}} Back</a>
</div>
{% if fallback_available %}
<div class='alert alert-info'>A platform-level SMS gateway is configured by the developer and will be used as fallback if you leave your own gateway URL empty.</div>
{% endif %}
<div class='row g-4'>
  <div class='col-lg-7'>
    <div class='panel form-panel'>
      <h2 class='form-section'>{{ui_icon('settings', 17)|safe}} Gateway Configuration</h2>
      <form method='post'>
        <input type='hidden' name='action' value='save'>
        <div class='mb-3'>
          <label class='form-label'>Android Gateway App / Protocol</label>
          <select name='mode' class='form-select'>
            {% for key, label in modes.items() %}
            <option value='{{key}}' {% if cfg.mode==key %}selected{% endif %}>{{label}}</option>
            {% endfor %}
          </select>
        </div>
        <div class='mb-3'>
          <label class='form-label'>Gateway Endpoint URL *</label>
          <input name='url' class='form-control' value='{{cfg.url}}' placeholder='http://192.168.1.50:8082/ or http://192.168.1.50:8080/message' required>
          <div class='form-text'>For local Wi-Fi Android gateway apps, enter the HTTP IP &amp; port shown on your Android phone.</div>
        </div>
        <div class='row g-3 mb-3'>
          <div class='col-md-6'>
            <label class='form-label'>Default Country Code</label>
            <input name='country_code' class='form-control' value='{{cfg.country_code}}' placeholder='+91'>
          </div>
          <div class='col-md-6'>
            <label class='form-label'>Dual-SIM Slot (optional)</label>
            <select name='sim_slot' class='form-select'>
              <option value='' {% if not cfg.sim_slot %}selected{% endif %}>Phone default SIM</option>
              <option value='1' {% if cfg.sim_slot=='1' %}selected{% endif %}>SIM 1</option>
              <option value='2' {% if cfg.sim_slot=='2' %}selected{% endif %}>SIM 2</option>
            </select>
          </div>
        </div>
        <div class='mb-3'>
          <label class='form-label'>API Key / Token (Traccar or Bearer)</label>
          <input name='token' type='password' class='form-control' value='{{cfg.token}}' placeholder='Optional API key / token'>
        </div>
        <div class='row g-3 mb-4'>
          <div class='col-md-6'>
            <label class='form-label'>Username (sms-gate.app Basic Auth)</label>
            <input name='username' class='form-control' value='{{cfg.username}}' placeholder='Optional username'>
          </div>
          <div class='col-md-6'>
            <label class='form-label'>Password (sms-gate.app Basic Auth)</label>
            <input name='password' type='password' class='form-control' value='{{cfg.password}}' placeholder='Optional password'>
          </div>
        </div>
        <button class='btn btn-primary'>{{ui_icon('check', 16)|safe}} Save Gateway Settings</button>
      </form>
    </div>
  </div>
  <div class='col-lg-5'>
    <div class='panel form-panel mb-4'>
      <h2 class='form-section'>{{ui_icon('send', 17)|safe}} Send Test SMS</h2>
      <p class='muted mb-3'>Verify your Android SIM sends messages before using OTP or settlements.</p>
      <form method='post'>
        <input type='hidden' name='action' value='test'>
        <div class='mb-3'>
          <label class='form-label'>Test Mobile Number</label>
          <input name='test_phone' type='tel' class='form-control' placeholder='e.g. 9392058905' required>
        </div>
        <button class='btn btn-outline-primary'>{{ui_icon('send', 15)|safe}} Send Test SMS</button>
      </form>
    </div>
    <div class='panel form-panel'>
      <h2 class='form-section'>{{ui_icon('phone', 17)|safe}} Android SIM Setup Guide</h2>
      <div class='small text-muted'>
        <p class='mb-2'><b>Option 1: SMS Gateway (app.sms-gateway.app)</b><br>Open <b>Developers → API keys</b>, create an API key, select <b>SMS Gateway (app.sms-gateway.app)</b>, set URL to <code>https://app.sms-gateway.app/api/v1/messages</code>, and paste your API key into Token.</p>
        <p class='mb-2'><b>Option 2: Traccar SMS Gateway (Android app)</b><br>Install on Android phone, connect to the same Wi-Fi as this PC, copy the URL (e.g. <code>http://192.168.1.x:8082/</code>) and API key into Token.</p>
        <p class='mb-0'><b>Option 3: Android SMS Gateway (sms-gate.app)</b><br>Enable Local Server in the app, copy the URL (e.g. <code>http://192.168.1.x:8080/message</code>) and Basic Auth username/password.</p>
      </div>
    </div>
  </div>
</div>
{% endblock %}"""


def render(t, **kw):
    return render_template_string(
        t,
        base=BASE,
        app_brand=APP_BRAND,
        ui_icon=ui_icon,
        jobs=JOBS,
        statuses=STATUSES,
        today=date.today().isoformat(),
        otp_minutes=OTP_EXPIRY_MINUTES,
        **kw,
    )


def render_worker_form(worker, form_data=None):
    return render(WORKER_FORM, worker=worker, form_data=form_data)


@app.route('/')
def home():
    role = session.get('role')
    if role == 'developer':
        return redirect(url_for('developer_home'))
    if role == 'owner':
        return redirect(url_for('owner_home'))
    if role == 'worker':
        return redirect(url_for('worker_home'))
    return redirect(url_for('login'))


@app.route('/admin')
def legacy_admin():
    return redirect(url_for('owner_home' if session.get('role') == 'owner' else 'home'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        uname = (request.form.get('username') or '').strip()
        raw_pwd = request.form.get('password') or ''
        pwd = raw_pwd.strip().strip('"\'')
        u = None
        with conn() as c:
            u = c.execute('SELECT * FROM users WHERE lower(username)=lower(?)', (uname,)).fetchone()
        if not u and uname.replace('+', '').replace(' ', '').replace('-', '').isdigit():
            u = find_user_by_phone(uname)
        if u:
            valid = check_password_hash(u['password_hash'], raw_pwd) or check_password_hash(u['password_hash'], pwd)
            if valid:
                if u['role'] == 'developer':
                    ok, err = _send_dev_login_otp(u['id'])
                    if not ok:
                        flash(err, 'danger')
                        return render(LOGIN)
                    session.clear()
                    token = ''.join(random.choices(string.ascii_letters + string.digits, k=32))
                    session['dev_otp_pending'] = {
                        'user_id': u['id'],
                        'username': u['username'],
                        'token': token,
                        'attempts': 0,
                    }
                    flash(f'Verification OTP sent to {mask_phone(DEV_LOGIN_OTP_PHONE)}.', 'info')
                    return redirect(url_for('developer_login_otp'))
                owner_name = None
                if u['role'] == 'owner':
                    with conn() as c:
                        _sync_expired_owners(c)
                        owner = c.execute('SELECT * FROM owners WHERE id=?', (u['owner_id'],)).fetchone()
                    if not owner or not owner['active']:
                        flash('This construction owner account is currently deactivated. Contact the developer.', 'danger')
                        return render(LOGIN)
                    owner_name = owner['name']
                session.clear()
                session.update(
                    user_id=u['id'],
                    username=u['username'],
                    role=u['role'],
                    owner_id=u['owner_id'],
                    owner_name=owner_name,
                )
                if u['role'] == 'owner':
                    return redirect(url_for('owner_home'))
                return redirect(url_for('worker_home'))
        flash('Invalid username/phone or password. Please try again.', 'danger')
    return render(LOGIN)


@app.route('/login/developer-otp', methods=['GET', 'POST'])
def developer_login_otp():
    pending = session.get('dev_otp_pending')
    if not isinstance(pending, dict) or not pending.get('user_id') or not pending.get('token'):
        flash('Please sign in with Developer credentials first.', 'warning')
        return redirect(url_for('login'))
    masked = mask_phone(DEV_LOGIN_OTP_PHONE)
    if request.method == 'GET':
        return render(DEV_LOGIN_OTP, masked_phone=masked, token=pending['token'])

    token = request.form.get('token', '')
    otp_input = (request.form.get('otp') or '').strip()
    if token != pending['token']:
        session.pop('dev_otp_pending', None)
        flash('Developer verification session expired. Please sign in again.', 'danger')
        return redirect(url_for('login'))
    if not otp_input or not verify_otp(pending['user_id'], otp_input, 'dev_login'):
        attempts = int(pending.get('attempts', 0)) + 1
        if attempts >= 5:
            invalidate_otp(pending['user_id'], 'dev_login')
            session.pop('dev_otp_pending', None)
            flash('Too many incorrect OTP attempts. Please sign in again.', 'danger')
            return redirect(url_for('login'))
        pending['attempts'] = attempts
        session['dev_otp_pending'] = pending
        flash('Incorrect or expired OTP. Please try again.', 'danger')
        return render(DEV_LOGIN_OTP, masked_phone=masked, token=pending['token'])

    with conn() as c:
        u = c.execute("SELECT * FROM users WHERE id=? AND role='developer'", (pending['user_id'],)).fetchone()
    if not u:
        session.clear()
        flash('Developer account not found.', 'danger')
        return redirect(url_for('login'))

    session.clear()
    session.update(
        user_id=u['id'],
        username=u['username'],
        role='developer',
        owner_id=None,
        owner_name=None,
        dev_otp_verified=True,
    )
    return redirect(url_for('developer_home'))


@app.route('/login/developer-otp/resend', methods=['POST'])
def developer_login_otp_resend():
    pending = session.get('dev_otp_pending')
    token = request.form.get('token', '')
    if not isinstance(pending, dict) or not pending.get('user_id') or token != pending.get('token'):
        session.pop('dev_otp_pending', None)
        flash('Developer verification session expired. Please sign in again.', 'danger')
        return redirect(url_for('login'))
    ok, err = _send_dev_login_otp(pending['user_id'])
    if not ok:
        flash(err, 'danger')
        return redirect(url_for('developer_login_otp'))
    pending['attempts'] = 0
    session['dev_otp_pending'] = pending
    flash(f'A new 6-digit OTP has been sent to {mask_phone(DEV_LOGIN_OTP_PHONE)}.', 'success')
    return redirect(url_for('developer_login_otp'))


@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    flash('You have signed out.', 'info')
    return redirect(url_for('login'))


@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        phone = (request.form.get('phone') or '').strip()
        if not phone:
            flash('Please enter your phone number.', 'danger')
            return render(FORGOT_PHONE_SMS)
        u = find_user_by_phone(phone)
        if not u:
            if not get_sms_config()['url']:
                flash('Android SIM SMS gateway is not configured. Contact the administrator; no OTP was generated.', 'danger')
            else:
                flash('If this phone is registered, an OTP will be sent by SMS.', 'info')
            return render(FORGOT_PHONE_SMS)
        if not get_sms_config()['url']:
            flash('Android SIM SMS gateway is not configured. Contact the developer; no OTP was generated.', 'danger')
            return render(FORGOT_PHONE_SMS)
        target_phone = u['resolved_phone'] or phone
        otp = store_otp(u['id'], 'reset')
        try:
            send_sms(
                target_phone,
                f'{APP_BRAND}: Your password reset OTP is {otp}. Valid for {OTP_EXPIRY_MINUTES} minutes.',
            )
        except (HTTPError, URLError, OSError, RuntimeError, ValueError):
            app.logger.exception('Failed to send password reset OTP by SMS')
            invalidate_otp(u['id'], 'reset')
            flash('Could not send the verification SMS via Android SIM Gateway. Please try again later.', 'danger')
            return render(FORGOT_PHONE_SMS)
        return render(FORGOT_OTP_SMS, user_id=u['id'], masked_phone=mask_phone(target_phone))
    return render(FORGOT_PHONE_SMS)


@app.route('/forgot-password/verify', methods=['POST'])
def forgot_verify():
    user_id = request.form.get('user_id', type=int)
    otp_input = (request.form.get('otp') or '').strip()
    if not user_id or not otp_input:
        flash('Invalid request.', 'danger')
        return redirect(url_for('forgot_password'))
    if not verify_otp(user_id, otp_input, 'reset'):
        flash('Incorrect or expired OTP. Please try again.', 'danger')
        with conn() as c:
            u = c.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
            ph = get_user_phone(c, u) or '????'
        return render(FORGOT_OTP_SMS, user_id=user_id, masked_phone=mask_phone(ph))
    token = ''.join(random.choices(string.ascii_letters + string.digits, k=32))
    session['reset_token'] = token
    session['reset_user_id'] = user_id
    return render(FORGOT_NEWPWD, user_id=user_id, token=token)


@app.route('/forgot-password/reset', methods=['POST'])
def forgot_reset():
    user_id = request.form.get('user_id', type=int)
    token = request.form.get('token', '')
    password = request.form.get('password', '')
    confirm = request.form.get('confirm', '')
    if session.get('reset_token') != token or session.get('reset_user_id') != user_id:
        flash('Session expired or invalid. Please start over.', 'danger')
        return redirect(url_for('forgot_password'))
    if len(password) < 8:
        flash('Password must be at least 8 characters.', 'danger')
        return render(FORGOT_NEWPWD, user_id=user_id, token=token)
    if password != confirm:
        flash('Passwords do not match.', 'danger')
        return render(FORGOT_NEWPWD, user_id=user_id, token=token)
    with conn() as c:
        c.execute('UPDATE users SET password_hash=? WHERE id=?', (generate_password_hash(password), user_id))
    session.pop('reset_token', None)
    session.pop('reset_user_id', None)
    flash('Password reset successfully! Please sign in with your new password.', 'success')
    return redirect(url_for('login'))


@app.route('/change-password', methods=['GET', 'POST'])
def change_password():
    if not session.get('user_id'):
        return redirect(url_for('login'))
    user_id = session['user_id']
    role = session.get('role')
    with conn() as c:
        u = c.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
        phone = get_user_phone(c, u)
    if not phone and role == 'owner':
        flash('Add your owner mobile phone number first so verification OTPs can be sent via Android SIM Gateway.', 'warning')
        return redirect(url_for('owner_account'))
    if not phone and role == 'developer':
        flash('Add your developer mobile phone number first so verification OTPs can be sent via SMS Gateway.', 'warning')
        return redirect(url_for('developer_account'))
    masked_phone = mask_phone(phone) if phone else 'N/A'
    sms_ready = bool(get_sms_config()['url'])

    if request.method == 'GET':
        if not phone:
            flash('No phone number linked to your account. Ask your construction owner to add your phone first.', 'warning')
        elif not sms_ready:
            msg = 'Android SIM SMS gateway is not configured. Configure it in SMS Gateway settings first.' if role == 'developer' else 'Android SIM SMS gateway is not configured. Contact the developer.'
            flash(msg, 'warning')
        return render(CHANGE_PWD, step='request', masked_phone=masked_phone, has_phone=bool(phone), token=None)

    step = request.form.get('step', 'request')
    if step == 'request':
        if not phone:
            flash('Cannot send OTP: no phone number linked to this account.', 'danger')
            return render(CHANGE_PWD, step='request', masked_phone=masked_phone, has_phone=False, token=None)
        if not sms_ready:
            msg = 'Android SIM SMS gateway is not configured. Configure it in SMS Gateway settings first.' if role == 'developer' else 'Android SIM SMS gateway is not configured. Contact the developer.'
            flash(msg, 'danger')
            return render(CHANGE_PWD, step='request', masked_phone=masked_phone, has_phone=True, token=None)
        session.pop('chpwd_token', None)
        otp = store_otp(user_id, 'change')
        try:
            send_sms(
                phone,
                f'{APP_BRAND}: Your password change OTP is {otp}. Valid for {OTP_EXPIRY_MINUTES} minutes. Do not share.',
            )
        except (HTTPError, URLError, OSError, RuntimeError, ValueError) as exc:
            app.logger.exception('Failed to send password change OTP via Android SIM Gateway')
            invalidate_otp(user_id, 'change')
            flash(f'Could not send OTP via Android SIM Gateway: {exc}', 'danger')
            return render(CHANGE_PWD, step='request', masked_phone=masked_phone, has_phone=True, token=None)
        flash(f'Verification OTP sent to {masked_phone}.', 'success')
        return render(CHANGE_PWD, step='verify', masked_phone=masked_phone, has_phone=True, token=None)

    elif step == 'verify':
        otp_input = (request.form.get('otp') or '').strip()
        if not verify_otp(user_id, otp_input, 'change'):
            flash('Incorrect or expired OTP. Please try again.', 'danger')
            return render(CHANGE_PWD, step='verify', masked_phone=masked_phone, has_phone=True, token=None)
        token = ''.join(random.choices(string.ascii_letters + string.digits, k=32))
        session['chpwd_token'] = token
        return render(CHANGE_PWD, step='newpwd', masked_phone=masked_phone, has_phone=True, token=token)

    elif step == 'newpwd':
        token = request.form.get('token', '')
        if session.get('chpwd_token') != token:
            flash('Session expired. Please start again.', 'danger')
            return render(CHANGE_PWD, step='request', masked_phone=masked_phone, has_phone=bool(phone), token=None)
        password = request.form.get('password', '')
        confirm = request.form.get('confirm', '')
        if len(password) < 8:
            flash('Password must be at least 8 characters.', 'danger')
            return render(CHANGE_PWD, step='newpwd', masked_phone=masked_phone, has_phone=True, token=token)
        if password != confirm:
            flash('Passwords do not match.', 'danger')
            return render(CHANGE_PWD, step='newpwd', masked_phone=masked_phone, has_phone=True, token=token)
        with conn() as c:
            c.execute('UPDATE users SET password_hash=? WHERE id=?', (generate_password_hash(password), user_id))
        session.pop('chpwd_token', None)
        flash('Password changed successfully!', 'success')
        return redirect(url_for('home'))

    return redirect(url_for('change_password'))


# -------------------- Developer Routes --------------------

@app.route('/developer')
@protect('developer')
def developer_home():
    today_str = date.today().isoformat()
    with conn() as c:
        _sync_expired_owners(c)
        owners = c.execute(
            """SELECT o.*,
                (SELECT u.username FROM users u WHERE u.owner_id=o.id AND u.role='owner' ORDER BY u.id LIMIT 1) username,
                (SELECT COUNT(*) FROM workers w WHERE w.owner_id=o.id AND w.active=1) worker_count,
                (SELECT COUNT(*) FROM attendance a JOIN workers w ON w.id=a.worker_id WHERE w.owner_id=o.id AND a.work_date=?) today_att
               FROM owners o
               ORDER BY o.active DESC, o.name ASC""",
            (today_str,),
        ).fetchall()
        total_owners = len(owners)
        active_owners = sum(1 for o in owners if o['active'])
        total_workers = c.execute(
            'SELECT COUNT(*) FROM workers w JOIN owners o ON o.id=w.owner_id WHERE w.active=1 AND o.active=1'
        ).fetchone()[0]
        today_att = c.execute(
            'SELECT COUNT(*) FROM attendance a JOIN workers w ON w.id=a.worker_id JOIN owners o ON o.id=w.owner_id WHERE a.work_date=? AND o.active=1',
            (today_str,),
        ).fetchone()[0]
    stats = [
        ('Construction Owners', active_owners, f'{total_owners} total registered', 'building', 'blue'),
        ('Active Workers', total_workers, 'Across active constructions', 'users', 'indigo'),
        ('Attendance Today', today_att, fmt_dmy(today_str), 'check_circle', 'emerald'),
        ('Unique Worker Logins', _count_worker_users(), 'Portal accounts', 'user', 'amber'),
    ]
    return render(DEV_DASH, owners=owners, stats=stats)


def _count_worker_users():
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM users WHERE role='worker'").fetchone()[0]


@app.route('/developer/owners/add', methods=['GET', 'POST'])
@protect('developer')
def add_owner():
    if request.method == 'POST':
        return _save_owner(None)
    return render(OWNER_FORM, owner=None, owner_user=None)


@app.route('/developer/owners/<int:oid>/edit', methods=['GET', 'POST'])
@protect('developer')
def edit_owner(oid):
    with conn() as c:
        owner = c.execute('SELECT * FROM owners WHERE id=?', (oid,)).fetchone()
        owner_user = c.execute("SELECT * FROM users WHERE owner_id=? AND role='owner' ORDER BY id LIMIT 1", (oid,)).fetchone()
    if not owner:
        abort(404)
    if request.method == 'POST':
        return _save_owner(oid)
    return render(OWNER_FORM, owner=owner, owner_user=owner_user)


def _save_owner(oid):
    f = request.form
    name = (f.get('name') or '').strip()
    owner_name = (f.get('owner_name') or '').strip()
    phone = (f.get('phone') or '').strip()
    location = (f.get('location') or '').strip()
    username = (f.get('username') or '').strip()
    password = f.get('password') or ''
    active = 1 if (not oid or f.get('active') == '1') else 0
    deactivate_after = (f.get('deactivate_after') or '').strip() or None

    with conn() as c:
        existing_owner = c.execute('SELECT * FROM owners WHERE id=?', (oid,)).fetchone() if oid else None
        existing_user = c.execute("SELECT * FROM users WHERE owner_id=? AND role='owner' ORDER BY id LIMIT 1", (oid,)).fetchone() if oid else None

    if deactivate_after:
        try:
            parsed_deact = date.fromisoformat(deactivate_after)
        except ValueError:
            flash('Enter a valid auto-deactivate date.', 'danger')
            return render(OWNER_FORM, owner=existing_owner, owner_user=existing_user)
        if active and parsed_deact < date.today():
            flash('Auto-deactivate date cannot be in the past for an active owner. Pick today or a future date, or clear it.', 'danger')
            return render(OWNER_FORM, owner=existing_owner, owner_user=existing_user)

    if not name or not owner_name or not username:
        flash('Construction name, owner name, and login username are required.', 'danger')
        return render(OWNER_FORM, owner=existing_owner, owner_user=existing_user)
    if not oid and len(password) < 8:
        flash('Password must be at least 8 characters.', 'danger')
        return render(OWNER_FORM, owner=None, owner_user=None)
    if oid and password and len(password) < 8:
        flash('New password must be at least 8 characters (or leave blank to keep current).', 'danger')
        return render(OWNER_FORM, owner=existing_owner, owner_user=existing_user)

    try:
        with conn() as c:
            if oid:
                conflict = c.execute(
                    'SELECT id FROM users WHERE lower(username)=lower(?) AND id<>?',
                    (username, existing_user['id'] if existing_user else -1),
                ).fetchone()
                if conflict:
                    flash('That login username is already in use.', 'danger')
                    return render(OWNER_FORM, owner=existing_owner, owner_user=existing_user)
                c.execute(
                    'UPDATE owners SET name=?, owner_name=?, phone=?, location=?, active=?, deactivate_after=? WHERE id=?',
                    (name, owner_name, phone, location, active, deactivate_after, oid),
                )
                if existing_user:
                    if password:
                        c.execute(
                            'UPDATE users SET username=?, phone=?, password_hash=? WHERE id=?',
                            (username, phone or None, generate_password_hash(password), existing_user['id']),
                        )
                    else:
                        c.execute(
                            'UPDATE users SET username=?, phone=? WHERE id=?',
                            (username, phone or None, existing_user['id']),
                        )
                elif password:
                    c.execute(
                        'INSERT INTO users(username, password_hash, role, owner_id, phone) VALUES(?,?,?,?,?)',
                        (username, generate_password_hash(password), 'owner', oid, phone or None),
                    )
                flash(f'Construction owner "{name}" updated successfully.', 'success')
            else:
                if c.execute('SELECT id FROM users WHERE lower(username)=lower(?)', (username,)).fetchone():
                    flash('That login username already exists.', 'danger')
                    return render(OWNER_FORM, owner=None, owner_user=None)
                code = _next_owner_code(c)
                cur = c.execute(
                    'INSERT INTO owners(code, name, owner_name, phone, location, active, created_at, deactivate_after) VALUES(?,?,?,?,?,1,?,?)',
                    (code, name, owner_name, phone, location, date.today().isoformat(), deactivate_after),
                )
                new_oid = cur.lastrowid
                c.execute(
                    'INSERT INTO users(username, password_hash, role, owner_id, phone) VALUES(?,?,?,?,?)',
                    (username, generate_password_hash(password), 'owner', new_oid, phone or None),
                )
                flash(f'Construction owner "{name}" ({code}) created with login "{username}".', 'success')
        return redirect(url_for('developer_home'))
    except sqlite3.IntegrityError:
        flash('Username or owner code already exists.', 'danger')
        return render(OWNER_FORM, owner=existing_owner, owner_user=existing_user)


@app.route('/developer/owners/<int:oid>/delete', methods=['POST'])
@protect('developer')
def delete_owner(oid):
    with conn() as c:
        owner = c.execute('SELECT * FROM owners WHERE id=?', (oid,)).fetchone()
        if not owner:
            abort(404)
        worker_rows = c.execute('SELECT id, user_id, photo FROM workers WHERE owner_id=?', (oid,)).fetchall()
        affected_user_ids = {r['user_id'] for r in worker_rows if r['user_id']}
        photos = [r['photo'] for r in worker_rows if r['photo']]
        c.execute('DELETE FROM owners WHERE id=?', (oid,))
        for uid in affected_user_ids:
            remaining = c.execute('SELECT COUNT(*) FROM workers WHERE user_id=?', (uid,)).fetchone()[0]
            if remaining == 0:
                c.execute("DELETE FROM users WHERE id=? AND role='worker'", (uid,))
    for p in photos:
        if Path(p).name == p:
            fp = UPLOADS / p
            if fp.is_file():
                fp.unlink()
    flash(f'Construction owner "{owner["name"]}" and its site records deleted.', 'success')
    return redirect(url_for('developer_home'))


@app.route('/developer/account', methods=['GET', 'POST'])
@protect('developer')
def developer_account():
    user_id = session['user_id']
    with conn() as c:
        u = c.execute("SELECT * FROM users WHERE id=? AND role='developer'", (user_id,)).fetchone()
    if not u:
        abort(404)
    if request.method == 'GET':
        return render(DEV_ACCOUNT, username=u['username'], phone=u['phone'])

    username = (request.form.get('username') or '').strip()
    phone = (request.form.get('phone') or '').strip()
    current_password = request.form.get('current_password') or ''
    if not check_password_hash(u['password_hash'], current_password):
        flash('Current password is incorrect.', 'danger')
        return render(DEV_ACCOUNT, username=username or u['username'], phone=phone or u['phone'])
    if not username:
        flash('Enter a developer username.', 'danger')
        return render(DEV_ACCOUNT, username=u['username'], phone=phone)
    if not phone or len(normalize_phone_digits(phone)) < 10:
        flash('Enter a valid mobile phone number (at least 10 digits) for OTP verification.', 'danger')
        return render(DEV_ACCOUNT, username=username, phone=phone)
    try:
        with conn() as c:
            if c.execute('SELECT id FROM users WHERE lower(username)=lower(?) AND id<>?', (username, user_id)).fetchone():
                flash('That username is already in use.', 'danger')
                return render(DEV_ACCOUNT, username=username, phone=phone)
            c.execute('UPDATE users SET username=?, phone=? WHERE id=?', (username, phone, user_id))
    except sqlite3.IntegrityError:
        flash('That username is already in use.', 'danger')
        return render(DEV_ACCOUNT, username=username, phone=phone)
    session['username'] = username
    flash('Developer username and phone updated successfully.', 'success')
    return redirect(url_for('developer_account'))


@app.route('/developer/sms-settings', methods=['GET', 'POST'])
@protect('developer')
def developer_sms_settings():
    if request.method == 'POST':
        action = request.form.get('action', 'save')
        if action == 'test':
            test_phone = (request.form.get('test_phone') or '').strip()
            if not test_phone:
                flash('Enter a test mobile number.', 'danger')
                return redirect(url_for('developer_sms_settings'))
            try:
                send_sms(test_phone, f'{APP_BRAND}: Test SMS from Android SIM Gateway is working!')
                flash(f'Test SMS sent successfully to {test_phone}!', 'success')
            except (HTTPError, URLError, OSError, RuntimeError, ValueError) as exc:
                app.logger.exception('Test SMS failed')
                flash(f'Test SMS failed: {exc}', 'danger')
            return redirect(url_for('developer_sms_settings'))

        mode = (request.form.get('mode') or 'traccar').strip().lower()
        if mode not in SMS_GATEWAY_MODES:
            mode = 'traccar'
        url = (request.form.get('url') or '').strip()
        token = (request.form.get('token') or '').strip()
        username = (request.form.get('username') or '').strip()
        password = (request.form.get('password') or '').strip()
        country_code = (request.form.get('country_code') or '+91').strip() or '+91'
        sim_slot = (request.form.get('sim_slot') or '').strip()
        if sim_slot not in ('', '1', '2'):
            sim_slot = ''
        if not url:
            flash('Gateway Endpoint URL is required.', 'danger')
            return redirect(url_for('developer_sms_settings'))
        save_sms_config({
            'sms_gateway_mode': mode,
            'sms_gateway_url': url,
            'sms_gateway_token': token,
            'sms_gateway_user': username,
            'sms_gateway_pass': password,
            'sms_country_code': country_code,
            'sms_sim_slot': sim_slot,
        })
        flash('Android SIM SMS Gateway settings saved.', 'success')
        return redirect(url_for('developer_sms_settings'))

    return render(
        SMS_SETTINGS,
        cfg=get_sms_config(),
        modes=SMS_GATEWAY_MODES,
        back_url=url_for('developer_home'),
        scope_note='Configure the platform Android SIM SMS Gateway (developer-only) for all password OTPs and worker wage settlement alerts.',
        fallback_available=False,
    )


# -------------------- Construction Owner Routes --------------------

@app.route('/owner/account', methods=['GET', 'POST'])
@protect('owner')
def owner_account():
    user_id = session['user_id']
    owner_id = session['owner_id']
    with conn() as c:
        u = c.execute("SELECT * FROM users WHERE id=? AND role='owner'", (user_id,)).fetchone()
        owner = c.execute('SELECT * FROM owners WHERE id=?', (owner_id,)).fetchone()
    if not u or not owner:
        abort(404)
    if request.method == 'GET':
        return render(OWNER_ACCOUNT, username=u['username'], phone=u['phone'] or owner['phone'], owner=owner)

    cname = (request.form.get('construction_name') or '').strip()
    oname = (request.form.get('owner_name') or '').strip()
    username = (request.form.get('username') or '').strip()
    phone = (request.form.get('phone') or '').strip()
    current_password = request.form.get('current_password') or ''
    if not check_password_hash(u['password_hash'], current_password):
        flash('Current password is incorrect.', 'danger')
        return render(OWNER_ACCOUNT, username=username or u['username'], phone=phone or u['phone'], owner=owner)
    if not cname or not oname or not username:
        flash('Construction name, owner name, and username are required.', 'danger')
        return render(OWNER_ACCOUNT, username=u['username'], phone=phone, owner=owner)
    if not phone or len(normalize_phone_digits(phone)) < 10:
        flash('Enter a valid mobile phone number (at least 10 digits) for OTP verification.', 'danger')
        return render(OWNER_ACCOUNT, username=username, phone=phone, owner=owner)
    try:
        with conn() as c:
            if c.execute('SELECT id FROM users WHERE lower(username)=lower(?) AND id<>?', (username, user_id)).fetchone():
                flash('That username is already in use.', 'danger')
                return render(OWNER_ACCOUNT, username=username, phone=phone, owner=owner)
            c.execute('UPDATE users SET username=?, phone=? WHERE id=?', (username, phone, user_id))
            c.execute('UPDATE owners SET name=?, owner_name=?, phone=? WHERE id=?', (cname, oname, phone, owner_id))
    except sqlite3.IntegrityError:
        flash('That username is already in use.', 'danger')
        return render(OWNER_ACCOUNT, username=username, phone=phone, owner=owner)
    session['username'] = username
    session['owner_name'] = cname
    flash('Owner account details updated successfully.', 'success')
    return redirect(url_for('owner_account'))


@app.route('/owner')
@protect('owner')
def owner_home():
    owner_id = session['owner_id']
    period = request.args.get('period', date.today().strftime('%Y-%m'))
    period = period if valid_period(period) else date.today().strftime('%Y-%m')
    q = request.args.get('q', '').strip()
    with conn() as c:
        owner = c.execute('SELECT * FROM owners WHERE id=?', (owner_id,)).fetchone()
        total = c.execute('SELECT COUNT(*) FROM workers WHERE owner_id=? AND active=1', (owner_id,)).fetchone()[0]
        att = c.execute(
            'SELECT COUNT(*) FROM attendance a JOIN workers w ON w.id=a.worker_id WHERE w.owner_id=? AND a.work_date=?',
            (owner_id, date.today().isoformat()),
        ).fetchone()[0]
        workers = c.execute(
            """SELECT w.*,
                (SELECT COUNT(*) FROM attendance a WHERE a.worker_id=w.id AND substr(a.work_date,1,7)=?) entries,
                (SELECT COALESCE(SUM(CASE WHEN a.status='Present' THEN w.wage WHEN a.status='Half-day' THEN w.wage*0.5 ELSE 0 END), 0)
                 FROM attendance a WHERE a.worker_id=w.id AND substr(a.work_date,1,7)=? AND a.settlement_id IS NULL) unsettled_earned,
                (SELECT COALESCE(SUM(CASE WHEN a.status='Present' THEN 1.0 WHEN a.status='Half-day' THEN 0.5 ELSE 0 END), 0)
                 FROM attendance a WHERE a.worker_id=w.id AND substr(a.work_date,1,7)=? AND a.settlement_id IS NULL) unsettled_days,
                (SELECT COALESCE(SUM(s.salary), 0) FROM settlements s WHERE s.worker_id=w.id AND s.period=?) settled_earned,
                (SELECT COUNT(*) FROM settlements s WHERE s.worker_id=w.id AND s.period=?) settled_count,
                (SELECT MAX(s.settlement_date) FROM settlements s WHERE s.worker_id=w.id AND s.period=?) latest_settlement_date
               FROM workers w
               WHERE w.owner_id=? AND w.active=1
               ORDER BY w.name""",
            (period, period, period, period, period, period, owner_id),
        ).fetchall()

    enriched = []
    for w in workers:
        d = dict(w)
        d['earned'] = (d['settled_earned'] or 0) + (d['unsettled_earned'] or 0)
        enriched.append(d)

    pending_workers = sum(1 for w in enriched if w['unsettled_days'] > 0)
    totalw = sum(w['earned'] for w in enriched)
    non_settled_amount = sum(w['unsettled_earned'] for w in enriched)
    stats = [
        ('Active workers', total, 'Your workforce', 'users', 'blue'),
        ('Attendance entries today', att, date.today().strftime('%d/%m/%Y'), 'check_circle', 'emerald'),
        ('Total wages', f'₹{totalw:,.0f}', period, 'wallet', 'indigo'),
        ('Non-Settled Amount', f'₹{non_settled_amount:,.2f}', f'{pending_workers} workers with pending wages · {period}', 'clock', 'amber'),
    ]
    return render(OWNER_DASH, owner=owner, workers=enriched, period=period, stats=stats, q=q)


@app.route('/owner/workers/add', methods=['GET', 'POST'])
@protect('owner')
def add_worker():
    if request.method == 'POST':
        return save_worker(None)
    return render_worker_form(None)


@app.route('/owner/workers/<int:wid>/edit', methods=['GET', 'POST'])
@protect('owner')
def edit_worker(wid):
    owner_id = session['owner_id']
    with conn() as c:
        w = c.execute('SELECT * FROM workers WHERE id=? AND owner_id=?', (wid, owner_id)).fetchone()
    if not w:
        abort(404)
    if request.method == 'POST':
        return save_worker(wid)
    return render_worker_form(w)


@app.route('/owner/workers/<int:wid>/delete', methods=['POST'])
@protect('owner')
def delete_worker(wid):
    owner_id = session['owner_id']
    with conn() as c:
        w = c.execute('SELECT id, user_id, photo FROM workers WHERE id=? AND owner_id=?', (wid, owner_id)).fetchone()
        if not w:
            abort(404)
        c.execute('DELETE FROM workers WHERE id=? AND owner_id=?', (wid, owner_id))
        if w['user_id']:
            remaining = c.execute('SELECT COUNT(*) FROM workers WHERE user_id=?', (w['user_id'],)).fetchone()[0]
            if remaining == 0:
                c.execute("DELETE FROM users WHERE id=? AND role='worker'", (w['user_id'],))
    if w['photo'] and Path(w['photo']).name == w['photo']:
        photo = UPLOADS / w['photo']
        if photo.is_file():
            photo.unlink()
    flash('Worker and linked attendance and settlement records deleted from your construction.', 'success')
    return redirect(url_for('owner_home'))


def _find_existing_worker_user(c, query_val):
    q = (query_val or '').strip()
    if not q:
        return None
    u = c.execute("SELECT * FROM users WHERE lower(username)=lower(?) AND role='worker'", (q,)).fetchone()
    if u:
        return u
    if q.replace('+', '').replace(' ', '').replace('-', '').isdigit():
        return find_user_by_phone(q, role_filter='worker')
    return None


def save_worker(wid):
    owner_id = session['owner_id']
    f = request.form
    name = f.get('name', '').strip()
    job = f.get('job', '')
    phone = f.get('phone', '').strip()
    try:
        wage = float(f.get('wage', ''))
    except ValueError:
        wage = -1

    with conn() as c:
        existing_w = c.execute('SELECT * FROM workers WHERE id=? AND owner_id=?', (wid, owner_id)).fetchone() if wid else None
    if wid and not existing_w:
        abort(404)

    if not name or job not in JOBS or wage < 0:
        flash('Enter a name, valid job type and non-negative daily wage.', 'danger')
        return render_worker_form(existing_w, form_data=f)

    photo = None
    upload = request.files.get('photo')
    if upload and upload.filename:
        ext = Path(upload.filename).suffix.lower()
        if ext not in {'.png', '.jpg', '.jpeg', '.webp'}:
            flash('Photo must be PNG, JPG, JPEG or WEBP.', 'danger')
            return render_worker_form(existing_w, form_data=f)
        photo = datetime.now().strftime('%Y%m%d%H%M%S%f') + ext
        upload.save(UPLOADS / photo)

    try:
        with conn() as c:
            if wid:
                c.execute(
                    'UPDATE workers SET name=?,job=?,phone=?,wage=?,photo=COALESCE(?,photo) WHERE id=? AND owner_id=?',
                    (name, job, phone, wage, photo, wid, owner_id),
                )
                if existing_w['user_id'] and phone:
                    cnt = c.execute('SELECT COUNT(*) FROM workers WHERE user_id=?', (existing_w['user_id'],)).fetchone()[0]
                    if cnt == 1:
                        c.execute('UPDATE users SET phone=? WHERE id=?', (phone, existing_w['user_id']))
                flash('Worker details saved successfully.', 'success')
            else:
                link_mode = f.get('link_mode', 'new')
                if link_mode == 'existing':
                    existing_login = (f.get('existing_login') or '').strip()
                    target_user = _find_existing_worker_user(c, existing_login)
                    if not target_user:
                        flash('No existing worker account found with that username or phone number.', 'danger')
                        return render_worker_form(None, form_data=f)
                    already = c.execute(
                        'SELECT id FROM workers WHERE owner_id=? AND user_id=? AND active=1',
                        (owner_id, target_user['id']),
                    ).fetchone()
                    if already:
                        flash('This worker account is already registered under your construction.', 'warning')
                        return render_worker_form(None, form_data=f)
                    resolved_phone = phone or target_user['phone'] or ''
                    code = _next_worker_code(c, owner_id)
                    c.execute(
                        'INSERT INTO workers(owner_id,user_id,code,name,job,phone,wage,photo) VALUES(?,?,?,?,?,?,?,?)',
                        (owner_id, target_user['id'], code, name, job, resolved_phone, wage, photo),
                    )
                    flash(f'Worker added and linked to existing login "{target_user["username"]}".', 'success')
                else:
                    username = f.get('username', '').strip()
                    password = f.get('password', '')
                    if not username or len(password) < 8:
                        flash('Username is required and password must be at least 8 characters.', 'danger')
                        return render_worker_form(None, form_data=f)
                    if c.execute('SELECT id FROM users WHERE lower(username)=lower(?)', (username,)).fetchone():
                        flash('Login username already exists. If this worker already works at another construction, choose "Link existing worker account".', 'danger')
                        return render_worker_form(None, form_data=f)
                    cur_u = c.execute(
                        'INSERT INTO users(username,password_hash,role,phone) VALUES(?,?,?,?)',
                        (username, generate_password_hash(password), 'worker', phone or None),
                    )
                    code = _next_worker_code(c, owner_id)
                    c.execute(
                        'INSERT INTO workers(owner_id,user_id,code,name,job,phone,wage,photo) VALUES(?,?,?,?,?,?,?,?)',
                        (owner_id, cur_u.lastrowid, code, name, job, phone, wage, photo),
                    )
                    flash('Worker profile and login created successfully.', 'success')
        return redirect(url_for('owner_home'))
    except sqlite3.IntegrityError:
        flash('Login username or worker code already exists.', 'danger')
        return render_worker_form(existing_w, form_data=f)


@app.route('/owner/attendance', methods=['GET', 'POST'])
@protect('owner')
def attendance():
    owner_id = session['owner_id']
    today_date = date.today()
    today_str = today_date.isoformat()
    day = request.values.get('day', today_str)
    q = request.values.get('q', '').strip()
    try:
        parsed_day = date.fromisoformat(day)
    except ValueError:
        parsed_day = today_date
        day = today_str
    if request.method == 'GET' and parsed_day > today_date:
        flash('Attendance cannot be marked in advance for future dates.', 'warning')
        return redirect(url_for('attendance', day=today_str))
    with conn() as c:
        if request.method == 'POST':
            day = request.form.get('day', today_str)
            try:
                parsed_post_day = date.fromisoformat(day)
            except ValueError:
                flash('Enter a valid date.', 'danger')
                return redirect(url_for('attendance'))
            redirect_params = {'day': day}
            if q:
                redirect_params['q'] = q
            if parsed_post_day > today_date:
                flash('Attendance cannot be marked in advance for future dates.', 'danger')
                return redirect(url_for('attendance', day=today_str))
            if parsed_post_day < today_date:
                flash('Attendance cannot be marked for past dates.', 'danger')
                return redirect(url_for('attendance', **redirect_params))
            wid = request.form.get('wid', type=int)
            if not wid:
                flash('Select a specific worker to mark attendance.', 'warning')
                return redirect(url_for('attendance', **redirect_params))
            w = c.execute('SELECT id, name FROM workers WHERE id=? AND owner_id=? AND active=1', (wid, owner_id)).fetchone()
            if not w:
                abort(404)
            s = request.form.get('status')
            if s not in STATUSES:
                flash('Select a valid attendance status.', 'danger')
                return redirect(url_for('attendance', **redirect_params))
            existing = c.execute(
                'SELECT status FROM attendance WHERE worker_id=? AND work_date=?',
                (wid, day),
            ).fetchone()
            if existing:
                flash(
                    f"Attendance for {w['name']} on {fmt_dmy(day)} was already marked ({existing['status']}) and cannot be submitted multiple times.",
                    'warning',
                )
            else:
                c.execute(
                    'INSERT OR IGNORE INTO attendance(worker_id,work_date,status) VALUES(?,?,?)',
                    (wid, day, s),
                )
                flash(f"Attendance ({s}) saved for {w['name']} on {fmt_dmy(day)}.", 'success')
            return redirect(url_for('attendance', **redirect_params))
        workers = c.execute(
            """SELECT w.*, a.status, a.settlement_id, s.settlement_date
               FROM workers w
               LEFT JOIN attendance a ON a.worker_id=w.id AND a.work_date=?
               LEFT JOIN settlements s ON s.id=a.settlement_id
               WHERE w.owner_id=? AND w.active=1
               ORDER BY w.name""",
            (day, owner_id),
        ).fetchall()
    is_past = parsed_day < today_date
    has_unmarked = any(w['status'] is None for w in workers)
    return render(ATTEND, workers=workers, day=day, q=q, is_past=is_past, has_unmarked=has_unmarked)


@app.route('/owner/settlements', methods=['GET', 'POST'])
@protect('owner')
def settlements():
    owner_id = session['owner_id']
    owner_name = session.get('owner_name') or APP_BRAND
    period = request.values.get('period', date.today().strftime('%Y-%m'))
    period = period if valid_period(period) else date.today().strftime('%Y-%m')
    q = request.args.get('q', '').strip()
    with conn() as c:
        if request.method == 'POST':
            action = request.form.get('action', 'settle')
            period = request.form.get('period', period)
            settled = request.form.get('settled', '')
            try:
                date.fromisoformat(settled)
            except ValueError:
                flash('Enter a valid settlement date.', 'danger')
                return redirect(url_for('settlements', period=period))

            if action == 'update_date':
                sid = request.form.get('sid', type=int)
                srow = c.execute(
                    'SELECT s.id FROM settlements s JOIN workers w ON w.id=s.worker_id WHERE s.id=? AND s.period=? AND w.owner_id=?',
                    (sid, period, owner_id),
                ).fetchone()
                if not srow:
                    abort(404)
                c.execute('UPDATE settlements SET settlement_date=? WHERE id=?', (settled, sid))
                flash('Settlement date updated.', 'success')
                return redirect(url_for('settlements', period=period))

            wid = request.form.get('wid', type=int)
            w = c.execute('SELECT * FROM workers WHERE id=? AND owner_id=? AND active=1', (wid, owner_id)).fetchone()
            if not w:
                abort(404)
            p, h, a, days, salary, from_date, to_date = calc_unsettled(c, wid, period)
            if days <= 0:
                flash('This worker has no unsettled paid attendance days for this period.', 'warning')
                return redirect(url_for('settlements', period=period))
            cur = c.execute(
                'INSERT INTO settlements(worker_id,period,settlement_date,days,salary,from_date,to_date) VALUES(?,?,?,?,?,?,?)',
                (wid, period, settled, days, salary, from_date, to_date),
            )
            new_sid = cur.lastrowid
            c.execute(
                'UPDATE attendance SET settlement_id=? WHERE worker_id=? AND substr(work_date,1,7)=? AND settlement_id IS NULL',
                (new_sid, wid, period),
            )
            c.commit()

            flash(f'Payment of ₹{salary:,.2f} marked as settled for {w["name"]}. PDF slip is now available.', 'success')
            worker_phone = (w['phone'] or '').strip()
            if not worker_phone:
                flash(f'No phone number saved for {w["name"]}, so settlement SMS was not sent.', 'warning')
            elif not get_sms_config()['url']:
                flash('Android SIM SMS Gateway is not configured, so settlement SMS was not sent.', 'warning')
            else:
                range_txt = f'{from_date} to {to_date}' if (from_date and to_date and from_date != to_date) else (from_date or period)
                sms_msg = (
                    f"{owner_name}: Hello {w['name']}, your wages of Rs.{salary:,.2f} "
                    f"for {days:.1f} day(s) ({range_txt}) have been settled on {settled}."
                )
                try:
                    send_sms(worker_phone, sms_msg)
                    flash(f'Settlement SMS sent to {w["name"]} ({mask_phone(worker_phone)}).', 'info')
                except (HTTPError, URLError, OSError, RuntimeError, ValueError) as exc:
                    app.logger.exception('Failed to send settlement SMS')
                    flash(f'Settlement saved, but SMS could not be sent: {exc}', 'warning')
            return redirect(url_for('settlements', period=period))

        pending_raw = c.execute(
            """SELECT w.*,
                SUM(CASE WHEN a.status='Present' THEN 1 ELSE 0 END) present,
                SUM(CASE WHEN a.status='Half-day' THEN 1 ELSE 0 END) half,
                SUM(CASE WHEN a.status='Absent' THEN 1 ELSE 0 END) absent,
                COALESCE(SUM(CASE WHEN a.status='Present' THEN 1.0 WHEN a.status='Half-day' THEN 0.5 ELSE 0 END), 0) unsettled_days,
                COALESCE(SUM(CASE WHEN a.status='Present' THEN w.wage WHEN a.status='Half-day' THEN w.wage*0.5 ELSE 0 END), 0) salary,
                MIN(a.work_date) from_date,
                MAX(a.work_date) to_date,
                (SELECT COUNT(*) FROM settlements s WHERE s.worker_id=w.id AND s.period=?) settled_count
               FROM workers w
               LEFT JOIN attendance a ON a.worker_id=w.id AND substr(a.work_date,1,7)=? AND a.settlement_id IS NULL
               WHERE w.owner_id=? AND w.active=1
               GROUP BY w.id
               ORDER BY w.name""",
            (period, period, owner_id),
        ).fetchall()
        pending_rows = [r for r in pending_raw if r['unsettled_days'] > 0 or r['settled_count'] == 0]

        settled_rows = c.execute(
            """SELECT s.id sid, s.settlement_date, s.days, s.salary, s.from_date, s.to_date,
                w.id, w.code, w.name, w.job, w.phone,
                SUM(CASE WHEN a.status='Present' THEN 1 ELSE 0 END) present,
                SUM(CASE WHEN a.status='Half-day' THEN 1 ELSE 0 END) half,
                SUM(CASE WHEN a.status='Absent' THEN 1 ELSE 0 END) absent
               FROM settlements s
               JOIN workers w ON w.id=s.worker_id
               LEFT JOIN attendance a ON a.settlement_id=s.id
               WHERE s.period=? AND w.owner_id=? AND w.active=1
               GROUP BY s.id
               ORDER BY s.settlement_date DESC, s.id DESC, w.name ASC""",
            (period, owner_id),
        ).fetchall()

    return render(SETTLE, pending_rows=pending_rows, settled_rows=settled_rows, period=period, q=q)


# -------------------- Worker Routes --------------------

@app.route('/worker')
@protect('worker')
def worker_home():
    uid = session['user_id']
    period = request.args.get('period', date.today().strftime('%Y-%m'))
    period = period if valid_period(period) else date.today().strftime('%Y-%m')
    selected_wid = request.args.get('wid', type=int)

    with conn() as c:
        site_rows = c.execute(
            """SELECT w.*, o.name AS owner_name, o.owner_name AS owner_person, o.location AS owner_location, o.code AS owner_code
               FROM workers w
               JOIN owners o ON o.id = w.owner_id
               WHERE w.user_id = ? AND w.active = 1 AND o.active = 1
               ORDER BY o.name ASC, w.id ASC""",
            (uid,),
        ).fetchall()

        sites = []
        for r in site_rows:
            d = dict(r)
            p, h, a, days, salary = calc(c, r['id'], period)
            _, _, _, unsettled_days, unsettled_salary, unsettled_from, unsettled_to = calc_unsettled(c, r['id'], period)
            settled_count = c.execute('SELECT COUNT(*) FROM settlements WHERE worker_id=? AND period=?', (r['id'], period)).fetchone()[0]
            d.update(
                present=p,
                half=h,
                absent=a,
                days=days,
                salary=salary,
                unsettled_days=unsettled_days,
                unsettled_salary=unsettled_salary,
                unsettled_from=unsettled_from,
                unsettled_to=unsettled_to,
                settled_count=settled_count,
            )
            sites.append(d)

        selected_site = None
        if sites:
            selected_site = next((s for s in sites if s['id'] == selected_wid), sites[0])
            att = c.execute(
                """SELECT a.work_date, a.status, s.settlement_date
                   FROM attendance a
                   LEFT JOIN settlements s ON s.id=a.settlement_id
                   WHERE a.worker_id=? AND substr(a.work_date,1,7)=?
                   ORDER BY a.work_date DESC""",
                (selected_site['id'], period),
            ).fetchall()
            settle_list = c.execute(
                'SELECT * FROM settlements WHERE worker_id=? AND period=? ORDER BY settlement_date DESC, id DESC',
                (selected_site['id'], period),
            ).fetchall()
        else:
            att = []
            settle_list = []

    total_days = sum(s['days'] for s in sites)
    total_salary = sum(s['salary'] for s in sites)
    total_unsettled = sum(s['unsettled_salary'] for s in sites)
    overall_stats = [
        ('Constructions', len(sites), 'Active sites you work at', 'building', 'blue'),
        ('Total paid days', f'{total_days:.1f}', f'All sites · {period}', 'calendar', 'indigo'),
        ('Total earned', f'₹{total_salary:,.2f}', f'Estimated · {period}', 'wallet', 'emerald'),
        ('Pending (Unsettled)', f'₹{total_unsettled:,.2f}', 'Waiting for settlement', 'clock', 'amber'),
    ]
    display_name = selected_site['name'] if selected_site else session.get('username', 'Worker')
    return render(
        WORKER,
        display_name=display_name,
        sites=sites,
        selected_site=selected_site,
        period=period,
        attendance=att,
        settlements=settle_list,
        overall_stats=overall_stats,
    )


@app.route('/worker/slip/<period>')
@protect('worker')
def slip(period):
    if not valid_period(period):
        abort(400)
    uid = session['user_id']
    wid = request.args.get('wid', type=int)
    sid = request.args.get('sid', type=int)
    with conn() as c:
        if wid:
            w = c.execute(
                """SELECT w.*, o.name AS owner_name, o.owner_name AS owner_person
                   FROM workers w JOIN owners o ON o.id=w.owner_id
                   WHERE w.id=? AND w.user_id=? AND w.active=1 AND o.active=1""",
                (wid, uid),
            ).fetchone()
        else:
            w = c.execute(
                """SELECT w.*, o.name AS owner_name, o.owner_name AS owner_person
                   FROM workers w JOIN owners o ON o.id=w.owner_id
                   WHERE w.user_id=? AND w.active=1 AND o.active=1
                   ORDER BY w.id LIMIT 1""",
                (uid,),
            ).fetchone()
        if not w:
            abort(404)
        if sid:
            s = c.execute('SELECT * FROM settlements WHERE id=? AND worker_id=? AND period=?', (sid, w['id'], period)).fetchone()
        else:
            s = c.execute('SELECT * FROM settlements WHERE worker_id=? AND period=? ORDER BY settlement_date DESC, id DESC LIMIT 1', (w['id'], period)).fetchone()
    if not s:
        abort(404)
    covered = f"{s['from_date']} to {s['to_date']}" if (s['from_date'] and s['to_date'] and s['from_date'] != s['to_date']) else (s['from_date'] or period)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, rightMargin=20 * mm, leftMargin=20 * mm, topMargin=20 * mm, bottomMargin=20 * mm)
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name='SlipTitle', parent=styles['Title'], fontSize=19, textColor=colors.HexColor('#17324d'), spaceAfter=14))
    story = [
        Paragraph(f"{w['owner_name'].upper()} — PAYMENT SLIP", styles['SlipTitle']),
        Paragraph(f'Salary period: {period} ({covered})', styles['Normal']),
        Spacer(1, 12 * mm),
    ]
    data = [
        ['Construction', w['owner_name'], 'Worker code', w['code']],
        ['Worker name', w['name'], 'Job type', w['job']],
        ['Daily wage', f"Rs. {w['wage']:,.2f}", 'Settlement date', s['settlement_date']],
        ['Paid days', f"{s['days']:.1f}", 'Salary paid', f"Rs. {s['salary']:,.2f}"],
        ['Payment status', 'SETTLED', 'Owner', w['owner_person']],
    ]
    t = Table(data, colWidths=[32 * mm, 52 * mm, 32 * mm, 48 * mm])
    t.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#edf3f8')),
        ('BACKGROUND', (2, 0), (2, -1), colors.HexColor('#edf3f8')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#d7e0e8')),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('FONTNAME', (2, 0), (2, -1), 'Helvetica-Bold'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 11),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 11),
    ]))
    story += [
        t,
        Spacer(1, 12 * mm),
        Paragraph('Calculation: Present = one daily wage; Half-day = half daily wage; Absent = no wage. This slip reflects attendance and settlement details saved by the construction owner.', styles['BodyText']),
        Spacer(1, 20 * mm),
        Paragraph('Authorized by: __________________________', styles['Normal']),
        Spacer(1, 8 * mm),
        Paragraph(f"Generated electronically by {w['owner_name']} ({APP_BRAND}).", styles['Italic']),
    ]
    doc.build(story)
    buf.seek(0)
    code = ''.join(ch for ch in w['code'] if ch.isalnum() or ch in '-_')
    return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name=f'payment_slip_{code}_{period}_{s["id"]}.pdf')


@app.route('/manifest.webmanifest')
def pwa_manifest():
    manifest = {
        'name': APP_BRAND,
        'short_name': APP_BRAND,
        'description': 'Construction workforce, daily attendance, wage settlements, and worker portal.',
        'start_url': '/',
        'scope': '/',
        'display': 'standalone',
        'orientation': 'any',
        'background_color': '#040406',
        'theme_color': '#f59e0b',
        'icons': [
            {'src': url_for('static', filename='icon-192.png'), 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any maskable'},
            {'src': url_for('static', filename='icon-512.png'), 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any maskable'},
        ],
    }
    resp = Response(json.dumps(manifest), mimetype='application/manifest+json')
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp


@app.route('/sw.js')
def pwa_service_worker():
    sw_code = """const CACHE_NAME = 'cp-static-v1';
const STATIC_ASSETS = [
  '/static/style.css?v=9',
  '/static/icon-192.png',
  '/static/icon-512.png',
  '/static/apple-touch-icon.png'
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin === self.location.origin && url.pathname.startsWith('/static/') && !url.pathname.startsWith('/static/uploads/')) {
    event.respondWith(
      caches.match(req).then((cached) => cached || fetch(req).then((res) => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, copy));
        }
        return res;
      }))
    );
    return;
  }
  event.respondWith(fetch(req));
});
"""
    resp = Response(sw_code, mimetype='application/javascript')
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/healthz')
def healthz():
    return {'status': 'ok'}, 200


@app.errorhandler(403)
def forbidden(e):
    return render(ERROR, code=403, message='You do not have permission to access this page.'), 403


@app.errorhandler(404)
def missing(e):
    return render(ERROR, code=404, message='The requested page or record could not be found.'), 404


init_db()
if __name__ == '__main__':
    app.run(
        host=os.getenv('HOST', '127.0.0.1'),
        port=int(os.getenv('PORT', '5000')),
        debug=os.getenv('FLASK_DEBUG', '1') == '1',
    )
