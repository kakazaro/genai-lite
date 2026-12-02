import hmac
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, StringConstraints
from typing import Annotated
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app import auth, config, db, proxy

db.init()

app = FastAPI(title='genai-lite', docs_url=None, openapi_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=config.SESSION_SECRET,
    session_cookie='session',
    max_age=365 * 24 * 3600,
    same_site='lax',
    https_only=True,
)
app.include_router(auth.router)
app.include_router(proxy.router, prefix='/api/v1')
app.include_router(proxy.router, prefix='/api')


@app.get('/api/stats', dependencies=[Depends(auth.require_session)])
def stats(
    start: int = Query(alias='from'),
    end: int = Query(alias='to'),
    bucket: Literal['hour', 'day'] = 'hour',
    tz: int = 0,
):
    return db.stats(start, end, bucket, tz)


class ModelId(BaseModel):
    id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


# Hand-kept list behind GET /api/v1/models (Databricks' own list needs workspace access we don't have).
@app.get('/api/model-list', dependencies=[Depends(auth.require_session_or_token)])
def model_list():
    return db.models_get()


@app.post('/api/model-list', dependencies=[Depends(auth.require_session_or_token)])
def model_add(body: ModelId):
    return db.models_add(body.id)


@app.delete('/api/model-list', dependencies=[Depends(auth.require_session_or_token)])
def model_remove(id: str):
    return db.models_remove(id)


# Frontend gate: until the password is entered, every non-/api path gets this bare form (no CSS, no dashboard code).
LOCK_PAGE = """<form onsubmit="fetch('/api/unlock',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({password:p.value})}).then(r=>r.ok?location.reload():p.select());return false"><input id=p type=password autofocus></form>"""


class Password(BaseModel):
    password: str


@app.post('/api/unlock')
def unlock(body: Password, request: Request):
    if not hmac.compare_digest(body.password.encode(), config.UI_PASSWORD.encode()):
        raise HTTPException(401)
    request.session['ui'] = True
    return {'ok': True}


class GatedStatic(StaticFiles):
    async def get_response(self, path, scope):
        if not path.replace('\\', '/').startswith('api/') and not scope['session'].get('ui'):
            return HTMLResponse(LOCK_PAGE, status_code=401)
        return await super().get_response(path, scope)


# Must stay last so the /api routes win.
app.mount('/', GatedStatic(directory=Path(__file__).parent / 'static', html=True), name='static')
