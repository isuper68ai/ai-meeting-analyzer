import json
import logging
import tempfile
import uuid
from pathlib import Path

import httpx
import openai

import meeting_ai as ai
from meeting_db import (
    DAILY_LIMIT, LEASE, MAX_AUDIO, RETENTION, TEMP_RETENTION, UPLOAD_EXPIRY,
    budget, engine, execute, locked, many, now, one, schedule_removal, today,
)
from meeting_media import MediaError, audio_path, prepare_media, source_path

log = logging.getLogger(__name__)


def remove_meeting(conn, meeting):
    meeting_id = meeting["id"]
    # Keep a delayed removal for any still-valid upload credential.
    schedule_removal(conn, source_path(meeting), meeting["created"] + UPLOAD_EXPIRY)
    schedule_removal(conn, source_path(meeting), now())
    schedule_removal(conn, audio_path(meeting), now())
    execute(conn, "UPDATE attempts SET meeting_id = NULL WHERE meeting_id = :id", id=meeting_id)
    execute(conn, "DELETE FROM meetings WHERE id = :id", id=meeting_id)


def clean_media(store, limit=2):
    with engine.connect() as conn:
        paths = many(conn, "SELECT path, due FROM media_cleanup WHERE due <= :ts ORDER BY due LIMIT :lim",
                     ts=now(), lim=limit)
    for row in paths:
        try:
            store.delete(row["path"])
        except (httpx.HTTPError, OSError):
            log.warning("Media cleanup deferred")
            continue
        with engine.begin() as conn:
            execute(conn, "DELETE FROM media_cleanup WHERE path = :path AND due = :due",
                    path=row["path"], due=row["due"])


def maintenance(store):
    ts = now()
    with locked() as conn:
        abandoned = many(conn, """
            SELECT * FROM meetings
            WHERE (created <= :expired OR (status = 'uploading' AND created <= :abandoned))
              AND lease_until <= :ts LIMIT 20
            """, expired=ts - RETENTION, abandoned=ts - UPLOAD_EXPIRY, ts=ts)
        for meeting in abandoned:
            remove_meeting(conn, meeting)
        stale = many(conn, """
            SELECT * FROM meetings WHERE status = 'error' AND updated <= :temp
              AND (source_bytes > 0 OR audio_status = 'temporary') LIMIT 20
            """, temp=ts - TEMP_RETENTION)
        for meeting in stale:
            schedule_removal(conn, source_path(meeting), ts)
            if meeting["audio_status"] == "temporary":
                schedule_removal(conn, audio_path(meeting), ts)
            execute(conn, """
                UPDATE meetings SET source_bytes = 0,
                    audio_bytes = CASE WHEN audio_status = 'temporary' THEN 0 ELSE audio_bytes END,
                    audio_status = CASE WHEN audio_status = 'temporary' THEN 'expired' ELSE audio_status END,
                    retryable = CASE WHEN stage = 'analyzing' THEN retryable ELSE 0 END
                WHERE id = :id
                """, id=meeting["id"])
        execute(conn, "DELETE FROM login_attempts WHERE reset_at < :ts", ts=ts - 3600)
        execute(conn, """
            DELETE FROM attempts WHERE meeting_id IS NULL AND state = 'settled' AND day < :day
            """, day=today())
    clean_media(store)


def claim():
    ts = now()
    with locked() as conn:
        meeting = one(conn, """
            SELECT * FROM meetings WHERE status = 'processing' AND lease_until <= :ts
                AND created > :expires ORDER BY created LIMIT 1
            """, ts=ts, expires=ts - RETENTION)
        if not meeting:
            return None
        meeting_id = meeting["id"]
        pending = one(conn, "SELECT id FROM attempts WHERE meeting_id = :id AND state = 'sending'",
                      id=meeting_id)
        if pending:
            execute(conn, "UPDATE attempts SET state = 'unknown' WHERE id = :id", id=pending["id"])
            fail(conn, meeting_id, "Исход запроса OpenAI неизвестен. Расход зарезервирован до сверки.", False)
            return None
        token = uuid.uuid4().hex
        execute(conn, "UPDATE meetings SET lease_until = :lease, lease_token = :token WHERE id = :id",
                lease=ts + LEASE, token=token, id=meeting_id)
        meeting["lease_token"] = token
        return meeting


def fail(conn, meeting_id, message, retryable):
    execute(conn, """
        UPDATE meetings SET status = 'error', error = :message, retryable = :retryable,
            lease_until = 0, lease_token = NULL, updated = :ts WHERE id = :id
        """, message=message, retryable=int(retryable), ts=now(), id=meeting_id)


def current(conn, meeting):
    return one(conn, "SELECT id FROM meetings WHERE id = :id AND lease_token = :token",
               id=meeting["id"], token=meeting["lease_token"]) is not None


def reserve(meeting, model, maximum):
    attempt_id = uuid.uuid4().hex
    with locked() as conn:
        if not current(conn, meeting):
            return None
        day = today()
        amounts = budget(conn, day)
        if amounts["spent"] + amounts["reserved"] + maximum > DAILY_LIMIT:
            fail(conn, meeting["id"], "Операция может превысить суточный лимит $3.", True)
            return None
        execute(conn, """
            INSERT INTO attempts (id, meeting_id, stage, model, day, state, reserved, created)
            VALUES (:aid, :mid, :stage, :model, :day, 'sending', :maximum, :ts)
            """, aid=attempt_id, mid=meeting["id"], stage=meeting["stage"], model=model,
            day=day, maximum=maximum, ts=now())
    return attempt_id


def settle(conn, attempt, cost, request_id):
    execute(conn, """
        UPDATE attempts SET state = 'settled', cost = COALESCE(:cost, reserved),
            provider_id = :request_id WHERE id = :id AND state = 'sending'
        """, cost=cost, request_id=request_id, id=attempt)


def advance(conn, meeting, stage):
    execute(conn, """
        UPDATE meetings SET stage = :stage, lease_until = 0, lease_token = NULL, updated = :ts
        WHERE id = :id
        """, stage=stage, ts=now(), id=meeting["id"])


def process_stage(store, meeting):
    stage = meeting["stage"]
    meeting_id = meeting["id"]
    attempt = None
    try:
        if stage == "extracting":
            duration, size, silent = prepare_media(store, meeting)
            with locked() as conn:
                if current(conn, meeting):
                    execute(conn, """
                        UPDATE meetings SET duration = :duration, audio_bytes = :size,
                            audio_status = 'temporary', source_bytes = 0 WHERE id = :id
                        """, duration=duration, size=size, id=meeting_id)
                    schedule_removal(conn, source_path(meeting), now())
                    schedule_removal(conn, source_path(meeting), meeting["created"] + UPLOAD_EXPIRY)
                    if silent:
                        execute(conn, """
                            UPDATE meetings SET warning = 'В записи не обнаружена различимая речь.',
                                transcript = '{"segments":[]}' WHERE id = :id
                            """, id=meeting_id)
                    advance(conn, meeting, "saving" if silent else "transcribing")
            return

        if stage == "saving":
            with locked() as conn:
                if current(conn, meeting):
                    execute(conn, """
                        UPDATE meetings SET status = 'ready', stage = 'ready', lease_until = 0,
                            lease_token = NULL, audio_status = CASE WHEN audio_bytes > 0
                                THEN 'available' ELSE audio_status END, updated = :ts WHERE id = :id
                        """, ts=now(), id=meeting_id)
            return

        model, maximum = ai.model_and_reserve(stage)
        if stage == "transcribing":
            with tempfile.TemporaryDirectory() as directory:
                audio = Path(directory) / "audio.mp3"
                store.download(audio_path(meeting), audio, MAX_AUDIO)
                content = audio.read_bytes()
        else:
            transcript = json.loads(meeting["transcript"])
            for segment in transcript["segments"]:
                segment["speaker"] = segment.get("original_speaker", segment["speaker"])
                segment.pop("ru", None)
                segment.pop("en", None)
            payload = ai.summary_input(transcript)

        attempt = reserve(meeting, model, maximum)
        if not attempt:
            return
        if stage == "transcribing":
            transcript, cost, request_id = ai.transcribe(content)
            with locked() as conn:
                if current(conn, meeting):
                    settle(conn, attempt, cost, request_id)
                    warning = None if transcript["segments"] else "В записи не обнаружена различимая речь."
                    execute(conn, "UPDATE meetings SET transcript = :data, warning = :warning WHERE id = :id",
                            data=json.dumps(transcript, ensure_ascii=False), warning=warning, id=meeting_id)
                    advance(conn, meeting, "saving" if warning else "analyzing")
        else:
            summary, cost, request_id, warning, finished = ai.summarize(model, payload, transcript)
            with locked() as conn:
                if current(conn, meeting):
                    settle(conn, attempt, cost, request_id)
                    if not finished or (not summary and meeting["summary"]):
                        fail(conn, meeting_id, warning, True)
                        return
                    execute(conn, """
                        UPDATE meetings SET transcript = :transcript, summary = :data, title = COALESCE(:title, title),
                            warning = :warning WHERE id = :id
                        """, transcript=json.dumps(transcript, ensure_ascii=False),
                        data=json.dumps(summary, ensure_ascii=False) if summary else None,
                        title=summary["title"][:200] if summary and not meeting["summary"] else None,
                        warning=warning, id=meeting_id)
                    advance(conn, meeting, "saving")
    except Exception as exc:
        # Error objects from OpenAI and Storage may contain sensitive response bodies.
        log.warning("Meeting stage failed: %s (%s)", stage, type(exc).__name__)
        with locked() as conn:
            if not current(conn, meeting):
                return
            if attempt and isinstance(exc, openai.APIStatusError) and exc.status_code in {401, 403, 404, 429}:
                settle(conn, attempt, None, exc.request_id)
                fail(conn, meeting_id, "OpenAI отклонил запрос. Проверьте доступ к модели или квоту.", True)
            elif attempt:
                execute(conn, "UPDATE attempts SET state = 'unknown', provider_id = :provider WHERE id = :id",
                        id=attempt, provider=getattr(exc, "request_id", None))
                fail(conn, meeting_id, "Исход запроса OpenAI неизвестен. Расход зарезервирован до сверки.", False)
            elif isinstance(exc, (MediaError, ai.AnalysisUnavailable)):
                fail(conn, meeting_id, str(exc), not isinstance(exc, MediaError))
            else:
                fail(conn, meeting_id, "Не удалось выполнить этап. Проверьте соединение и повторите.", True)


def run_worker(store):
    meeting = claim()
    if meeting:
        process_stage(store, meeting)
        clean_media(store, limit=1)
    else:
        maintenance(store)
