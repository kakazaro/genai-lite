import os
import tempfile
from contextlib import closing

os.environ.update({
    'MS_CLIENT_ID': 'cid',
    'MS_CLIENT_SECRET': 'secret',
    'MS_TENANT_ID': 'tenant',
    'MS_REDIRECT_URI': 'https://lite.test:3333/api/auth/callback',
    'MS_SCOPE': 'openid profile offline_access api://databricks/.default',
    'ALLOWED_EMAIL': 'Me@Example.com',
    'DATABRICKS_URL': 'https://dbx.test/',
    'API_TOKEN': 'test-token',
    'SESSION_SECRET': 's' * 32,
    'DB_PATH': os.path.join(tempfile.mkdtemp(), 'test.db'),
})

import pytest  # noqa: E402

from app import auth, db, proxy  # noqa: E402


@pytest.fixture(autouse=True)
def clean_db():
    db.init()
    with closing(db.connect()) as conn, conn:
        conn.execute('DELETE FROM calls')
        conn.execute('DELETE FROM kv')
    auth._reset()
    proxy._routes.clear()
    yield
