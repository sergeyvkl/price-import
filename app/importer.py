"""Запись прайс-листа в базу одной транзакцией: либо применился весь файл, либо ничего."""

from typing import Any

from sqlalchemy import Connection, Engine, insert, select, text

from app import queue
from app.models import ImportFile, RowError
from app.sandbox import parse_isolated

APPLY_LOCK = 7_401_001  # pg_advisory_lock: файлы разбираются параллельно, а записываются по одному

CREATE_STAGING = """
    CREATE TEMP TABLE staging (sku text PRIMARY KEY, name text, price numeric(12, 2), stock int) ON COMMIT DROP
"""

COUNT = text("""
    SELECT count(*) FILTER (WHERE p.sku IS NULL) AS rows_created,
           count(*) FILTER (WHERE p.import_id > :id) AS rows_stale,
           count(*) FILTER (WHERE p.import_id < :id AND (p.name, p.price, p.stock)
                            IS DISTINCT FROM (s.name, s.price, coalesce(s.stock, p.stock))) AS rows_updated,
           count(*) FILTER (WHERE p.import_id < :id AND (p.name, p.price, p.stock)
                            IS NOT DISTINCT FROM (s.name, s.price, coalesce(s.stock, p.stock))) AS rows_unchanged
    FROM staging s LEFT JOIN products p USING (sku)
""")

SAVE_PRICE_CHANGES = text("""
    INSERT INTO price_changes (import_id, sku, old_price, new_price)
    SELECT :id, sku, p.price, s.price
    FROM staging s JOIN products p USING (sku)
    WHERE p.import_id < :id AND p.price <> s.price
    ORDER BY sku
""")

# import_id обновляется и у неизменившихся товаров: иначе запоздавший старый файл откатил бы их.
UPDATE_PRODUCTS = text("""
    UPDATE products p
    SET name = s.name, price = s.price, stock = coalesce(s.stock, p.stock), import_id = :id,
        updated_at = CASE WHEN (p.name, p.price, p.stock)
                               IS DISTINCT FROM (s.name, s.price, coalesce(s.stock, p.stock))
                          THEN now() ELSE p.updated_at END
    FROM staging s
    WHERE p.sku = s.sku AND p.import_id < :id
""")

INSERT_PRODUCTS = text("""
    INSERT INTO products (sku, name, price, stock, import_id)
    SELECT s.sku, s.name, s.price, coalesce(s.stock, 0), :id
    FROM staging s
    WHERE NOT EXISTS (SELECT FROM products p WHERE p.sku = s.sku)
""")


def run(engine: Engine, job: queue.Job, max_rows: int, max_stored_errors: int) -> None:
    with engine.begin() as conn:
        content = conn.scalar(select(ImportFile.content).where(ImportFile.import_id == job.id))
        if content is None:
            raise queue.LeaseLost
        total, invalid, errors = _load_staging(conn, content, max_rows, max_stored_errors)

        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": APPLY_LOCK})
        params = {"id": job.id}
        counters = dict(conn.execute(COUNT, params).one()._mapping)
        conn.execute(SAVE_PRICE_CHANGES, params)
        conn.execute(UPDATE_PRODUCTS, params)
        conn.execute(INSERT_PRODUCTS, params)
        if errors:
            conn.execute(insert(RowError), [{"import_id": job.id, **e} for e in errors])
        queue.finish(conn, job, rows_total=total, rows_invalid=invalid, **counters)


def _load_staging(
    conn: Connection, content: bytes, max_rows: int, max_stored_errors: int
) -> tuple[int, int, list[dict[str, Any]]]:
    total = invalid = 0
    errors: list[dict[str, Any]] = []
    driver = conn.connection.driver_connection
    assert driver is not None
    with driver.cursor() as cursor:
        cursor.execute(CREATE_STAGING)
        with cursor.copy("COPY staging (sku, name, price, stock) FROM STDIN") as copy:
            for parsed in parse_isolated(content, max_rows):
                total += 1
                if parsed.row:
                    row = parsed.row
                    copy.write_row((row.sku, row.name, row.price, row.stock))
                    continue
                invalid += 1
                for issue in parsed.issues[: max_stored_errors - len(errors)]:
                    errors.append(
                        {
                            "line": parsed.line,
                            "field": issue.field,
                            "value": issue.value,
                            "message": issue.message,
                        }
                    )
        cursor.execute("ANALYZE staging")
    return total, invalid, errors
