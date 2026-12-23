"""Фоновый воркер: python -m app.worker. Можно запустить несколько копий."""

import logging
import signal
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app import importer, queue
from app.config import Settings, get_settings
from app.db import get_engine
from app.parser import FileError

log = logging.getLogger("worker")


def run_once(engine: Engine, settings: Settings) -> bool:
    """Обрабатывает одну задачу. False — очередь пуста."""
    job = queue.claim(engine, settings.lease_s, settings.max_attempts)
    if job is None:
        return False
    log.info("импорт %s: попытка %s", job.id, job.attempt)
    try:
        with _heartbeat(engine, job, settings.lease_s):
            importer.run(engine, job, settings.max_rows, settings.max_stored_errors)
        log.info("импорт %s: готово", job.id)
    except queue.LeaseLost:
        log.warning("импорт %s: задачу забрал другой воркер", job.id)
    except FileError as e:
        log.info("импорт %s: файл отклонён: %s", job.id, e)
        reason = str(e)
        _report(lambda: queue.fail(engine, job, reason), job)
    except Exception:
        # Подробности — в лог, пользователю их видеть незачем.
        log.exception("импорт %s: сбой", job.id)
        if job.attempt >= settings.max_attempts:
            _report(lambda: queue.fail(engine, job, "Внутренняя ошибка, попытки закончились"), job)
        else:
            delay = settings.retry_delay_s * 2 ** (job.attempt - 1)
            _report(lambda: queue.retry(engine, job, "Сбой, будет повтор", delay), job)
    return True


def _report(action: Callable[[], None], job: queue.Job) -> None:
    """Если база недоступна и статус не записать, задачу вернёт истёкшая аренда."""
    try:
        action()
    except (queue.LeaseLost, SQLAlchemyError) as e:
        log.warning("импорт %s: статус не записан (%s)", job.id, type(e).__name__)


@contextmanager
def _heartbeat(engine: Engine, job: queue.Job, lease_s: float) -> Iterator[None]:
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(lease_s / 3):
            try:
                if not queue.extend(engine, job, lease_s):
                    return
            except SQLAlchemyError:
                log.warning("импорт %s: не удалось продлить аренду", job.id)

    thread = threading.Thread(target=beat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings, engine = get_settings(), get_engine()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())  # текущий файл дорабатывается до конца

    log.info("воркер запущен")
    while not stop.is_set():
        try:
            busy = run_once(engine, settings)
        except SQLAlchemyError:
            log.exception("база недоступна")
            busy = False
        if not busy:
            stop.wait(settings.poll_s)
    log.info("воркер остановлен")


if __name__ == "__main__":
    main()
