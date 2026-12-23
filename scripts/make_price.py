"""Генератор демо-прайса: python -m scripts.make_price price.xlsx --rows 1000 [--next]

--next — «следующая неделя»: часть цен другая, есть новые товары. --errors добавляет строки с типичными ошибками.
"""

import argparse
import csv
import random
from pathlib import Path

from openpyxl import Workbook

# fmt: off
KINDS = [("Дрель ударная", 4200), ("Шуруповёрт", 5600), ("Лобзик", 3900), ("Болгарка", 4700), ("Перфоратор", 8900),
         ("Рулетка 5 м", 390), ("Уровень 60 см", 850), ("Набор бит", 640), ("Молоток", 720), ("Рубанок", 6100)]
BRANDS = ["Кедр", "Вектор", "Мастер", "Север", "Опора"]
BROKEN = [["", "Отвёртка без артикула", "310", 12], ["TL-90001", "Стамеска 20 мм", "по запросу", 4],
          ["TL-90002", "Кусачки", "1,299", 7], ["TL-90003", "Ножовка", "560", "много"],
          ["TL-00002", "Повтор артикула", "990", 1]]
# fmt: on


def rows(count: int, following: bool, errors: bool) -> list[list[object]]:
    rnd = random.Random(7)
    result: list[list[object]] = []
    for i in range(1, count + 1):
        kind, base = KINDS[i % len(KINDS)]
        price = round(base * rnd.uniform(0.8, 1.6), -1)
        stock, change, factor = rnd.randint(0, 80), rnd.random(), rnd.uniform(0.9, 1.15)
        if following and change < 0.2:
            price = round(price * factor, -1)
        result.append(
            [
                f"TL-{i:05}",
                f"{kind} «{BRANDS[i % 7 % 5]}» {100 + i % 900}",
                f"{price:.2f}".replace(".", ","),
                stock,
            ]
        )
    if errors:
        for index, broken in enumerate(BROKEN):
            result.insert(12 + index * 9, broken)
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("--rows", type=int, default=1000)
    parser.add_argument("--next", action="store_true")
    parser.add_argument("--errors", action="store_true")
    args = parser.parse_args()

    table = [["Артикул", "Наименование", "Цена, руб.", "Остаток"], *rows(args.rows, args.next, args.errors)]
    if args.path.suffix == ".xlsx":
        book = Workbook(write_only=True)
        sheet = book.create_sheet("Прайс")
        for row in table:
            sheet.append(row)
        book.save(args.path)
    else:
        with args.path.open("w", encoding="cp1251", newline="") as file:
            csv.writer(file, delimiter=";").writerows(table)


if __name__ == "__main__":
    main()
