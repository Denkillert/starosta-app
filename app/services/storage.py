"""Хранение приложенных файлов: локальный диск или таблица в базе.

Локально (и на VPS) файлы лежат в ``UPLOAD_DIR``. На хостинге с эфемерным
диском (Render, Fly без volume) включается ``STORAGE_BACKEND=db`` — тогда
байты уходят в таблицу ``stored_files`` и переживают перезапуск.

Функции принимают сессию: так тесты работают с временной базой, а запись
файла попадает в ту же транзакцию, что и привязка файла к документу.

Файл в базе режется на части по ``CHUNK``: TiDB держит в одной строке не
больше 6 МБ, а загружать разрешено до ``MAX_UPLOAD_MB``.
"""

from __future__ import annotations

import mimetypes
from pathlib import Path
from urllib.parse import quote

from fastapi.responses import Response
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import StoredFile

CHUNK = 1024 * 1024


def _in_db() -> bool:
    return (settings.storage_backend or "fs").strip().lower() == "db"


def _path(key: str) -> Path:
    return settings.upload_dir / key


def put(db: Session, key: str, data: bytes) -> None:
    """Сохраняет файл под именем ``key`` (в байтах, без commit)."""
    if not _in_db():
        settings.upload_dir.mkdir(parents=True, exist_ok=True)
        _path(key).write_bytes(data)
        return
    remove(db, key)
    for part, start in enumerate(range(0, len(data), CHUNK)):
        db.add(StoredFile(key=key, part=part, data=data[start : start + CHUNK]))
    if not data:
        db.add(StoredFile(key=key, part=0, data=b""))
    # Части уходят отдельными INSERT'ами до общего commit: у TiDB каждая
    # строка меньше лимита, а транзакция остаётся атомарной.
    db.flush()


def read(db: Session, key: str) -> bytes | None:
    if not _in_db():
        try:
            return _path(key).read_bytes()
        except OSError:
            return None
    rows = db.scalars(
        select(StoredFile).where(StoredFile.key == key).order_by(StoredFile.part)
    ).all()
    if not rows:
        return None
    return b"".join(bytes(row.data) for row in rows)


def remove(db: Session, key: str | None) -> None:
    """Удаляет файл (в базе — без commit, его сделает вызывающий код)."""
    if not key:
        return
    if _in_db():
        db.execute(delete(StoredFile).where(StoredFile.key == key))
        return
    try:
        _path(key).unlink(missing_ok=True)
    except OSError:
        pass


def response(data: bytes, filename: str) -> Response:
    """Отдаёт файл вложением с корректным именем (в том числе кириллицей)."""
    media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    disposition = f"attachment; filename*=UTF-8''{quote(filename)}"
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": disposition},
    )
