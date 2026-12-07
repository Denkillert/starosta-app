from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import settings

connect_args: dict = {}
engine_kwargs: dict = {"pool_pre_ping": True, "future": True}

if settings.database_url.startswith("sqlite"):
    connect_args = {"check_same_thread": False}
else:
    # TiDB Cloud обрывает соединения старше 30 минут (рекомендуют 5 минут),
    # поэтому пересоздаём их заранее, а не после ошибки.
    engine_kwargs["pool_recycle"] = 300

engine = create_engine(settings.database_url, connect_args=connect_args, **engine_kwargs)

if settings.database_url.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def _sqlite_fk(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Простые добавления колонок для уже существующих баз: Alembic в проекте нет,
# а `create_all` не меняет готовые таблицы. Для новых баз этот шаг пустой.
_COMPAT_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "memberships": (
        ("funding", "VARCHAR(16) NOT NULL DEFAULT 'budget'"),
        ("subgroup", "INTEGER NULL"),
        ("needs_review", "BOOLEAN NOT NULL DEFAULT 0"),
    ),
    "documents": (
        ("valid_from_time", "TIME NULL"),
        ("valid_to_time", "TIME NULL"),
    ),
    "attendance": (("previous_status", "VARCHAR(16) NULL"),),
    "lesson_occurrences": (
        ("moved_from_date", "DATE NULL"),
        ("start_time_override", "TIME NULL"),
        ("end_time_override", "TIME NULL"),
    ),
    "groups": (
        ("head_invite_code", "VARCHAR(16) NULL"),
        ("is_archived", "BOOLEAN NOT NULL DEFAULT 0"),
    ),
}


def _quote(name: str) -> str:
    """Кавычки под текущую СУБД: ``groups`` — зарезервированное слово MySQL."""
    return engine.dialect.identifier_preparer.quote(name)


def _add_missing_columns() -> None:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    with engine.begin() as connection:
        for table, columns in _COMPAT_COLUMNS.items():
            if table not in tables:
                continue
            existing = {column["name"] for column in inspector.get_columns(table)}
            for name, ddl in columns:
                if name not in existing:
                    connection.execute(
                        text(
                            f"ALTER TABLE {_quote(table)} "
                            f"ADD COLUMN {_quote(name)} {ddl}"
                        )
                    )


def _create_indexes() -> None:
    """Индексы, которые нельзя выразить через ADD COLUMN.

    SQLite не умеет ``ADD COLUMN UNIQUE``, поэтому одноразовый код старосты
    получает частичный уникальный индекс: NULL-значения не конфликтуют.
    MySQL/TiDB допускают несколько NULL в UNIQUE-индексе, поэтому там тот же
    индекс создаётся без ``WHERE``.
    """
    inspector = inspect(engine)
    if "groups" not in set(inspector.get_table_names()):
        return
    existing = {index["name"] for index in inspector.get_indexes("groups")}
    if "ux_groups_head_invite_code" in existing:
        return
    if settings.database_url.startswith("sqlite"):
        ddl = (
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_groups_head_invite_code "
            f"ON {_quote('groups')}({_quote('head_invite_code')}) "
            "WHERE head_invite_code IS NOT NULL"
        )
    else:
        ddl = (
            "CREATE UNIQUE INDEX ux_groups_head_invite_code "
            f"ON {_quote('groups')} ({_quote('head_invite_code')})"
        )
    with engine.begin() as connection:
        connection.execute(text(ddl))


def sync_env_admins() -> None:
    """Выставляет is_superuser пользователям из ADMIN_TELEGRAM_IDS.

    Панель не может снять такого админа: источник правды — .env. Если человек
    ещё не открывал бота, флаг выставится при первом входе в ensure_user.
    """
    from .models import User

    ids = settings.admin_ids
    if not ids:
        return
    with SessionLocal() as db:
        users = db.scalars(select(User).where(User.telegram_id.in_(ids))).all()
        changed = False
        for user in users:
            if not user.is_superuser:
                user.is_superuser = True
                changed = True
        if changed:
            db.commit()


def _migrate_document_types() -> None:
    """Убирает устаревший тип «разрешение»: остаются заявление, распоряжение, справка."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE documents SET type = 'certificate', title = 'Справка' "
                "WHERE type = 'permission'"
            )
        )


def _migrate_statements_as_facts() -> None:
    """Заявление — сразу действующий факт, а не заявка на одобрение.

    Раньше заявление создавалось со статусом «на рассмотрении» и не ставило
    «У». Теперь у него есть период действия (по умолчанию — дата заявления),
    и оно действует сразу. Отозванные и архивные заявления не воскрешаем.
    """
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE documents SET "
                "valid_from = COALESCE(valid_from, issued_at, CURRENT_DATE), "
                "valid_to = COALESCE(valid_to, valid_from, issued_at, CURRENT_DATE) "
                "WHERE type = 'statement'"
            )
        )
        connection.execute(
            text(
                "UPDATE documents SET status = 'active' "
                "WHERE type = 'statement' "
                "AND status IN ('draft', 'pending', 'approved', 'rejected')"
            )
        )


def _apply_active_statements() -> None:
    """Пересчитывает «У» для действующих заявлений после миграции.

    Идемпотентно: снимает отметки, поставленные этим заявлением, и ставит их
    заново на пары его периода. Нужно, чтобы старые заявления, созданные до
    изменения, начали работать без ручного редактирования.
    """
    from .constants import DocStatus, DocType
    from .models import Document
    from .services.attendance import apply_document, revert_document

    with SessionLocal() as db:
        statements = db.scalars(
            select(Document).where(
                Document.type == DocType.STATEMENT,
                Document.status == DocStatus.ACTIVE,
            )
        ).all()
        for document in statements:
            revert_document(db, document)
            apply_document(db, document)
        if statements:
            db.commit()


def init_db() -> None:
    from . import models  # noqa: F401

    Base.metadata.create_all(engine)
    _add_missing_columns()
    _create_indexes()
    _migrate_document_types()
    _migrate_statements_as_facts()
    _apply_active_statements()
    sync_env_admins()
