"""Полный путь: файл → API → очередь → воркер → база."""

import pytest

HEAD = "Артикул;Наименование;Цена;Остаток\n"


@pytest.fixture
def load(client, work):
    def run(body: str, name: str = "price.csv") -> dict:
        response = client.post("/api/imports", files={"file": (name, (HEAD + body).encode())})
        assert response.status_code == 202, response.text
        work()
        return client.get(f"/api/imports/{response.json()['id']}").json()

    return run


def counts(imp: dict) -> dict:
    return {k.removeprefix("rows_"): v for k, v in imp.items() if k.startswith("rows_") and v}


def test_upload_answers_before_processing(client):
    response = client.post("/api/imports", files={"file": ("p.csv", (HEAD + "A;Дрель;10;1\n").encode())})
    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    assert client.get("/api/products").json() == []


def test_create_update_unchanged_invalid(client, load):
    first = load("A;Дрель;100;5\nB;Пила;200;1\nC;Гвоздь;3;900\n")
    assert first["status"] == "done"
    assert counts(first) == {"total": 3, "created": 3}

    second = load("A;Дрель;120,50;5\nB;Пила;200;1\nD;Молоток;50;2\nE;Лом;дорого;1\n")
    assert counts(second) == {"total": 4, "created": 1, "updated": 1, "unchanged": 1, "invalid": 1}

    products = {p["sku"]: p for p in client.get("/api/products").json()}
    assert products.keys() == {"A", "B", "C", "D"}
    assert products["A"]["price"] == "120.50"

    assert client.get(f"/api/imports/{second['id']}/price-changes").json() == [
        {"sku": "A", "name": "Дрель", "old_price": "100.00", "new_price": "120.50"}
    ]
    assert client.get(f"/api/imports/{second['id']}/errors").json() == [
        {"line": 5, "field": "цена", "value": "дорого", "message": "Не похоже на цену"}
    ]


def test_empty_stock_keeps_current_value(client, load):
    load("A;Дрель;100;5\n")
    assert counts(load("A;Дрель;100;\n")) == {"total": 1, "unchanged": 1}
    assert client.get("/api/products").json()[0]["stock"] == 5


def test_unusable_file_fails_without_retries(client, work):
    import_id = client.post("/api/imports", files={"file": ("x.csv", b"hello")}).json()["id"]
    work()
    result = client.get(f"/api/imports/{import_id}").json()
    assert (result["status"], result["attempts"]) == ("failed", 1)
    assert "Не найдены колонки" in result["error"]


def test_same_file_is_queued_once_but_can_be_loaded_again_later(client, work):
    files = {"file": ("p.csv", (HEAD + "A;Дрель;10;1\n").encode())}
    first, second = (client.post("/api/imports", files=files) for _ in range(2))
    assert (first.status_code, second.status_code) == (202, 200)
    assert first.json()["id"] == second.json()["id"]
    work()
    third = client.post("/api/imports", files=files)
    assert third.status_code == 202
    assert third.json()["id"] != first.json()["id"]


def test_search_treats_wildcards_as_text(client, load):
    load("A_1;Скидка 50%;10;1\nAB1;Дрель;10;1\n")
    assert [p["sku"] for p in client.get("/api/products", params={"q": "A_"}).json()] == ["A_1"]
    assert [p["sku"] for p in client.get("/api/products", params={"q": "%"}).json()] == ["A_1"]
    assert [p["sku"] for p in client.get("/api/products", params={"q": "дрель"}).json()] == ["AB1"]


def test_bad_uploads(client):
    assert client.post("/api/imports", files={"file": ("e.csv", b"")}).status_code == 422
    assert client.post("/api/imports", files={"file": ("b.csv", b"x" * (1024 * 1024 + 1))}).status_code == 413
    assert client.get("/api/imports").json() == []


@pytest.mark.parametrize("key", [None, "", "wrong", "ключ".encode()])
def test_api_requires_key(client, key):
    del client.headers["X-API-Key"]
    headers = {} if key is None else {"X-API-Key": key}
    assert client.get("/api/imports", headers=headers).status_code == 401
    assert client.post("/api/imports", headers=headers, files={"file": ("a", b"a")}).status_code == 401


def test_unknown_import_and_open_pages(client):
    for import_id in (999, 0, 10**30):
        assert client.get(f"/api/imports/{import_id}").status_code == 404
    assert client.get("/health").json() == {"status": "ok"}
    assert "text/html" in client.get("/").headers["content-type"]


def test_migration_matches_models(engine):
    from alembic import command
    from alembic.config import Config

    command.check(Config("alembic.ini"))


@pytest.mark.parametrize(("key", "status"), [("wrong", 401), (None, 413)])
def test_streamed_body_without_length(client, key, status):
    """Без Content-Length: чужой запрос не читается вовсе, слишком большой обрывается на пределе."""

    def body():
        yield b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.csv"\r\n\r\n'
        for _ in range(100):
            yield b"x" * 100_000

    headers = {"Content-Type": "multipart/form-data; boundary=x"} | ({"X-API-Key": key} if key else {})
    assert client.post("/api/imports", content=body(), headers=headers).status_code == status
    assert client.get("/api/imports").json() == []


def test_declared_size_is_checked_first(client):
    headers = {"Content-Type": "multipart/form-data; boundary=x", "Content-Length": "9" * 12}
    assert client.post("/api/imports", content=b"", headers=headers).status_code == 413
