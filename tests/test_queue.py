"""Поведение при сбоях и нескольких воркерах."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from app import importer, queue, worker

LEASE, ATTEMPTS = 60, 3


def price(*rows: str) -> bytes:
    return ("sku,name,price\n" + "\n".join(rows)).encode()


def one(engine, sql: str):
    with engine.connect() as conn:
        return conn.execute(text(sql)).one()


def expire(engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("UPDATE imports SET locked_until = now() - interval '1 second' WHERE status = 'running'"))


def run(engine, job) -> None:
    importer.run(engine, job, max_rows=100, max_stored_errors=10)


def test_workers_never_take_the_same_job(engine):
    ids = {queue.enqueue(engine, "p", price(f"{i},x,1"))[0] for i in range(20)}
    with ThreadPoolExecutor(8) as pool:
        jobs = list(pool.map(lambda _: queue.claim(engine, LEASE, ATTEMPTS), range(30)))
    taken = [j.id for j in jobs if j]
    assert len(taken) == len(set(taken))
    # SKIP LOCKED может вернуть «пусто» при гонке, поэтому остаток добираем последовательно.
    while job := queue.claim(engine, LEASE, ATTEMPTS):
        taken.append(job.id)
    assert sorted(taken) == sorted(ids)


def test_parallel_uploads_of_one_file_give_one_import(engine):
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: queue.enqueue(engine, "p", price("A,x,1")), range(16)))
    assert len({import_id for import_id, _ in results}) == 1
    assert sum(created for _, created in results) == 1


def test_crashed_worker_job_is_picked_up_by_another(engine):
    queue.enqueue(engine, "p", price("A,x,1"))
    assert queue.claim(engine, LEASE, ATTEMPTS).attempt == 1
    assert queue.claim(engine, LEASE, ATTEMPTS) is None  # аренда ещё действует
    expire(engine)
    assert queue.claim(engine, LEASE, ATTEMPTS).attempt == 2


def test_late_worker_cannot_write_after_losing_the_job(engine):
    queue.enqueue(engine, "p", price("A,x,1"))
    slow = queue.claim(engine, LEASE, ATTEMPTS)
    expire(engine)
    fast = queue.claim(engine, LEASE, ATTEMPTS)
    with pytest.raises(queue.LeaseLost):
        run(engine, slow)
    assert one(engine, "SELECT count(*) FROM products")[0] == 0
    assert not queue.extend(engine, slow, LEASE)
    run(engine, fast)
    assert one(engine, "SELECT count(*) FROM products")[0] == 1


def test_file_that_kills_workers_is_buried(engine):
    queue.enqueue(engine, "p", price("A,x,1"))
    for _ in range(ATTEMPTS):
        assert queue.claim(engine, LEASE, ATTEMPTS)
        expire(engine)
    assert queue.claim(engine, LEASE, ATTEMPTS) is None
    assert one(engine, "SELECT status FROM imports")[0] == "failed"
    assert one(engine, "SELECT count(*) FROM import_files")[0] == 0


def test_heartbeat_extends_the_lease(engine):
    queue.enqueue(engine, "p", price("A,x,1"))
    job = queue.claim(engine, 1, ATTEMPTS)
    before = one(engine, "SELECT locked_until FROM imports")[0]
    with worker._heartbeat(engine, job, 0.9):
        threading.Event().wait(0.7)
    assert one(engine, "SELECT locked_until FROM imports")[0] > before


def test_failure_rolls_back_and_retry_succeeds(engine, settings, monkeypatch):
    queue.enqueue(engine, "p", price("A,x,1", "B,y,2"))
    real_finish = queue.finish
    calls = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("обрыв в последний момент")
        real_finish(*args, **kwargs)

    monkeypatch.setattr(queue, "finish", flaky)
    assert worker.run_once(engine, settings)
    assert one(engine, "SELECT count(*) FROM products")[0] == 0
    assert tuple(one(engine, "SELECT status, error FROM imports")) == ("queued", "Сбой, будет повтор")

    assert worker.run_once(engine, settings)
    assert tuple(one(engine, "SELECT status, attempts, error FROM imports")) == ("done", 2, None)
    assert one(engine, "SELECT count(*) FROM products")[0] == 2


def test_permanent_failure_stops_after_max_attempts(engine, settings, monkeypatch):
    queue.enqueue(engine, "p", price("A,x,1"))

    def broken(*_, **__):
        raise RuntimeError("секретная подробность")

    monkeypatch.setattr(importer, "run", broken)
    while worker.run_once(engine, settings):
        pass
    status, attempts, error = one(engine, "SELECT status, attempts, error FROM imports")
    assert (status, attempts) == ("failed", 3)
    assert "секретная" not in error


@pytest.mark.parametrize("new_price", [100, 150])
def test_older_file_finished_later_does_not_override_newer(engine, new_price):
    queue.enqueue(engine, "base", price("A,x,100"))
    run(engine, queue.claim(engine, LEASE, ATTEMPTS))
    queue.enqueue(engine, "old", price("A,x,90"))
    queue.enqueue(engine, "new", price(f"A,x,{new_price}", "B,y,1"))
    old, new = (queue.claim(engine, LEASE, ATTEMPTS) for _ in range(2))
    run(engine, new)
    run(engine, old)
    assert one(engine, "SELECT price FROM products WHERE sku = 'A'")[0] == new_price
    assert one(engine, f"SELECT rows_stale FROM imports WHERE id = {old.id}")[0] == 1
    assert one(engine, f"SELECT count(*) FROM price_changes WHERE import_id = {old.id}")[0] == 0


def test_stored_errors_are_capped_but_counted(engine):
    queue.enqueue(engine, "p", price("A,x,1", *(f"E{i},x,bad" for i in range(30))))
    run(engine, queue.claim(engine, LEASE, ATTEMPTS))
    assert one(engine, "SELECT rows_invalid FROM imports")[0] == 30
    assert one(engine, "SELECT count(*) FROM row_errors")[0] == 10
