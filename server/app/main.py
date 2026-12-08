import asyncio
import logging
import hmac
import json
import time
import uuid
import anyio
from contextlib import asynccontextmanager, contextmanager
from typing import Literal
from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text, select, func
from sqlalchemy.orm import Session
from sqlalchemy.exc import DBAPIError
from app.config import settings
from app.adapters.embeddings import semantic_status
from app.db import get_db
from app.deadlines import chat_deadline, bounded_seconds, check_deadline, timeout_error
from app.errors import AppError, app_error_handler
from app.models import User, Job, Snapshot, now
from app.quotas import consume
from app.services.auth import authenticate, github_sign_in, logout, request_code, verify_code
from app.quotas import ip_scope
from app.services.snapshots import submit, get_snapshot, retry_snapshot
from app.services.jobs import kick
from app.services import chat_requests
from app.services.rag import MAX_ANSWER_CHARS, AnswerLength, answer, answerable_suggestions

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
@asynccontextmanager
async def lifespan(_app: FastAPI):
    _app.state.chat_workers = anyio.CapacityLimiter(4)
    worker = None
    if settings.worker_mode == "inprocess":
        from app.services.worker_runtime import InProcessWorker
        worker = InProcessWorker()
        worker.start()
    try:
        yield
    finally:
        if worker is not None:
            worker.stop()

app = FastAPI(title="GitLens API", version="0.1.0", lifespan=lifespan)
app.add_exception_handler(AppError, app_error_handler)
allowed_origins = [origin for origin in (settings.extension_origin, "https://github.com") if origin]
app.add_middleware(CORSMiddleware, allow_origins=allowed_origins, allow_credentials=False, allow_methods=["GET", "POST"], allow_headers=["Authorization", "Content-Type"])

@app.middleware("http")
async def request_id(request: Request, call_next):
    rid = str(uuid.uuid4())
    request.state.request_id = rid
    start = time.monotonic()
    response = await call_next(request)
    response.headers["X-Request-ID"] = rid
    logger.info(json.dumps({"requestId": rid, "method": request.method, "path": request.url.path, "status": response.status_code, "durationMs": round((time.monotonic() - start) * 1000)}))
    return response

@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, _exc: RequestValidationError):
    return JSONResponse(status_code=422, content={"error": {"code": "invalid_request", "message": "Request fields are invalid."}})

@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    logger.exception("Unhandled request failure: %s", request.state.request_id, exc_info=exc)
    return JSONResponse(status_code=500, content={"error": {"code": "internal_error", "message": "Unexpected server error."}})

class CodeRequest(BaseModel):
    email: str = Field(max_length=320)
class CodeVerify(BaseModel):
    challengeId: str
    code: str
class GithubExchange(BaseModel):
    code: str = Field(min_length=1, max_length=500)
    codeVerifier: str = Field(min_length=43, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
class RepoRequest(BaseModel):
    url: str = Field(max_length=2000)
class HistoryTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=max(MAX_ANSWER_CHARS, settings.max_question_chars))
class ChatRequest(BaseModel):
    requestId: uuid.UUID | None = None
    answerLength: AnswerLength = "default"
    question: str = Field(min_length=1, max_length=settings.max_question_chars)
    history: list[HistoryTurn] = Field(default_factory=list, max_length=settings.max_history_turns)

    @field_validator("history")
    @classmethod
    def bounded_history(cls, turns: list[HistoryTurn]) -> list[HistoryTurn]:
        for turn in turns:
            limit = MAX_ANSWER_CHARS if turn.role == "assistant" else settings.max_question_chars
            if len(turn.content) > limit:
                raise ValueError("History message is too long for its role")
        if sum(len(turn.content) for turn in turns) > settings.max_question_chars + MAX_ANSWER_CHARS:
            raise ValueError("Combined history is too long")
        return turns

    @field_validator("question")
    @classmethod
    def nonblank_question(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Question is blank")
        return value.strip()

def bearer(authorization: str | None = Header(default=None)) -> str | None:
    return authorization[7:] if authorization and authorization.startswith("Bearer ") else None

def current_user(db: Session = Depends(get_db), token: str | None = Depends(bearer)) -> User:
    return authenticate(db, token)

@app.get("/health")
@app.get("/healthz")
def healthz():
    return {"ok": True}

@app.get("/readyz")
def readyz(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"ok": True}

@app.get("/internal/metrics")
def metrics(token: str | None = Depends(bearer), db: Session = Depends(get_db)):
    if not settings.admin_token or not token or not hmac.compare_digest(token, settings.admin_token):
        raise AppError("unauthorized", "Unauthorized.", 401)
    jobs = dict(db.execute(select(Job.status, func.count()).group_by(Job.status)).all())
    snapshots = dict(db.execute(select(Snapshot.status, func.count()).group_by(Snapshot.status)).all())
    return {"jobs": jobs, "snapshots": snapshots}

@app.post("/api/auth/code")
def auth_code(body: CodeRequest, request: Request, db: Session = Depends(get_db)):
    ip = request.client.host if request.client else "unknown"
    challenge_id = request_code(db, body.email, ip)
    return {"challengeId": challenge_id}

@app.post("/api/auth/verify")
def auth_verify(body: CodeVerify, db: Session = Depends(get_db)):
    token, expires_at = verify_code(db, body.challengeId, body.code)
    return {"token": token, "expiresAt": expires_at}

@app.get("/api/auth/github/config")
def github_config():
    if not settings.github_oauth_client_id or not settings.github_oauth_client_secret:
        raise AppError("oauth_unconfigured", "GitHub sign-in is not configured.", 503)
    return {"clientId": settings.github_oauth_client_id, "redirectUri": settings.github_oauth_redirect_uri}

@app.post("/api/auth/github")
def github_exchange(body: GithubExchange, request: Request, db: Session = Depends(get_db)):
    ip = request.client.host if request.client else "unknown"
    consume(db, ip_scope(ip, settings.session_pepper), "oauth", 10, now().strftime("%Y-%m-%dT%H"))
    consume(db, "global", "oauth", 200)
    db.commit()
    token, expires_at = github_sign_in(db, body.code, body.codeVerifier)
    return {"token": token, "expiresAt": expires_at}

@app.get("/api/auth/me")
def auth_me(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "githubLogin": user.github_login}

@app.post("/api/auth/logout")
def auth_logout(token: str | None = Depends(bearer), _user: User = Depends(current_user), db: Session = Depends(get_db)):
    logout(db, token)
    return {"ok": True}

@app.post("/api/repositories")
def repositories(body: RepoRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    submitted = submit(db, body.url, user.id)
    snapshot = submitted.snapshot
    kick(db, snapshot.id)
    return {"snapshotId": snapshot.id, "sha": snapshot.sha, "status": snapshot.status, "ref": submitted.ref,
            "search": semantic_status(snapshot.index_report)}

@app.get("/api/snapshots/{snapshot_id}/status")
def snapshot_status(snapshot_id: str, _user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = get_snapshot(db, snapshot_id)
    if s.status in {"queued", "ready"}:
        kick(db, s.id)
    return {"snapshotId": s.id, "sha": s.sha, "status": s.status, "errorCode": s.error_code,
            "search": semantic_status(s.index_report)}

@app.post("/api/snapshots/{snapshot_id}/retry")
def snapshot_retry(snapshot_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = retry_snapshot(db, snapshot_id, user.id)
    kick(db, s.id)
    return {"snapshotId": s.id, "sha": s.sha, "status": s.status}

@app.get("/api/snapshots/{snapshot_id}/summary")
def snapshot_summary(snapshot_id: str, _user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = get_snapshot(db, snapshot_id)
    if s.status != "ready" or not s.summary:
        raise AppError("not_ready", "Repository summary is not ready.", 409)
    summary = dict(s.summary)
    summary["suggestedQuestions"] = answerable_suggestions(db, s.id, summary.get("suggestedQuestions", []))
    return {"sha": s.sha, "summary": summary}

@app.post("/api/snapshots/{snapshot_id}/chat")
async def snapshot_chat(snapshot_id: str, body: ChatRequest, request: Request, token: str | None = Depends(bearer)):
    if body.requestId is not None:
        return await _keyed_chat(snapshot_id, body, token, getattr(request.app.state, "chat_workers", None))
    with chat_deadline(settings.chat_timeout_seconds):
        try:
            # Own the session inside the thread. On timeout the response can finish
            # without closing a session that an in-flight operation is still using.
            with anyio.fail_after(bounded_seconds(settings.chat_timeout_seconds)):
                return await anyio.to_thread.run_sync(_chat_work, snapshot_id, body, token, abandon_on_cancel=True)
        except TimeoutError as exc:
            raise timeout_error() from exc


_chat_tasks: set[asyncio.Task] = set()


async def _run_keyed_chat(limiter, *args):
    try:
        await anyio.to_thread.run_sync(chat_requests.run_reserved, *args, limiter=limiter)
    except Exception:
        logger.exception("Could not persist reserved chat result")


async def _keyed_chat(snapshot_id: str, body: ChatRequest, token: str | None, limiter):
    request_id = str(body.requestId)
    payload = (body.question, [turn.model_dump() for turn in body.history], body.answerLength)
    with chat_deadline(settings.chat_timeout_seconds):
        try:
            result, reservation = await anyio.to_thread.run_sync(
                chat_requests.admit, snapshot_id, request_id, *payload, token,
            )
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == "57014":
                raise timeout_error() from exc
            raise
    if reservation:
        task = asyncio.create_task(_run_keyed_chat(limiter, *reservation, request_id, snapshot_id, *payload))
        _chat_tasks.add(task)
        task.add_done_callback(_chat_tasks.discard)
    if result is None:
        return JSONResponse(status_code=202, content={"status": "running"})
    if "error" in result:
        return JSONResponse(status_code=result["status"], content={"error": result["error"]})
    return result["answer"]


def _chat_work(snapshot_id: str, body: ChatRequest, token: str | None) -> dict:
    check_deadline()
    try:
        with contextmanager(get_db)() as db:
            user = authenticate(db, token)
            s = get_snapshot(db, snapshot_id)
            if s.status != "ready":
                raise AppError("not_ready", "Repository analysis is not ready.", 409)
            consume(db, f"user:{user.id}", "chats", settings.daily_user_chats)
            consume(db, "global", "chats", settings.daily_global_chats)
            db.commit()
            result = answer(db, s, body.question.strip(), [h.model_dump() for h in body.history],
                            answer_length=body.answerLength)
            check_deadline()
            return result
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "57014":
            raise timeout_error() from exc
        raise
