import io
import multiprocessing
import sys
import time
import zipfile

import pytest
from openpyxl import Workbook

from app.parser import FileError, parse
from app.sandbox import parse_isolated

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="предел памяти процесса работает только в Linux")
PATHS = ["xl/sharedStrings.xml", "xl/worksheets/strings.xml"]
context_pipe = multiprocessing.get_context("spawn").Pipe
LIMIT = 250 * 1024 * 1024
INLINE = b't="inlineStr"><is><t>One</t></is></c>'
STRINGS_PART = (
    '<Override PartName="/{}" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml" /></Types>'
)


def with_strings(path: str, extra: bytes) -> bytes:
    """XLSX как из Excel: наименование лежит в общих строках по указанному пути, после него — extra."""
    book, original, result = Workbook(), io.BytesIO(), io.BytesIO()
    book.active.append(["sku", "name", "price"])
    book.active.append(["A", "One", 1])
    book.save(original)
    with zipfile.ZipFile(original) as old, zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as new:
        for name in old.namelist():
            data = old.read(name)
            if name == "xl/worksheets/sheet1.xml":
                assert INLINE in data
                data = data.replace(INLINE, b't="s"><v>0</v></c>')
            if name == "[Content_Types].xml":
                data = data.replace(b"</Types>", STRINGS_PART.format(path).encode())
            new.writestr(name, data)
        namespace = b"http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        new.writestr(path, b'<sst xmlns="' + namespace + b'"><si><t>One</t></si>' + extra + b"</sst>")
    return result.getvalue()


def test_same_result_as_without_isolation():
    content = ("sku,name,price\n" + "".join(f"{i},x,{i % 7}\n" for i in range(2500))).encode()
    assert list(parse_isolated(content, 5000)) == list(parse(content, 5000))


def test_file_error_keeps_its_text():
    with pytest.raises(FileError, match="Не найдены колонки"):
        list(parse_isolated(b"a,b\n1,2\n", 100))


def test_reader_can_stop_early():
    rows = parse_isolated(b"sku,name,price\n" + b"".join(b"%d,x,1\n" % i for i in range(100_000)), 100_000)
    assert next(rows).row.sku == "0"
    rows.close()


def test_slow_file_is_rejected():
    with pytest.raises(FileError, match="времени"):
        list(parse_isolated(b"sku,name,price\nA,x,1\n", 100, time_limit=0.001))


def test_time_limit_covers_the_whole_file(monkeypatch):
    class Slow:
        """Каждая порция приходит вовремя, но вместе они дольше предела."""

        def poll(self, timeout):
            time.sleep(min(timeout, 0.03))
            return timeout > 0.03

        def recv(self):
            return "rows", ["строка"]

        def close(self):
            pass

    context = multiprocessing.get_context("spawn")
    monkeypatch.setattr(type(context), "Pipe", lambda self, duplex: (Slow(), context_pipe(duplex)[1]))
    with pytest.raises(FileError, match="времени"):
        list(parse_isolated(b"sku,name,price\nA,x,1\n", 100, time_limit=0.2))


@pytest.mark.parametrize("path", PATHS)
def test_ordinary_file_fits_the_limit(path):
    rows = list(parse_isolated(with_strings(path, b"<si><t>a</t></si>"), 100, LIMIT))
    assert [(p.row.sku, p.row.name) for p in rows] == [("A", "One")]


@linux_only
@pytest.mark.parametrize("path", PATHS)
def test_too_many_shared_strings_run_out_of_memory(path):
    file = with_strings(path, b"<si><t>a</t></si>" * 9_000_000)
    with pytest.raises(FileError, match=r"памяти|повреждён"):
        list(parse_isolated(file, 100, LIMIT, time_limit=40))


@linux_only
def test_huge_attributes_are_rejected():
    # Когда память кончается полностью, Python может зависнуть в обработчике исключения: тогда спасает предел времени.
    attributes = b" ".join(b'a%d="1"' % i for i in range(4_000_000))
    with pytest.raises(FileError, match=r"памяти|повреждён|времени"):
        list(parse_isolated(with_strings(PATHS[0], b"<x " + attributes + b"/>"), 100, LIMIT, time_limit=20))
