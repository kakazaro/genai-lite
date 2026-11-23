from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Query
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


# Must stay last so the /api routes win.
app.mount('/', StaticFiles(directory=Path(__file__).parent / 'static', html=True), name='static')
