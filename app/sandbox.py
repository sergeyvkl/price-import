"""Разбор чужого файла в отдельном процессе с пределом памяти и времени: хитрый файл уронит его, а не воркер."""

import faulthandler
import multiprocessing
import os
import resource
import signal
import sys
import time
import traceback
from collections.abc import Iterator
from itertools import batched
from multiprocessing.connection import Connection

from app.parser import FileError, Parsed, parse

MEMORY_LIMIT = 700 * 1024 * 1024  # вместе с воркером должно помещаться в mem_limit из docker-compose.yml
TIME_LIMIT = 120.0  # секунд ожидания на весь файл, запись в базу не считается; 500 000 строк — около 16 с
BATCH = 1000


def parse_isolated(
    content: bytes, max_rows: int, memory_limit: int = MEMORY_LIMIT, time_limit: float = TIME_LIMIT
) -> Iterator[Parsed]:
    """То же, что parser.parse. FileError — плохой файл, RuntimeError — сбой, который стоит повторить."""
    # spawn, а не fork: в воркере есть потоки и открытое соединение с базой
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_child, args=(sender, content, max_rows, memory_limit), daemon=True)
    try:
        with sender:
            process.start()
        left = time_limit
        while True:
            started = time.monotonic()
            ready = receiver.poll(max(left, 0))
            left -= time.monotonic() - started
            if not ready or left <= 0:
                if process.pid is not None:
                    os.kill(process.pid, signal.SIGUSR1)  # в лог попадёт место, где процесс застрял
                    process.join(5)
                raise FileError("Файл слишком сложный: разбор занял слишком много времени")
            try:
                kind, value = receiver.recv()
            except EOFError:
                process.join()
                raise RuntimeError(f"Процесс разбора упал, код {process.exitcode}") from None
            if kind == "rows":
                yield from value
            elif kind == "done":
                return
            elif kind == "file_error":
                raise FileError(value)
            else:
                raise RuntimeError(f"Сбой разбора:\n{value}")
    finally:
        receiver.close()
        if process.pid is not None:
            process.kill()
            process.join()


def _child(sender: Connection, content: bytes, max_rows: int, memory_limit: int) -> None:
    faulthandler.register(signal.SIGUSR1, chain=True)  # пишет стек и завершает процесс
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C обрабатывает воркер, файл дорабатывается до конца
    if sys.platform == "linux":  # macOS этот предел не поддерживает
        resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))
    try:
        for rows in batched(parse(content, max_rows), BATCH):
            sender.send(("rows", rows))
        result = ("done", "")
    except FileError as e:
        result = ("file_error", str(e))
    except MemoryError:
        result = ("file_error", "Файл слишком сложный: для разбора не хватило памяти")
    except Exception:
        result = ("crash", traceback.format_exc())
    sender.send(result)
