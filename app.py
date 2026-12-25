import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from cloud_import import fetch_video
from meeting_media import MediaError
from meeting_ai import AnalysisUnavailable, model_and_reserve
from meeting_db import (
    DAILY_LIMIT, HOSTED, MAX_AUDIO, MAX_VIDEO, MEDIA_ALLOWANCE, RETENTION,
    budget, engine, execute, initialize, locked, many, now, one, today,
)
from meeting_media import MediaStore, audio_path, source_path
from meeting_worker import clean_media, log, remove_meeting, run_worker

store = MediaStore()
ACCESS_CODE = os.getenv("ACCESS_CODE", "")
SESSION_SECRET = os.getenv("SESSION_SECRET", "") or ("" if HOSTED else secrets.token_hex(32))
WORKER_SECRET = os.getenv("WORKER_SECRET", "")
COOKIE = "meeting_session"


async def local_worker():
    while True:
        try:
            await asyncio.to_thread(run_worker, store)
        except Exception as exc:
            log.warning("Worker unavailable: %s", type(exc).__name__)
        await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(_app):
    if HOSTED and (len(ACCESS_CODE) < 12 or len(SESSION_SECRET) < 32 or len(WORKER_SECRET) < 32):
        raise RuntimeError("Set ACCESS_CODE, SESSION_SECRET and WORKER_SECRET")
    store.validate()
    initialize()
    task = None if HOSTED or os.getenv("DISABLE_LOCAL_WORKER") == "1" else asyncio.create_task(local_worker())
    try:
        yield
    finally:
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(title="AI-анализатор видеовстреч", lifespan=lifespan, docs_url=None,
              redoc_url=None, openapi_url=None)


@app.middleware("http")
async def api_headers(request, call_next):
    if request.url.path.startswith("/api/"):
        origin = request.headers.get("origin")
        allowed = {f"{scheme}://{request.headers.get('host')}" for scheme in
                   (("https",) if HOSTED else ("http", "https"))}
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin and origin not in allowed:
            return Response(status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    return await call_next(request)


@app.exception_handler(httpx.HTTPError)
async def storage_failure(_request, _exc):
    return Response('{"detail":"Хранилище временно недоступно."}', status_code=503,
                    media_type="application/json")


def signature(payload):
    return hmac.digest(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hex()


def require_session(request: Request):
    cookie = request.cookies.get(COOKIE, "")
    try:
        expiry, nonce, digest = cookie.split(".")
        valid = int(expiry) > now() and hmac.compare_digest(signature(f"{expiry}.{nonce}"), digest)
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise HTTPException(401, "Введите персональный код.")


class Login(BaseModel):
    code: str = Field(max_length=256)


class Upload(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    video_bytes: int = Field(gt=0, le=MAX_VIDEO)
    source_bytes: int = Field(gt=0, le=MAX_VIDEO)
    kind: Literal["video", "audio"]


class Rename(BaseModel):
    title: str = Field(min_length=1, max_length=200)


@app.post("/api/login")
def login(data: Login, request: Request, response: Response):
    if len(ACCESS_CODE) < 12:
        raise HTTPException(503, "Задайте персональный код длиной не менее 12 символов в .env.")
    client = (request.headers.get("x-vercel-forwarded-for") if HOSTED else None)
    client = client or (request.client.host if request.client else "unknown")
    label = signature(client)
    ts = now()
    accepted = hmac.compare_digest(data.code.encode(), ACCESS_CODE.encode())
    with locked() as conn:
        record = one(conn, "SELECT * FROM login_attempts WHERE client = :client", client=label)
        if record and record["reset_at"] > ts and record["count"] >= 8:
            raise HTTPException(429, "Слишком много попыток. Попробуйте через 15 минут.")
        if accepted:
            execute(conn, "DELETE FROM login_attempts WHERE client = :client", client=label)
        else:
            count = record["count"] + 1 if record and record["reset_at"] > ts else 1
            reset = record["reset_at"] if count > 1 else ts + 900
            execute(conn, """
                INSERT INTO login_attempts (client, count, reset_at) VALUES (:client, :count, :reset)
                ON CONFLICT (client) DO UPDATE SET count = excluded.count, reset_at = excluded.reset_at
                """, client=label, count=count, reset=reset)
    if not accepted:
        raise HTTPException(401, "Неверный персональный код.")
    payload = f"{ts + 86400}.{secrets.token_urlsafe(24)}"
    response.set_cookie(COOKIE, f"{payload}.{signature(payload)}", max_age=86400,
                        httponly=True, secure=HOSTED, samesite="strict")
    return {"ok": True}


@app.post("/api/logout", dependencies=[Depends(require_session)])
def logout(response: Response):
    response.delete_cookie(COOKIE, secure=HOSTED, httponly=True, samesite="strict")
    return {"ok": True}


def get_meeting(conn, meeting_id):
    meeting = one(conn, "SELECT * FROM meetings WHERE id = :id AND created > :expires",
                  id=str(meeting_id), expires=now() - RETENTION)
    if not meeting:
        raise HTTPException(404, "Встреча не найдена.")
    return meeting


def duplicate(conn, digest):
    return one(conn, """
        SELECT id FROM meetings WHERE digest = :digest AND status = 'ready' AND created > :expires
        ORDER BY created DESC LIMIT 1
        """, digest=digest, expires=now() - RETENTION)


def require_idle(conn, exclude=""):
    active = one(conn, """
        SELECT id FROM meetings WHERE status IN ('uploading', 'processing') AND id <> :excluded
            AND created > :expires LIMIT 1
        """, excluded=exclude, expires=now() - RETENTION)
    if active:
        raise HTTPException(409, "Дождитесь завершения активной встречи.")


@app.get("/api/duplicate/{digest}", dependencies=[Depends(require_session)])
def find_duplicate(digest: str):
    with engine.connect() as conn:
        return duplicate(conn, digest)


def free_space(conn, needed):
    used = one(conn, "SELECT COALESCE(SUM(source_bytes + audio_bytes), 0) AS size FROM meetings")["size"]
    used += one(conn, """
        SELECT COUNT(*) AS count FROM meetings WHERE status IN ('uploading', 'processing')
            AND audio_bytes = 0
        """)["count"] * MAX_AUDIO
    if used + needed <= MEDIA_ALLOWANCE:
        return
    oldest = many(conn, """
        SELECT id, audio_bytes FROM meetings WHERE audio_status = 'available' AND status = 'ready'
        ORDER BY created
        """)
    victims = []
    for row in oldest:
        victims.append(row)
        used -= row["audio_bytes"]
        if used + needed <= MEDIA_ALLOWANCE:
            break
    if used + needed > MEDIA_ALLOWANCE:
        raise HTTPException(507, "В хранилище не хватает места для обработки.")
    store.delete_many([audio_path(row) for row in victims])
    for row in victims:
        execute(conn, "UPDATE meetings SET audio_status = 'evicted', audio_bytes = 0 WHERE id = :id",
                id=row["id"])


@app.post("/api/uploads", dependencies=[Depends(require_session)])
def start_upload(data: Upload):
    return register_source(data)


def register_source(data: Upload, *, imported=False):
    filename = data.filename.replace("\\", "/").rsplit("/", 1)[-1]
    if Path(filename).suffix.lower() not in {".mp4", ".webm"}:
        raise HTTPException(422, "Выберите видео MP4 или WebM.")
    if data.kind == "audio" and data.source_bytes > MAX_AUDIO:
        raise HTTPException(422, "Извлечённая аудиодорожка слишком велика.")
    if data.kind == "video" and data.source_bytes != data.video_bytes:
        raise HTTPException(422, "Размер выбранного и передаваемого видео отличается.")
    ts = now()
    meeting_id = str(uuid4())
    with locked() as conn:
        existing = duplicate(conn, data.digest)
        if existing:
            return {"id": existing["id"], "duplicate": True}
        require_idle(conn)
        amounts = budget(conn, today())
        initial_reserve = 0
        try:
            _, initial_reserve = model_and_reserve("transcribing")
        except AnalysisUnavailable:
            pass
        planned = amounts["spent"] + amounts["reserved"] + initial_reserve
        if planned > DAILY_LIMIT or (initial_reserve == 0 and planned == DAILY_LIMIT):
            raise HTTPException(409, "Обработка может превысить суточный лимит $3.")
        free_space(conn, data.source_bytes + MAX_AUDIO)
        execute(conn, """
            INSERT INTO meetings (id, digest, filename, title, created, updated, status, stage,
                                  source_kind, source_bytes)
            VALUES (:id, :digest, :filename, :filename, :ts, :ts, 'uploading', 'uploading', :kind, :size)
            """, id=meeting_id, digest=data.digest, filename=filename, ts=ts,
            kind=data.kind, size=data.source_bytes)
        path = source_path({"id": meeting_id})
        url = None if imported else store.signed_upload(path)
    return {"id": meeting_id, "url": url, "cloud": store.cloud}


class CloudLink(BaseModel):
    url: str = Field(min_length=1, max_length=8192)


@app.post("/api/import", dependencies=[Depends(require_session)])
def import_video(link: CloudLink):
    try:
        name, digest, content = fetch_video(link.url)
    except MediaError as exc:
        raise HTTPException(422, str(exc)) from None
    task = register_source(Upload(filename=name, digest=digest, kind="video",
                                  source_bytes=len(content), video_bytes=len(content)), imported=True)
    if task.get("duplicate"):
        return task
    mid = UUID(task["id"])
    try:
        store.put(source_path(task), content, "video/mp4" if name.endswith(".mp4") else "video/webm")
        return complete_upload(mid)
    except Exception:
        cancel_upload(mid)
        raise


@app.put("/api/uploads/{meeting_id}/file", dependencies=[Depends(require_session)])
async def local_upload(meeting_id: UUID, request: Request):
    if store.cloud:
        raise HTTPException(404)
    with engine.connect() as conn:
        meeting = get_meeting(conn, meeting_id)
    if meeting["status"] != "uploading":
        raise HTTPException(409, "Загрузка уже закрыта.")
    received = bytearray()
    async for chunk in request.stream():
        if len(received) + len(chunk) > meeting["source_bytes"]:
            raise HTTPException(413, "Загружаемый файл слишком большой.")
        received.extend(chunk)
    if len(received) != meeting["source_bytes"]:
        raise HTTPException(422, "Передан неполный файл.")
    with locked() as conn:
        meeting = get_meeting(conn, meeting_id)
        if meeting["status"] != "uploading":
            raise HTTPException(409, "Загрузка уже закрыта.")
        try:
            store.put(source_path(meeting), bytes(received), "application/octet-stream")
        except FileExistsError:
            raise HTTPException(409, "Файл уже передан.") from None
    return {"ok": True}


@app.post("/api/uploads/{meeting_id}/complete", dependencies=[Depends(require_session)])
def complete_upload(meeting_id: UUID):
    with locked() as conn:
        meeting = get_meeting(conn, meeting_id)
        if meeting["status"] != "uploading":
            return {"id": meeting["id"], "status": meeting["status"]}
        if store.size(source_path(meeting)) != meeting["source_bytes"]:
            raise HTTPException(422, "Загрузка не завершена. Проверьте соединение и повторите.")
        execute(conn, """
            UPDATE meetings SET status = 'processing', stage = 'extracting', updated = :ts WHERE id = :id
            """, ts=now(), id=meeting["id"])
    return {"id": meeting["id"], "status": "processing"}


@app.delete("/api/uploads/{meeting_id}", dependencies=[Depends(require_session)])
def cancel_upload(meeting_id: UUID):
    with locked() as conn:
        meeting = get_meeting(conn, meeting_id)
        if meeting["status"] == "uploading":
            remove_meeting(conn, meeting)
    return {"ok": True}


def public_meeting(row):
    return {key: row[key] for key in ("id", "filename", "title", "created", "status", "stage",
                                      "audio_status", "warning", "error", "retryable")}


@app.get("/api/meetings", dependencies=[Depends(require_session)])
def history(q: str = ""):
    q = q.casefold().strip()[:200]
    with engine.connect() as conn:
        if q:
            records = many(conn, """
                SELECT id, filename, title, created, status, stage, audio_status, warning, error,
                    retryable, transcript, summary
                FROM meetings WHERE created > :ts ORDER BY created DESC
                """, ts=now() - RETENTION)
        else:
            records = many(conn, """
                SELECT id, filename, title, created, status, stage, audio_status, warning, error, retryable
                FROM meetings WHERE created > :ts ORDER BY created DESC
                """, ts=now() - RETENTION)
        amounts = budget(conn, today())
    if q:
        records = [row for row in records if q in " ".join(
            [row["title"], row["filename"], row["transcript"] or "", row["summary"] or ""]
        ).casefold() or row["status"] in {"processing", "uploading"}]
    return {"meetings": [public_meeting(row) for row in records], "budget": {
        **amounts, "limit": DAILY_LIMIT, "remaining": max(0, DAILY_LIMIT - amounts["spent"] - amounts["reserved"]),
    }}


@app.get("/api/meetings/{meeting_id}", dependencies=[Depends(require_session)])
def details(meeting_id: UUID):
    with engine.connect() as conn:
        meeting = get_meeting(conn, meeting_id)
        attempts = many(conn, "SELECT stage, state, cost, reserved FROM attempts WHERE meeting_id = :id",
                        id=meeting["id"])
    costs = {"transcribing": 0, "analyzing": 0}
    for attempt in attempts:
        costs[attempt["stage"]] += attempt["cost"] if attempt["state"] == "settled" else attempt["reserved"]
    return {**public_meeting(meeting), "duration": meeting["duration"],
            "transcript": json.loads(meeting["transcript"]) if meeting["transcript"] else None,
            "summary": json.loads(meeting["summary"]) if meeting["summary"] else None,
            "costs": costs, "estimated": bool(attempts),
            "reserved": any(attempt["state"] != "settled" for attempt in attempts)}


@app.patch("/api/meetings/{meeting_id}", dependencies=[Depends(require_session)])
def rename(meeting_id: UUID, data: Rename):
    title = data.title.strip()
    if not title:
        raise HTTPException(422, "Введите название встречи.")
    with locked() as conn:
        meeting = get_meeting(conn, meeting_id)
        if meeting["status"] != "ready":
            raise HTTPException(409, "Переименование доступно после обработки.")
        execute(conn, "UPDATE meetings SET title = :title WHERE id = :id", title=title, id=meeting["id"])
    return {"ok": True}


@app.delete("/api/meetings/{meeting_id}", dependencies=[Depends(require_session)])
def delete(meeting_id: UUID):
    with locked() as conn:
        meeting = get_meeting(conn, meeting_id)
        if meeting["status"] in {"uploading", "processing"}:
            raise HTTPException(409, "Дождитесь завершения обработки.")
        remove_meeting(conn, meeting)
    clean_media(store)
    return {"ok": True}


@app.post("/api/meetings/{meeting_id}/retry", dependencies=[Depends(require_session)])
def retry(meeting_id: UUID, reanalyze: bool = False):
    with locked() as conn:
        meeting = get_meeting(conn, meeting_id)
        require_idle(conn)
        if reanalyze:
            if meeting["status"] != "ready" or not meeting["transcript"] or not json.loads(meeting["transcript"])["segments"]:
                raise HTTPException(409, "Для повторного анализа нужна готовая расшифровка с речью.")
            execute(conn, """
                UPDATE meetings SET status = 'processing', stage = 'analyzing', error = NULL,
                    retryable = 0, updated = :ts WHERE id = :id
                """, ts=now(), id=meeting["id"])
            return {"ok": True}
        if meeting["status"] != "error" or not meeting["retryable"]:
            raise HTTPException(409, "Этот этап нельзя повторить автоматически.")
        execute(conn, """
            UPDATE meetings SET status = 'processing', error = NULL, retryable = 0, updated = :ts
            WHERE id = :id
            """, ts=now(), id=meeting["id"])
    return {"ok": True}


def get_playable(meeting_id):
    with engine.connect() as conn:
        meeting = get_meeting(conn, meeting_id)
    if meeting["audio_status"] != "available":
        raise HTTPException(404, "Аудиозапись недоступна.")
    return audio_path(meeting)


@app.get("/api/meetings/{meeting_id}/audio", dependencies=[Depends(require_session)])
def audio(meeting_id: UUID):
    return {"url": store.signed_audio(get_playable(meeting_id))}


@app.get("/api/meetings/{meeting_id}/audio/file", dependencies=[Depends(require_session)])
def audio_file(meeting_id: UUID):
    if store.cloud:
        raise HTTPException(404)
    return FileResponse(store.folder / get_playable(meeting_id), media_type="audio/mpeg")


@app.post("/internal/worker", include_in_schema=False)
def worker(request: Request):
    token = request.headers.get("authorization", "")
    if not WORKER_SECRET or not hmac.compare_digest(token.encode(), f"Bearer {WORKER_SECRET}".encode()):
        raise HTTPException(404)
    run_worker(store)
    return {"ok": True}


app.frontend("/", directory="dist", fallback="index.html", check_dir=False)


logging.getLogger("httpx").setLevel(logging.WARNING)
