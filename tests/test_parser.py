import io
import time
import tracemalloc
import zipfile
from decimal import Decimal

import pytest
from openpyxl import Workbook

from app import parser
from app.parser import FileError, Row, parse, parse_price, parse_stock


def read(content: bytes | str, max_rows: int = 100):
    return list(parse(content.encode() if isinstance(content, str) else content, max_rows))


def xlsx(*rows) -> bytes:
    book = Workbook()
    for row in rows:
        book.active.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1299", "1299"),
        ("1299,5", "1299.50"),
        ("1 299,50", "1299.50"),
        ("1\u00a0299,50 ₽", "1299.50"),
        ("1.299,50", "1299.50"),
        ("1,299.50", "1299.50"),
        ("1.234.567", "1234567"),
        ("99 руб.", "99"),
        ("99 р", "99"),
        (1299, "1299"),
        (0.1 + 0.2, "0.30"),
    ],
)
def test_price(value, expected):
    assert parse_price(value) == Decimal(expected)


@pytest.mark.parametrize(
    "value",
    ["1,299", "1.299", "12 99", "по запросу", "0", "-5", "1e5", "1,2,3", "1.234.56", "12,345,67", "99999999999",
     0, -1, True, float("nan"), float("inf"), "١٢"],
)  # fmt: skip
def test_bad_price(value):
    with pytest.raises(ValueError):
        parse_price(value)


@pytest.mark.parametrize(("value", "expected"), [("12", 12), ("1 200 шт.", 1200), (5.0, 5), (0, 0), ("007", 7)])
def test_stock(value, expected):
    assert parse_stock(value) == expected


@pytest.mark.parametrize("value", ["-1", "1.5", 1.5, "много", "3000000000", "9" * 5000, True])
def test_bad_stock(value):
    with pytest.raises(ValueError):
        parse_stock(value)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1251", "utf-16"])
@pytest.mark.parametrize("delimiter", [";", ",", "\t"])
def test_csv_encodings_and_delimiters(encoding, delimiter):
    text = delimiter.join(["Артикул", "Наименование", "Цена", "Остаток"]) + "\n"
    text += delimiter.join(["A-1", "Дрель", "100", "5"]) + "\n"
    [parsed] = read(text.encode(encoding))
    assert parsed.row == Row("A-1", "Дрель", Decimal(100), 5)


def test_header_below_supplier_caption():
    [parsed] = read("ООО Поставщик;;\nПрайс от 01.12;;\n\nЦена, руб.;Код товара;Товар\n10;7;Гвоздь\n")
    assert parsed.line == 5
    assert parsed.row == Row("7", "Гвоздь", Decimal(10), None)


def test_xlsx_numbers_keep_their_look():
    [parsed] = read(xlsx(["Прайс"], [], ["Артикул", "Название", "Цена", "Кол-во"], [1001.0, "Пила", 99.9, 3.0]))
    assert parsed.line == 4
    assert parsed.row == Row("1001", "Пила", Decimal("99.90"), 3)


def test_all_problems_of_a_row_are_reported():
    [parsed] = read("sku,name,price,stock\n,,abc,-1\n")
    assert parsed.row is None
    assert [i.field for i in parsed.issues] == ["артикул", "наименование", "цена", "остаток"]


def test_duplicate_sku_first_row_wins():
    first, second = read("sku,name,price\nA,One,1\nA,Two,2\n")
    assert first.row.name == "One"
    assert second.row is None
    assert "строке 2" in second.issues[0].message


def test_blank_rows_are_skipped_and_short_rows_reported():
    rows = read("sku,name,price\n,,\n\nA,One\n")
    assert len(rows) == 1
    assert rows[0].issues[0].field == "цена"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"sku,name\nA,One\n", "цена"),
        (b"hello", "артикул, наименование, цена"),
        (b"sku,name,price\n", "нет строк"),
        (b"PK\x03\x04broken", "повреждён"),
        (b"\xd0\xcf\x11\xe0old excel", ".xls"),
        (b"\x89PNG\x00\x00\x98", "не похож"),
    ],
)
def test_unusable_file(content, message):
    with pytest.raises(FileError, match=message):
        read(content)


def test_row_limit():
    with pytest.raises(FileError, match="больше 2"):
        read("sku,name,price\n" + "".join(f"{i},x,1\n" for i in range(3)), max_rows=2)


def repack(content: bytes, change) -> bytes:
    """Пересобирает XLSX, изменив XML первого листа."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(content)) as old, zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as new:
        for name in old.namelist():
            data = old.read(name)
            new.writestr(name, change(data) if name == "xl/worksheets/sheet1.xml" else data)
    return buffer.getvalue()


SHEET = xlsx(["sku", "name", "price"], ["A", "One", 1], ["B", "Two", 2])


def test_zip_bomb_is_rejected_before_unpacking():
    bomb = repack(SHEET, lambda xml: xml + b" " * (parser.MAX_UNPACKED + 1))
    assert len(bomb) < 1024 * 1024
    with pytest.raises(FileError, match="после распаковки"):
        read(bomb)


def test_endless_blank_rows_stop_at_excel_limit(monkeypatch):
    monkeypatch.setattr(parser, "MAX_SHEET_ROWS", 1000)
    far = repack(SHEET, lambda xml: xml.replace(b'r="3"', b'r="999999999"').replace(b'"B3"', b'"B999999999"'))
    assert [p.row.sku for p in read(far)] == ["A"]


def test_xml_broken_in_the_middle_is_a_file_error():
    with pytest.raises(FileError, match="повреждён"):
        read(repack(SHEET, lambda xml: xml[: xml.index(b'r="3"')] + b"<<<"))


def test_forged_size_in_zip_header_does_not_help():
    size = 50 * 1024 * 1024
    bomb = repack(SHEET, lambda xml: xml + b" " * (size - len(xml)))
    forged = bomb.replace(size.to_bytes(4, "little"), (1000).to_bytes(4, "little"))
    assert forged != bomb
    tracemalloc.start()
    try:
        with pytest.raises(FileError, match="повреждён"):
            read(forged)
        assert tracemalloc.get_traced_memory()[1] < 10 * 1024 * 1024
    finally:
        tracemalloc.stop()


def test_xml_entities_are_forbidden():
    doctype = b'<!DOCTYPE x [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;">]>'
    with pytest.raises(FileError, match="повреждён"):
        read(repack(SHEET, lambda xml: xml.replace(b"<worksheet", doctype + b"<worksheet", 1)))


def test_long_spaces_in_stock_are_not_quadratic():
    started = time.perf_counter()
    with pytest.raises(ValueError):
        parse_stock("1" + " " * 200_000 + "x")
    assert time.perf_counter() - started < 1
