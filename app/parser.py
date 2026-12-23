"""Разбор прайс-листа: CSV или XLSX → строки товаров и понятные ошибки. Базы здесь нет, только чистые функции."""

import csv
import io
import re
import tempfile
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import IO, Any
from xml.etree.ElementTree import ParseError

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException


class FileError(Exception):
    """Файл нельзя импортировать целиком. Повтор не поможет, текст показывается пользователю."""


@dataclass(frozen=True)
class Row:
    sku: str
    name: str
    price: Decimal
    stock: int | None  # None — в файле остатка нет, в базе он не меняется


@dataclass(frozen=True)
class Issue:
    field: str
    value: str
    message: str


@dataclass
class Parsed:
    line: int
    row: Row | None = None
    issues: list[Issue] = field(default_factory=list)


HEADERS = {
    "sku": {"артикул", "арт", "код", "код товара", "sku"},
    "name": {"наименование", "название", "товар", "номенклатура", "name"},
    "price": {"цена", "цена руб", "цена ₽", "розничная цена", "price"},
    "stock": {"остаток", "количество", "кол-во", "в наличии", "stock", "qty", "quantity"},
}
REQUIRED = {"sku": "артикул", "name": "наименование", "price": "цена"}
HEADER_SEARCH_ROWS = 10  # над таблицей часто стоят название поставщика и дата
MAX_PRICE = Decimal("9999999999.99")
MAX_STOCK = 2_147_483_647

# XLSX — это ZIP: файл в пару мегабайт может распаковаться в гигабайты или объявить миллиард пустых строк.
MAX_UNPACKED = 200 * 1024 * 1024
MAX_EAGER_TAGS = 6_000_000  # общие строки и стили openpyxl держит в памяти целиком
MAX_SHEET_ROWS = 1_048_576  # предел самого Excel
MAX_SHEET_COLUMNS = 200

XLSX_ERRORS = (
    RuntimeError,
    zipfile.BadZipFile,
    zlib.error,
    InvalidFileException,
    ParseError,
    KeyError,
    ValueError,
    TypeError,
    OSError,
)

Cells = tuple[Any, ...]
Lines = Iterable[tuple[int, Cells]]


def parse(content: bytes, max_rows: int) -> Iterator[Parsed]:
    """Построчно отдаёт товары и ошибки. Дубли артикула внутри файла — ошибка, действует первая строка."""
    columns, lines = _open_xlsx(content) if content.startswith(b"PK\x03\x04") else _open_csv(content)
    seen: dict[str, int] = {}
    count = 0
    for line, cells in lines:
        if all(_blank(c) for c in cells):
            continue
        count += 1
        if count > max_rows:
            raise FileError(f"В файле больше {max_rows} строк")
        parsed = _parse_row(line, cells, columns)
        if parsed.row:
            first = seen.setdefault(parsed.row.sku, line)
            if first != line:
                issue = Issue("артикул", parsed.row.sku, f"Артикул уже был в строке {first}")
                parsed = Parsed(line, issues=[issue])
        yield parsed
    if not count:
        raise FileError("В файле нет строк с товарами")


def parse_price(value: Any) -> Decimal:
    if isinstance(value, int | float | Decimal) and not isinstance(value, bool):
        price = Decimal(str(value))
        if not price.is_finite():
            raise ValueError("Не похоже на цену")
        price = price.quantize(Decimal("0.01")) if abs(price) <= MAX_PRICE else price
    else:
        price = _price_from_text(str(value))
    if price <= 0:
        raise ValueError("Цена должна быть больше нуля")
    if price > MAX_PRICE:
        raise ValueError("Слишком большая цена")
    return price


def _price_from_text(value: str) -> Decimal:
    text = re.sub(r"\s+", " ", value).strip().lower()
    text = re.sub(r"\s*(₽|руб\.?|р\.?)$", "", text)
    match = re.fullmatch(r"(\d+|\d{1,3}(?:([ .,])\d{3})(?:\2\d{3})*)(?:([.,])(\d{1,2}))?", text, re.ASCII)
    if not match:
        raise ValueError("Не похоже на цену")
    whole, group, point, cents = match.groups()
    if group and group == point:
        raise ValueError("Не похоже на цену")
    if group in {".", ","} and not point and whole.count(group) == 1:
        # «1,299» — это тысяча или рубль с копейками? Угадывать цену нельзя.
        raise ValueError("Непонятно, где копейки: запишите цену как 1299 или 1299,00")
    return Decimal(re.sub(r"[ .,]", "", whole) + "." + (cents or "0"))


def parse_stock(value: Any) -> int:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = re.sub(r"\s*шт\.?$", "", re.sub(r"\s", " ", str(value)).strip().lower())
    if not re.fullmatch(r"\d+|\d{1,3}(?: \d{3})+", text, re.ASCII):
        raise ValueError("Остаток должен быть целым числом от нуля")
    # Длину проверяем до int(): гигантское число иначе уронит разбор.
    digits = text.replace(" ", "").lstrip("0") or "0"
    if len(digits) > 10 or int(digits) > MAX_STOCK:
        raise ValueError("Слишком большой остаток")
    return int(digits)


def _parse_row(line: int, cells: Cells, columns: dict[str, int]) -> Parsed:
    def cell(name: str) -> Any:
        index = columns.get(name)
        return cells[index] if index is not None and index < len(cells) else None

    issues: list[Issue] = []

    def fail(title: str, value: Any, message: str) -> None:
        issues.append(Issue(title, "" if value is None else _printable(str(value))[:100], message))

    texts = {}
    for name, title, limit in (("sku", "артикул", 64), ("name", "наименование", 500)):
        value = cell(name)
        text = _text(value)
        if not text:
            fail(title, value, "Пустое значение")
        elif len(text) > limit:
            fail(title, value, f"Длиннее {limit} символов")
        elif "\x00" in text:
            fail(title, value, "Недопустимый символ")
        texts[name] = text

    price, stock = Decimal(0), None
    raw_price, raw_stock = cell("price"), cell("stock")
    if _blank(raw_price):
        fail("цена", raw_price, "Пустое значение")
    else:
        try:
            price = parse_price(raw_price)
        except ValueError as e:
            fail("цена", raw_price, str(e))
    if not _blank(raw_stock):
        try:
            stock = parse_stock(raw_stock)
        except ValueError as e:
            fail("остаток", raw_stock, str(e))

    if issues:
        return Parsed(line, issues=issues)
    return Parsed(line, Row(texts["sku"], texts["name"], price, stock))


def _open_csv(content: bytes) -> tuple[dict[str, int], Lines]:
    if content.startswith(b"\xd0\xcf\x11\xe0"):
        raise FileError("Старый формат .xls не поддерживается, сохраните файл как .xlsx")
    text = _decode(content)
    best: set[str] = set()
    for delimiter in ";,\t|":
        lines = _csv_lines(text, delimiter)
        columns, missing = _find_header(lines)
        if not missing:
            return columns, lines
        if len(missing) < len(best) or not best:
            best = missing
    raise _missing_columns(best)


def _csv_lines(text: str, delimiter: str) -> Iterator[tuple[int, Cells]]:
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    try:
        for row in reader:
            yield reader.line_num, tuple(row)
    except csv.Error as e:
        raise FileError(f"CSV повреждён около строки {reader.line_num}") from e


def _decode(content: bytes) -> str:
    # cp1251 — «CSV» из русского Excel
    utf16 = content.startswith((b"\xff\xfe", b"\xfe\xff"))
    encodings = ["utf-16"] if utf16 else ["utf-8-sig", "cp1251"]
    for encoding in encodings:
        try:
            text = content.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" not in text:
            return text
    raise FileError("Файл не похож на CSV или XLSX")


def _open_xlsx(content: bytes) -> tuple[dict[str, int], Lines]:
    try:
        book = load_workbook(_unpack_safely(content), read_only=True, data_only=True)
    except XLSX_ERRORS as e:
        raise FileError("Файл XLSX повреждён") from e
    best: set[str] = set()
    for sheet in book.worksheets:
        lines = _xlsx_lines(sheet)
        columns, missing = _find_header(lines)
        if not missing:
            return columns, lines
        if len(missing) < len(best) or not best:
            best = missing
    raise _missing_columns(best)


def _unpack_safely(content: bytes) -> IO[bytes]:
    """Пересобирает архив без сжатия, считая байты по факту.

    Размеру из заголовка ZIP верить нельзя: его можно подделать, и тогда чтение части целиком займёт всю память.
    Чтение небольшими порциями ограничено всегда.
    """
    unpacked = tags = 0
    result = tempfile.TemporaryFile()  # noqa: SIM115 — закроется вместе с книгой
    with zipfile.ZipFile(io.BytesIO(content)) as source, zipfile.ZipFile(result, "w", zipfile.ZIP_STORED) as target:
        for entry in source.infolist():
            if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise FileError("Файл XLSX повреждён")
            streamed = entry.filename.lstrip("/").startswith("xl/worksheets/")
            with source.open(entry) as part, target.open(entry.filename, "w") as copy:
                while chunk := part.read(1024 * 1024):
                    unpacked += len(chunk)
                    if not streamed:
                        tags += chunk.count(b"<")
                    if unpacked > MAX_UNPACKED or tags > MAX_EAGER_TAGS:
                        raise FileError("Файл XLSX слишком большой после распаковки")
                    copy.write(chunk)
    result.seek(0)
    return result


def _xlsx_lines(sheet: Any) -> Iterator[tuple[int, Cells]]:
    rows = sheet.iter_rows(max_row=MAX_SHEET_ROWS, max_col=MAX_SHEET_COLUMNS, values_only=True)
    try:
        yield from enumerate(rows, start=1)
    except XLSX_ERRORS as e:
        raise FileError("Файл XLSX повреждён") from e


def _find_header(lines: Iterator[tuple[int, Cells]]) -> tuple[dict[str, int], set[str]]:
    """Ищет строку заголовков среди первых строк. Итератор остаётся сразу после неё."""
    best = set(REQUIRED)
    for _, (_, cells) in zip(range(HEADER_SEARCH_ROWS), lines, strict=False):
        columns: dict[str, int] = {}
        for index, value in enumerate(cells):
            title = re.sub(r"[\s.,()]+", " ", str(value or "").lower().replace("ё", "е")).strip()
            for name, aliases in HEADERS.items():
                if title in aliases:
                    columns.setdefault(name, index)
        missing = REQUIRED.keys() - columns.keys()
        if not missing:
            return columns, set()
        best = min(best, missing, key=len)
    return {}, best


def _missing_columns(missing: set[str]) -> FileError:
    titles = ", ".join(title for name, title in REQUIRED.items() if name in missing)
    return FileError(f"Не найдены колонки: {titles}")


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)  # Excel хранит артикул 1001 как 1001.0
    return " ".join(str(value).split())


def _printable(value: str) -> str:
    return value.replace("\x00", "�")
