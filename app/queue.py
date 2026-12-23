"""Очередь задач в PostgreSQL.

Задача — строка таблицы imports. Воркер забирает её через FOR UPDATE SKIP LOCKED и держит аренду locked_until,
которую продлевает, пока жив. Номер попытки служит токеном: если аренда истекла и задачу забрал другой воркер,
первый уже не сможет записать результат.
"""

import hashlib
from dataclasses import dataclass

from sqlalchemy import Connection, Engine, Update, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.models import Import, ImportFile

# Текстом, а не параметрами: с параметрами PostgreSQL не узнаёт частичный индекс, когда кэширует план запроса.
ACTIVE = text("status IN ('queued', 'running')")


@dataclass(frozen=True)
class Job:
    id: int
    attempt: int


class LeaseLost(Exception):
    """Задачу уже забрал другой воркер."""


def enqueue(engine: Engine, filename: str, content: bytes) -> tuple[int, bool]:
    """Ставит файл в очередь. Возвращает id и признак «создан»: такой же файл в очереди второй раз не появится."""
    sha256 = hashlib.sha256(content).hexdigest()
    while True:
        with engine.begin() as conn:
            created = conn.scalar(
                insert(Import)
                .values(filename=filename, sha256=sha256, size=len(content))
                .on_conflict_do_nothing(index_elements=["sha256"], index_where=ACTIVE)
                .returning(Import.id)
            )
            if created is not None:
                conn.execute(insert(ImportFile).values(import_id=created, content=content))
                return created, True
            existing = conn.scalar(select(Import.id).where(Import.sha256 == sha256, ACTIVE))
            if existing is not None:
                return existing, False
        # Тот файл завершился между двумя запросами — пробуем ещё раз.


CLAIM = text("""
    UPDATE imports
    SET status = 'running', attempts = attempts + 1, error = NULL,
        started_at = now(), locked_until = now() + make_interval(secs => :lease)
    WHERE id = (
        SELECT id FROM imports
        WHERE (status = 'queued' AND run_after <= now()) OR (status = 'running' AND locked_until < now())
        ORDER BY id
        FOR UPDATE SKIP LOCKED
        LIMIT 1
    )
    RETURNING id, attempts
""")

BURY = text("""
    WITH dead AS (
        UPDATE imports
        SET status = 'failed', finished_at = now(), locked_until = NULL,
            error = 'Обработка несколько раз прервалась'
        WHERE id IN (
            SELECT id FROM imports
            WHERE status = 'running' AND locked_until < now() AND attempts >= :max_attempts
            FOR UPDATE SKIP LOCKED
        )
        RETURNING id
    )
    DELETE FROM import_files USING dead WHERE import_id = dead.id
""")


def claim(engine: Engine, lease_s: float, max_attempts: int) -> Job | None:
    with engine.begin() as conn:
        # Файл, на котором воркер падает раз за разом, не должен крутиться вечно.
        conn.execute(BURY, {"max_attempts": max_attempts})
        row = conn.execute(CLAIM, {"lease": lease_s}).one_or_none()
    return Job(row.id, row.attempts) if row else None


def extend(engine: Engine, job: Job, lease_s: float) -> bool:
    with engine.begin() as conn:
        result = conn.execute(
            _owned(job).values(locked_until=func.now() + func.make_interval(0, 0, 0, 0, 0, 0, lease_s))
        )
    return result.rowcount == 1


def finish(conn: Connection, job: Job, **counters: int) -> None:
    """Закрывает задачу в той же транзакции, что и запись товаров."""
    _close(conn, job, status="done", error=None, **counters)


def fail(engine: Engine, job: Job, error: str) -> None:
    with engine.begin() as conn:
        _close(conn, job, status="failed", error=error)


def retry(engine: Engine, job: Job, error: str, delay_s: float) -> None:
    with engine.begin() as conn:
        result = conn.execute(
            _owned(job).values(
                status="queued",
                error=error,
                locked_until=None,
                run_after=func.now() + func.make_interval(0, 0, 0, 0, 0, 0, delay_s),
            )
        )
        if result.rowcount != 1:
            raise LeaseLost


def _owned(job: Job) -> Update:
    return update(Import).where(Import.id == job.id, Import.status == "running", Import.attempts == job.attempt)


def _close(conn: Connection, job: Job, **values: object) -> None:
    result = conn.execute(_owned(job).values(finished_at=func.clock_timestamp(), locked_until=None, **values))
    if result.rowcount != 1:
        raise LeaseLost
    conn.execute(delete(ImportFile).where(ImportFile.import_id == job.id))
