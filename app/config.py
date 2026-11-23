import json
import os

REQUIRED = (
    'MS_CLIENT_ID',
    'MS_CLIENT_SECRET',
    'MS_TENANT_ID',
    'MS_REDIRECT_URI',
    'MS_SCOPE',
    'ALLOWED_EMAIL',
    'DATABRICKS_URL',
    'API_TOKEN',
    'SESSION_SECRET',
)
_missing = [k for k in REQUIRED if not os.environ.get(k)]
if _missing:
    raise RuntimeError(f'Missing environment variables: {", ".join(_missing)}')

MS_CLIENT_ID = os.environ['MS_CLIENT_ID']
MS_CLIENT_SECRET = os.environ['MS_CLIENT_SECRET']
MS_TENANT_ID = os.environ['MS_TENANT_ID']
MS_REDIRECT_URI = os.environ['MS_REDIRECT_URI']
# MSAL adds these itself and rejects them if passed explicitly.
MS_SCOPES = [s for s in os.environ['MS_SCOPE'].split() if s not in ('openid', 'profile', 'offline_access')]
if not MS_SCOPES:
    raise RuntimeError('MS_SCOPE needs a resource scope such as api://<databricks-app-id>/.default')
ALLOWED_EMAIL = os.environ['ALLOWED_EMAIL']
DATABRICKS_URL = os.environ['DATABRICKS_URL'].rstrip('/')
API_TOKEN = os.environ['API_TOKEN']
SESSION_SECRET = os.environ['SESSION_SECRET']
DB_PATH = os.environ.get('DB_PATH', '/data/app.db')
# Optional JSON object {"alias": "model"}, same as OpenWebUI's MODEL_ALIAS.
MODEL_ALIAS = json.loads(os.environ.get('MODEL_ALIAS') or '{}')
PUBLIC_URL = MS_REDIRECT_URI.split('/api/')[0]
