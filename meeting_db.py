import os
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

HOSTED = bool(os.getenv("VERCEL"))
DATA_DIR = Path(os.getenv("DATA_DIR") or ROOT / ".data")
database_url = os.getenv("DATABASE_URL")
if database_url:
    database_url = database_url.replace("postgres://", "postgresql+psycopg://", 1)
    database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)
    url = make_url(database_url)
    connect_args = {"connect_timeout": 10}
    if HOSTED:
        url = url.update_query_dict({"sslmode": url.query.get("sslmode", "require")})
        connect_args["prepare_threshold"] = None
    engine = create_engine(
        url,
        pool_pre_ping=True,
        pool_size=1 if HOSTED else 2,
        max_overflow=0 if HOSTED else 1,
        connect_args=connect_args,
    )
elif not HOSTED:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{DATA_DIR / 'meetings.sqlite3'}")
else:
    engine = None

RETENTION = 30 * 86400
TEMP_RETENTION = 86400
UPLOAD_EXPIRY = 2 * 3600 + 300  # Storage upload credentials last two hours.
LEASE = 320
MAX_VIDEO = 50_000_000
MAX_AUDIO = 3_000_000
MEDIA_ALLOWANCE = 900_000_000
DAILY_LIMIT = 3_000_000  # All monetary amounts use integer microdollars.
MOSCOW = ZoneInfo("Europe/Moscow")


def now():
    return int(time.time())


def today():
    return datetime.now(MOSCOW).date().isoformat()


def execute(conn, query, **params):
    return conn.execute(text(query), params)


def one(conn, query, **params):
    row = execute(conn, query, **params).mappings().first()
    return dict(row) if row is not None else None


def many(conn, query, **params):
    return [dict(row) for row in execute(conn, query, **params).mappings()]


def initialize():
    if engine is None:
        raise RuntimeError("DATABASE_URL is required on Vercel")
    if engine.dialect.name == "sqlite":
        with engine.begin() as conn:
            for statement in (ROOT / "schema.sql").read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    conn.execute(text(statement))


@contextmanager
def locked():
    with engine.begin() as conn:
        execute(conn, "UPDATE app_lock SET revision = revision + 1 WHERE id = 1")
        yield conn


def budget(conn, day):
    return one(conn, """
        SELECT COALESCE(SUM(CASE WHEN state = 'settled' THEN cost ELSE 0 END), 0) AS spent,
               COALESCE(SUM(CASE WHEN state IN ('sending', 'unknown') THEN reserved ELSE 0 END), 0)
                   AS reserved,
               COALESCE(MAX(CASE WHEN state = 'settled' THEN estimated ELSE 0 END), 0)
                   AS estimated
        FROM attempts
        WHERE day = :day OR (state IN ('sending', 'unknown') AND day < :day)
        """, day=day)


def schedule_removal(conn, path, due):
    execute(conn, """
        INSERT INTO media_cleanup (path, due) VALUES (:path, :due)
        ON CONFLICT (path, due) DO NOTHING
        """, path=path, due=due)
