import json
import sqlite3
import time
from contextlib import closing

from app import config

SCHEMA = '''
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    api TEXT NOT NULL,
    model TEXT NOT NULL,
    status INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS calls_ts ON calls (ts);
'''

BUCKET_FORMATS = {'hour': '%Y-%m-%d %H:00', 'day': '%Y-%m-%d'}


def connect():
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init():
    with closing(connect()) as conn:
        conn.executescript(SCHEMA)


def kv_get(key):
    with closing(connect()) as conn:
        row = conn.execute('SELECT value FROM kv WHERE key = ?', (key,)).fetchone()
    return row['value'] if row else None


def kv_set(key, value):
    with closing(connect()) as conn, conn:
        conn.execute('INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value', (key, value))


def kv_delete(key):
    with closing(connect()) as conn, conn:
        conn.execute('DELETE FROM kv WHERE key = ?', (key,))


def log_call(api, model, status, ts=None):
    with closing(connect()) as conn, conn:
        cur = conn.execute(
            'INSERT INTO calls (ts, api, model, status) VALUES (?, ?, ?, ?)',
            (int(time.time()) if ts is None else ts, api, model, status),
        )
    return cur.lastrowid


def set_call_status(call_id, status):
    with closing(connect()) as conn, conn:
        conn.execute('UPDATE calls SET status = ? WHERE id = ?', (status, call_id))


def models_get():
    return json.loads(kv_get('models') or '[]')


def models_add(model_id):
    models = models_get()
    if model_id not in models:
        models.append(model_id)
        kv_set('models', json.dumps(models))
    return models


def models_remove(model_id):
    models = [m for m in models_get() if m != model_id]
    kv_set('models', json.dumps(models))
    return models


def stats(start, end, bucket, tz_minutes):
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT strftime(?, ts + ?, 'unixepoch') AS bucket, model, COUNT(*) AS count "
            'FROM calls WHERE ts >= ? AND ts < ? GROUP BY bucket, model ORDER BY bucket, model',
            (BUCKET_FORMATS[bucket], tz_minutes * 60, start, end),
        ).fetchall()
    buckets = [dict(r) for r in rows]
    return {'total': sum(b['count'] for b in buckets), 'buckets': buckets}
