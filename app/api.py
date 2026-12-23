import secrets
from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Response, Security, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Engine, or_, select, text
from sqlalchemy.orm import Session
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import queue
from app.config import Settings, get_settings
from app.db import get_engine
from app.models import Import, PriceChange, Product, RowError

Config = Annotated[Settings, Depends(get_settings)]
Db = Annotated[Engine, Depends(get_engine)]


def get_session(engine: Db) -> Iterator[Session]:
    with Session(engine) as session:
        yield session


Read = Annotated[Session, Depends(get_session)]
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]


def check_key(
    settings: Config, key: Annotated[str | None, Security(APIKeyHeader(name="X-API-Key", auto_error=False))]
) -> None:
    if key is None or not secrets.compare_digest(key.encode(), settings.api_key.encode()):
        raise HTTPException(401, "Неверный ключ API")


class UploadGuard:
    """Проверяет ключ и размер до приёма тела: FastAPI сначала читает файл целиком и лишь потом вызывает зависимости."""

    FORM_OVERHEAD = 64 * 1024  # заголовки multipart вокруг файла

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await self.app(scope, receive, send)
        settings, headers = get_settings(), Headers(scope=scope)
        limit = settings.max_file_mb * 1024 * 1024 + self.FORM_OVERHEAD
        too_large = HTTPException(413, f"Файл больше {settings.max_file_mb} МБ")
        try:
            check_key(settings, headers.get("X-API-Key"))
            length = headers.get("Content-Length", "")
            if length.isascii() and length.isdigit() and (len(length) > 15 or int(length) > limit):
                raise too_large
        except HTTPException as e:
            return await JSONResponse({"detail": e.detail}, e.status_code)(scope, receive, send)

        received = 0

        async def counted() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:  # Content-Length не прислали
                raise too_large
            return message

        await self.app(scope, counted, send)


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class ImportOut(Out):
    id: int
    filename: str
    size: int
    status: str
    error: str | None
    attempts: int
    rows_total: int
    rows_created: int
    rows_updated: int
    rows_unchanged: int
    rows_stale: int
    rows_invalid: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class RowErrorOut(Out):
    line: int
    field: str
    value: str
    message: str


class PriceChangeOut(Out):
    sku: str
    name: str
    old_price: Decimal
    new_price: Decimal


class ProductOut(Out):
    sku: str
    name: str
    price: Decimal
    stock: int
    updated_at: datetime


api = APIRouter(prefix="/api", dependencies=[Depends(check_key)])


@api.post("/imports", status_code=202)
def create_import(file: UploadFile, response: Response, settings: Config, engine: Db) -> ImportOut:
    """Принимает файл и сразу отвечает 202, обработка идёт в воркере. Тот же файл в очереди — 200 и прежний импорт."""
    limit = settings.max_file_mb * 1024 * 1024
    content = file.file.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(413, f"Файл больше {settings.max_file_mb} МБ")
    if not content:
        raise HTTPException(422, "Файл пустой")
    filename = (file.filename or "без имени").replace("\x00", "")[:255]
    import_id, created = queue.enqueue(engine, filename, content)
    if not created:
        response.status_code = 200
    with Session(engine) as session:
        return ImportOut.model_validate(session.get_one(Import, import_id))


@api.get("/imports")
def list_imports(session: Read, limit: Limit = 20, offset: Offset = 0) -> list[ImportOut]:
    rows = session.scalars(select(Import).order_by(Import.id.desc()).limit(limit).offset(offset))
    return [ImportOut.model_validate(r) for r in rows]


@api.get("/imports/{import_id}")
def get_import(import_id: int, session: Read) -> ImportOut:
    return ImportOut.model_validate(_find(session, import_id))


@api.get("/imports/{import_id}/errors")
def get_errors(import_id: int, session: Read, limit: Limit = 100, offset: Offset = 0) -> list[RowErrorOut]:
    _find(session, import_id)
    query = select(RowError).where(RowError.import_id == import_id).order_by(RowError.id)
    return [RowErrorOut.model_validate(r) for r in session.scalars(query.limit(limit).offset(offset))]


@api.get("/imports/{import_id}/price-changes")
def get_price_changes(import_id: int, session: Read, limit: Limit = 100, offset: Offset = 0) -> list[PriceChangeOut]:
    _find(session, import_id)
    query = (
        select(PriceChange.sku, Product.name, PriceChange.old_price, PriceChange.new_price)
        .join(Product, Product.sku == PriceChange.sku)
        .where(PriceChange.import_id == import_id)
        .order_by(PriceChange.id)
    )
    return [PriceChangeOut.model_validate(r) for r in session.execute(query.limit(limit).offset(offset))]


@api.get("/products")
def list_products(
    session: Read,
    q: Annotated[str, Query(max_length=100, pattern=r"^[^\x00]*$")] = "",
    limit: Limit = 50,
    offset: Offset = 0,
) -> list[ProductOut]:
    query = select(Product).order_by(Product.sku)
    if q := q.strip():
        query = query.where(
            or_(Product.sku.istartswith(q, autoescape=True), Product.name.icontains(q, autoescape=True))
        )
    return [ProductOut.model_validate(r) for r in session.scalars(query.limit(limit).offset(offset))]


def _find(session: Session, import_id: int) -> Import:
    found = session.get(Import, import_id) if 0 < import_id < 2**63 else None
    if found is None:
        raise HTTPException(404, "Импорт не найден")
    return found


app = FastAPI(title="Импорт прайс-листов", version="1.0.0")
app.add_middleware(UploadGuard)
app.include_router(api)


@app.get("/health")
def health(engine: Db) -> dict[str, str]:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(Path(__file__).parent / "static" / "index.html")
