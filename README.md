# genai-lite

Personal OpenAI/Anthropic-compatible API in front of Databricks, using your Microsoft login. Dashboard at `/` charts your API calls.

## One-time setup

1. **Azure app registration:** reuse OpenWebUI's app. Under Authentication → Web → Redirect URIs, add `https://<your-host>:3333/api/auth/callback`.
2. **On the VM:**
   ```bash
   git clone <repo-url> genai-lite && cd genai-lite
   cp .env.example .env    # fill in every value
   mkdir -p certs data
   cp /path/to/your.crt certs/nginx.crt
   cp /path/to/your.key certs/nginx.key
   docker compose up -d --build
   ```
3. Open `https://<your-host>:3333/` and click **Sign in with Microsoft**.

## Update

```bash
git pull && docker compose up -d --build --force-recreate
```
The login and call log live in `./data/app.db` and survive updates.

## Calling the API

Use `API_TOKEN` from `.env`.

```bash
curl https://<your-host>:3333/api/v1/chat/completions \
  -H "Authorization: Bearer $API_TOKEN" -H "Content-Type: application/json" \
  -d '{"model": "databricks-claude-sonnet-4", "messages": [{"role": "user", "content": "Hi"}]}'
```

- OpenAI SDK: `base_url="https://<your-host>:3333/api/v1"`, `api_key=API_TOKEN` (chat completions and responses).
- Anthropic SDK: `base_url="https://<your-host>:3333/api"`, `api_key=API_TOKEN`.
- `GET /api/v1/models` lists Databricks serving endpoints.
- Every route also works without `/v1` (`/api/chat/completions`, `/api/responses`, `/api/messages`, `/api/models`), like OpenWebUI.

Model names are passed to Databricks unchanged, so use the endpoint name Databricks serves.

If calls return 401 "Microsoft login required", open the dashboard and sign in again (the stored refresh token expired or you logged out).

## Development

```bash
py -3.12 -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt
.venv/Scripts/python -m pytest -q
```
