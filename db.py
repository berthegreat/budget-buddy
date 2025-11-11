
import sqlite3, datetime as dt, secrets, string
from pathlib import Path

DB_PATH = str(Path(__file__).with_name("budget.db"))

def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def ensure_db():
    conn = connect()
    cur = conn.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL
    );""")

    cur.execute("""
    CREATE TABLE IF NOT EXISTS sessions(
        token TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
    );""")

    cur.execute("""
    CREATE TABLE IF NOT EXISTS households(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        invite_code TEXT UNIQUE NOT NULL,
        created_at TEXT NOT NULL
    );""")

    cur.execute("""
    CREATE TABLE IF NOT EXISTS household_members(
        user_id INTEGER UNIQUE NOT NULL,
        household_id INTEGER NOT NULL,
        FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY(household_id) REFERENCES households(id) ON DELETE CASCADE
    );""")

    cur.execute("""
    CREATE TABLE IF NOT EXISTS income(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        household_id INTEGER NOT NULL,
        date TEXT NOT NULL,
        amount REAL NOT NULL,
        note TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY(household_id) REFERENCES households(id) ON DELETE CASCADE
    );""")

    cur.execute("""
    CREATE TABLE IF NOT EXISTS bills(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        household_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        amount REAL NOT NULL,
        frequency TEXT NOT NULL,
        due_day INTEGER,
        next_due_date TEXT NOT NULL,
        category TEXT NOT NULL,
        is_fixed INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(household_id) REFERENCES households(id) ON DELETE CASCADE
    );""")

    cur.execute("""
    CREATE TABLE IF NOT EXISTS email_settings(
        household_id INTEGER PRIMARY KEY,
        smtp_host TEXT,
        smtp_port INTEGER,
        use_tls INTEGER,
        username TEXT,
        password TEXT,
        from_email TEXT,
        to_emails TEXT,
        days_before_csv TEXT,
        updated_at TEXT NOT NULL,
        FOREIGN KEY(household_id) REFERENCES households(id) ON DELETE CASCADE
    );""")

    cur.execute("""
    CREATE TABLE IF NOT EXISTS reminder_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        household_id INTEGER NOT NULL,
        bill_id INTEGER NOT NULL,
        due_date TEXT NOT NULL,
        days_before INTEGER NOT NULL,
        sent_at TEXT NOT NULL,
        UNIQUE(household_id, bill_id, due_date, days_before),
        FOREIGN KEY(household_id) REFERENCES households(id) ON DELETE CASCADE,
        FOREIGN KEY(bill_id) REFERENCES bills(id) ON DELETE CASCADE
    );""")

    conn.commit()
    conn.close()

# ---------- User / Session ----------
def get_user_by_email(email):
    conn = connect()
    cur = conn.cursor()
    cur.execute("SELECT * FROM users WHERE email = ?", (email,))
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None

def add_user(name, email, password_hash):
    conn = connect()
    cur = conn.cursor()
    cur.execute("INSERT INTO users(name,email,password_hash,created_at) VALUES(?,?,?,?)",
                (name, email, password_hash, dt.datetime.utcnow().isoformat()))
    uid = cur.lastrowid
    hh = _new_household(cur)
    cur.execute("INSERT OR REPLACE INTO household_members(user_id,household_id) VALUES(?,?)", (uid, hh["id"]))
    conn.commit()
    conn.close()
    return uid

def create_session_token(user_id):
    token = secrets.token_urlsafe(32)
    conn = connect()
    conn.execute("INSERT INTO sessions(token,user_id,created_at) VALUES(?,?,?)",
                 (token, user_id, dt.datetime.utcnow().isoformat()))
    conn.commit()
    conn.close()
    return token

def get_user_from_session(token):
    if not token: return None
    conn = connect()
    cur = conn.cursor()
    cur.execute("""
        SELECT u.* FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token = ?
    """, (token,))
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None

def clear_session(token):
    conn = connect()
    conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
    conn.commit()
    conn.close()

# ---------- Household ----------
def _gen_code():
    import string, secrets
    alphabet = string.ascii_uppercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(8))

def _new_household(cur):
    code = _gen_code()
    cur.execute("INSERT INTO households(invite_code,created_at) VALUES(?,?)",
                (code, dt.datetime.utcnow().isoformat()))
    hid = cur.lastrowid
    return {"id": hid, "invite_code": code}

def get_or_create_household(user_id):
    conn = connect()
    cur = conn.cursor()
    cur.execute("""
        SELECT h.* FROM household_members hm
        JOIN households h ON h.id = hm.household_id
        WHERE hm.user_id = ?
    """, (user_id,))
    row = cur.fetchone()
    if row:
        out = dict(row)
        conn.close()
        return out
    hh = _new_household(cur)
    cur.execute("INSERT OR REPLACE INTO household_members(user_id,household_id) VALUES(?,?)", (user_id, hh["id"]))
    conn.commit()
    conn.close()
    return hh

def link_user_to_household(user_id, invite_code):
    conn = connect()
    cur = conn.cursor()
    cur.execute("SELECT * FROM households WHERE invite_code = ?", (invite_code,))
    hh = cur.fetchone()
    if not hh:
        conn.close()
        return False
    cur.execute("INSERT OR REPLACE INTO household_members(user_id,household_id) VALUES(?,?)",
                (user_id, hh["id"]))
    conn.commit()
    conn.close()
    return True

def get_household_users(household_id):
    conn = connect()
    cur = conn.cursor()
    cur.execute("""
        SELECT u.* FROM household_members hm
        JOIN users u ON u.id = hm.user_id
        WHERE hm.household_id = ?
        ORDER BY u.name
    """, (household_id,))
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]

# ---------- Income ----------
def upsert_income(household_id, date, amount, note):
    conn = connect()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO income(household_id,date,amount,note,created_at)
        VALUES(?,?,?,?,?)
    """, (household_id, str(date), float(amount), note or "", dt.datetime.utcnow().isoformat()))
    conn.commit()
    conn.close()

def get_income(household_id, start_date, end_date):
    conn = connect()
    cur = conn.cursor()
    cur.execute("""
        SELECT * FROM income
        WHERE household_id = ? AND date BETWEEN ? AND ?
        ORDER BY date DESC, id DESC
    """, (household_id, str(start_date), str(end_date)))
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]

def delete_income(inc_id, household_id):
    conn = connect()
    cur = conn.cursor()
    cur.execute("DELETE FROM income WHERE id = ? AND household_id = ?", (inc_id, household_id))
    conn.commit()
    deleted = cur.rowcount > 0
    conn.close()
    return deleted

# ---------- Bills ----------
def _next_due_date_for_month(due_day, today=None):
    today = today or dt.date.today()
    year, month = today.year, today.month
    import calendar
    last_day = calendar.monthrange(year, month)[1]
    dd = min(max(int(due_day or 1), 1), last_day)
    return dt.date(year, month, dd)

def upsert_bill(household_id, name, amount, frequency, due_day, category, is_fixed):
    next_due = _next_due_date_for_month(due_day)
    conn = connect()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO bills(household_id,name,amount,frequency,due_day,next_due_date,category,is_fixed,created_at)
        VALUES(?,?,?,?,?,?,?,?,?)
    """, (household_id, name, float(amount), frequency, int(due_day or 1), str(next_due),
          category, 1 if is_fixed else 0, dt.datetime.utcnow().isoformat()))
    conn.commit()
    conn.close()

def update_bill_dates(household_id, name, next_due_date):
    """Set next_due_date for the most recently created bill with this name in the household."""
    conn = connect()
    cur = conn.cursor()
    cur.execute("""
        UPDATE bills
           SET next_due_date = ?
         WHERE id = (SELECT id FROM bills WHERE household_id = ? AND name = ? ORDER BY id DESC LIMIT 1)
    """, (str(next_due_date), household_id, name))
    conn.commit()
    conn.close()

def get_bills(household_id):
    conn = connect()
    cur = conn.cursor()
    cur.execute("SELECT * FROM bills WHERE household_id = ? ORDER BY next_due_date ASC, id DESC", (household_id,))
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]

def delete_bill(bill_id, household_id):
    conn = connect()
    cur = conn.cursor()
    cur.execute("DELETE FROM bills WHERE id = ? AND household_id = ?", (bill_id, household_id))
    conn.commit()
    deleted = cur.rowcount > 0
    conn.close()
    return deleted

# ---------- Email settings & reminder log ----------
def get_email_settings(household_id):
    conn = connect()
    cur = conn.cursor()
    cur.execute("SELECT * FROM email_settings WHERE household_id = ?", (household_id,))
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None

def save_email_settings(household_id, smtp_host, smtp_port, use_tls, username, password, from_email, to_emails, days_before_csv):
    conn = connect()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO email_settings(household_id, smtp_host, smtp_port, use_tls, username, password, from_email, to_emails, days_before_csv, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(household_id) DO UPDATE SET
            smtp_host=excluded.smtp_host,
            smtp_port=excluded.smtp_port,
            use_tls=excluded.use_tls,
            username=excluded.username,
            password=excluded.password,
            from_email=excluded.from_email,
            to_emails=excluded.to_emails,
            days_before_csv=excluded.days_before_csv,
            updated_at=excluded.updated_at
    """, (household_id, smtp_host, int(smtp_port or 587), int(use_tls or 1), username, password, from_email, to_emails, days_before_csv, dt.datetime.utcnow().isoformat()))
    conn.commit()
    conn.close()

def get_reminder_log(household_id):
    conn = connect()
    cur = conn.cursor()
    cur.execute("SELECT bill_id, due_date, days_before FROM reminder_log WHERE household_id = ?", (household_id,))
    rows = cur.fetchall()
    conn.close()
    # return as a set of keys to check duplicates
    return set((r["bill_id"], r["due_date"], r["days_before"]) for r in rows)

def log_reminder_sent(household_id, bill_id, due_date, days_before):
    conn = connect()
    cur = conn.cursor()
    cur.execute("""
        INSERT OR IGNORE INTO reminder_log(household_id,bill_id,due_date,days_before,sent_at)
        VALUES(?,?,?,?,?)
    """, (household_id, bill_id, str(due_date), int(days_before), dt.datetime.utcnow().isoformat()))
    conn.commit()
    conn.close()
