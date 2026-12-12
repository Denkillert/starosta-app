from __future__ import annotations

from sqlalchemy import func, select

from app.config import settings
from app.models import Document, StoredFile
from app.services import documents as documents_service
from app.services import storage


def test_fs_backend_writes_and_removes(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_backend", "fs")
    monkeypatch.setattr(settings, "upload_dir", tmp_path)

    storage.put(None, "abc.pdf", b"%PDF-1.4")
    assert (tmp_path / "abc.pdf").read_bytes() == b"%PDF-1.4"
    assert storage.read(None, "abc.pdf") == b"%PDF-1.4"

    storage.remove(None, "abc.pdf")
    assert not (tmp_path / "abc.pdf").exists()
    assert storage.read(None, "abc.pdf") is None


def test_db_backend_splits_large_file_into_chunks(db, monkeypatch):
    monkeypatch.setattr(settings, "storage_backend", "db")
    data = b"x" * (storage.CHUNK * 2 + 7)

    storage.put(db, "big.bin", data)

    parts = db.scalars(
        select(StoredFile.part)
        .where(StoredFile.key == "big.bin")
        .order_by(StoredFile.part)
    ).all()
    assert parts == [0, 1, 2]
    assert storage.read(db, "big.bin") == data


def test_db_backend_handles_empty_file_and_missing_key(db, monkeypatch):
    monkeypatch.setattr(settings, "storage_backend", "db")

    storage.put(db, "empty.txt", b"")
    assert storage.read(db, "empty.txt") == b""
    assert storage.read(db, "missing.txt") is None

    storage.remove(db, "empty.txt")
    assert storage.read(db, "empty.txt") is None


def test_db_backend_replaces_file_on_same_key(db, monkeypatch):
    monkeypatch.setattr(settings, "storage_backend", "db")

    storage.put(db, "doc.pdf", b"old")
    storage.put(db, "doc.pdf", b"new contents")

    assert storage.read(db, "doc.pdf") == b"new contents"
    assert (
        db.scalar(
            select(func.count())
            .select_from(StoredFile)
            .where(StoredFile.key == "doc.pdf")
        )
        == 1
    )


def test_document_service_uses_db_storage(db, monkeypatch):
    monkeypatch.setattr(settings, "storage_backend", "db")

    key = documents_service.save_bytes(db, b"%PDF-1.4 test", "Справка.pdf")
    document = Document(file_path=key, file_name="Справка.pdf")

    assert documents_service.read_file(db, document) == b"%PDF-1.4 test"

    response = documents_service.file_response(document, b"%PDF-1.4 test")
    assert response.media_type == "application/pdf"
    assert response.headers["content-disposition"].startswith(
        "attachment; filename*=UTF-8''"
    )

    documents_service._remove_file(db, key)
    assert documents_service.read_file(db, document) is None


def test_unknown_extension_is_rejected(db, monkeypatch):
    monkeypatch.setattr(settings, "storage_backend", "db")

    try:
        documents_service.save_bytes(db, b"payload", "virus.exe")
    except documents_service.DocumentError as exc:
        assert "PDF" in str(exc)
    else:  # pragma: no cover - защита от регрессии
        raise AssertionError("ожидалась ошибка для .exe")
