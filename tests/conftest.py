"""Тесты идут на настоящем PostgreSQL: блокировки и очередь на подделке не проверить.

TEST_DATABASE_URL — готовая ПУСТАЯ база (так в CI). Без неё поднимается временный сервер из локального PostgreSQL.
"""

import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text

from app import worker
from app.config import Settings, get_settings
from app.db import get_engine

KEY = "test-key-123"


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    if url := os.environ.get("TEST_DATABASE_URL"):
        yield url
        return
    if not shutil.which("initdb"):
        pytest.exit("Нужен PostgreSQL в PATH или переменная TEST_DATABASE_URL", 1)
    folder = tempfile.mkdtemp(prefix="pg-", dir="/tmp")
    data = f"{folder}/data"
    env = {**os.environ, "LC_ALL": "C"}
    quiet = {"check": True, "stdout": subprocess.DEVNULL, "env": env}
    try:
        locale = ["--locale-provider=icu", "--icu-locale=und"]  # иначе поиск не учтёт регистр кириллицы
        subprocess.run(["initdb", "-D", data, "-U", "postgres", "-A", "trust", "-E", "UTF8", *locale], **quiet)
        options = f"-k {folder} -c listen_addresses='' -c fsync=off"
        subprocess.run(["pg_ctl", "-D", data, "-w", "-l", f"{folder}/log", "-o", options, "start"], **quiet)
        yield f"postgresql+psycopg://postgres@/postgres?host={folder}"
    finally:
        subprocess.run(["pg_ctl", "-D", data, "-m", "immediate", "stop"], stdout=subprocess.DEVNULL)
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture(scope="session")
def settings(database_url: str) -> Settings:
    os.environ |= {"DATABASE_URL": database_url, "API_KEY": KEY, "RETRY_DELAY_S": "0", "MAX_FILE_MB": "1"}
    get_settings.cache_clear()
    get_engine.cache_clear()
    return get_settings()


@pytest.fixture(scope="session")
def migrated(settings: Settings) -> Iterator[Engine]:
    command.upgrade(Config("alembic.ini"), "head")
    engine = create_engine(settings.database_url)
    yield engine
    engine.dispose()
    get_engine().dispose()


@pytest.fixture
def engine(migrated: Engine) -> Engine:
    with migrated.begin() as conn:
        conn.execute(text("TRUNCATE imports, import_files, row_errors, products, price_changes RESTART IDENTITY"))
    return migrated


@pytest.fixture
def client(engine: Engine) -> Iterator[TestClient]:
    from app.api import app

    with TestClient(app, headers={"X-API-Key": KEY}) as client:
        yield client


@pytest.fixture
def work(engine: Engine, settings: Settings) -> Callable[[], None]:
    """Обработать всё, что стоит в очереди."""

    def run() -> None:
        while worker.run_once(engine, settings):
            pass

    return run
