from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Iterable, Iterator, Sequence, TypeVar

T = TypeVar("T")

WINDOWS_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)


def chrome_microseconds_now() -> str:
    delta = datetime.now(timezone.utc) - WINDOWS_EPOCH
    return str(int(delta.total_seconds() * 1_000_000))


def timestamp_slug() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def backup_file(path: Path, backup_dir: Path | None = None) -> Path:
    destination_dir = backup_dir or path.parent
    destination_dir.mkdir(parents=True, exist_ok=True)
    backup_path = destination_dir / f"{path.name}.{timestamp_slug()}.bak"
    shutil.copy2(path, backup_path)
    return backup_path


def connect_database(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    return connection


def copy_sqlite_database(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with connect_database(source) as source_connection:
        with sqlite3.connect(destination) as destination_connection:
            source_connection.backup(destination_connection)


def remove_sqlite_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()


def chunked(items: Sequence[T] | Iterable[T], size: int) -> Iterator[list[T]]:
    iterator = iter(items)
    while True:
        chunk = list(islice(iterator, size))
        if not chunk:
            return
        yield chunk
