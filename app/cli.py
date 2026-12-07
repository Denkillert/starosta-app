from __future__ import annotations

import argparse
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime
from datetime import time as dt_time
from pathlib import Path

from sqlalchemy import delete, select, update

from .config import detect_lan_ip, settings
from .db import SessionLocal, init_db
from .models import (
    Attendance,
    AuditLog,
    Document,
    Group,
    GroupSubjectSetting,
    GroupTeacherSetting,
    LessonOccurrence,
    Membership,
    ScheduleSnapshot,
    User,
    document_students,
)
from .services import audit as audit_service
from .services import group_db as group_db_service
from .services import schedule as schedule_service
from .services import schedule_sync, scheduler
from .services import storage as storage_service
from .services.demo import seed_demo
from .services.groups import GroupError, create_group, ensure_user


def _dev_user(db):
    user = ensure_user(
        db,
        telegram_id=settings.dev_telegram_id,
        full_name=settings.dev_user_name,
    )
    db.commit()
    return user


def cmd_init_db(_args: argparse.Namespace) -> int:
    init_db()
    print(f"База готова: {settings.database_url}")
    return 0


def local_ip() -> str:
    """Локальный IP в домашней/учебной сети (без реального подключения)."""
    return detect_lan_ip()


def _health_ok(port: int) -> bool:
    """Проверяет, отвечает ли на порту именно это приложение."""
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/health", timeout=1.5
        ) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _port_busy(host: str, port: int) -> bool:
    probe_host = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((probe_host, port)) == 0


def _report_busy(host: str, port: int) -> int:
    ip = local_ip()
    if _health_ok(port):
        print(f"Сервер уже запущен на порту {port}.", flush=True)
        print(f"  На этом компьютере:  http://127.0.0.1:{port}", flush=True)
        if host in ("0.0.0.0", "::"):
            print(f"  В локальной сети:    http://{ip}:{port}", flush=True)
        print(
            "  Второй экземпляр не нужен — просто откройте адрес в браузере.",
            flush=True,
        )
        print(
            "  Остановить работающий сервер: "
            r".\.venv\Scripts\python.exe -m app.cli stop",
            flush=True,
        )
        return 0

    print(f"Порт {port} занят другой программой.", file=sys.stderr)
    print(
        f"  Освободите порт или запустите на другом: "
        f"python -m app.cli serve --port {port + 1}",
        file=sys.stderr,
    )
    return 1


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    host = args.host or settings.host
    port = args.port or settings.port
    ip = local_ip()

    if _port_busy(host, port):
        return _report_busy(host, port)

    print("Староста — веб-сервер", flush=True)
    print(f"  На этом компьютере:  http://127.0.0.1:{port}", flush=True)
    if host in ("0.0.0.0", "::"):
        print(f"  В локальной сети:    http://{ip}:{port}", flush=True)
        print(
            "  С телефона откройте второй адрес (телефон в той же Wi-Fi).",
            flush=True,
        )
        print(
            "  Если не открывается — разрешите порт в брандмауэре Windows "
            f"(от имени администратора):\n"
            f'    New-NetFirewallRule -DisplayName "Starosta {port}" '
            f"-Direction Inbound -LocalPort {port} -Protocol TCP -Action Allow",
            flush=True,
        )
    print("  Остановить: Ctrl+C", flush=True)
    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        reload=args.reload,
    )
    return 0


def _listening_pids(port: int) -> list[int]:
    pids: set[int] = set()
    try:
        if sys.platform == "win32":
            result = subprocess.run(
                ["netstat", "-ano", "-p", "tcp"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            for line in result.stdout.splitlines():
                parts = line.split()
                if len(parts) < 5 or parts[0].upper() != "TCP":
                    continue
                if parts[3].upper() != "LISTENING":
                    continue
                if parts[1].rsplit(":", 1)[-1] != str(port):
                    continue
                if parts[4].isdigit():
                    pids.add(int(parts[4]))
        else:
            result = subprocess.run(
                ["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            for value in result.stdout.split():
                if value.isdigit():
                    pids.add(int(value))
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted(pids)


def _is_python_process(pid: int) -> bool:
    try:
        if sys.platform == "win32":
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            return "python" in result.stdout.lower()
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return "python" in result.stdout.lower()
    except (OSError, subprocess.SubprocessError):
        return False


def cmd_stop(args: argparse.Namespace) -> int:
    port = args.port or settings.port
    pids = _listening_pids(port)
    if not pids:
        print(f"На порту {port} никто не слушает — сервер уже остановлен.")
        return 0

    stopped: list[int] = []
    for pid in pids:
        if not _is_python_process(pid):
            print(
                f"PID {pid} на порту {port} — не Python-процесс, пропускаю.",
                file=sys.stderr,
            )
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            stopped.append(pid)
        except OSError as exc:
            print(f"Не удалось остановить PID {pid}: {exc}", file=sys.stderr)

    for _ in range(20):
        if not _port_busy("127.0.0.1", port):
            break
        time.sleep(0.25)

    if not stopped:
        print(f"Не удалось освободить порт {port}.", file=sys.stderr)
        return 1
    print(
        f"Остановлено: {', '.join(str(pid) for pid in stopped)}. "
        f"Порт {port} свободен."
    )
    return 0


def cmd_seed(args: argparse.Namespace) -> int:
    init_db()
    with SessionLocal() as db:
        user = _dev_user(db)
        group = seed_demo(
            db,
            user=user,
            term=args.term,
            with_attendance=not args.no_attendance,
        )
        membership = db.scalar(
            select(Membership).where(
                Membership.group_id == group.id, Membership.user_id == user.id
            )
        )
        occurrences = db.scalar(
            select(LessonOccurrence.id)
            .where(LessonOccurrence.group_id == group.id)
            .limit(1)
        )
        print(f"Группа: {group.code} (id={group.id})")
        print(f"Код приглашения: {group.invite_code}")
        print(f"Роль: {membership.role if membership else '—'}")
        print(f"Расписание: {'загружено' if occurrences else 'нет'}")

        if args.live:
            term = args.term
            result = schedule_sync.sync_group(db, group, term, actor=user, force=True)
            print(f"Живая синхронизация: {result.status} — {result.message}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    init_db()
    with SessionLocal() as db:
        group = db.scalar(select(Group).where(Group.code == args.group))
        if group is None:
            print(f"Группа {args.group!r} не найдена. Сначала выполните seed.", file=sys.stderr)
            return 1
        user = _dev_user(db)
        result = schedule_sync.sync_group(
            db, group, args.term, actor=user, force=args.force
        )
        print(f"{result.status}: {result.message}")
        if result.status == "ok":
            print(
                f"строк: {result.lessons}, недель: {result.weeks}, "
                f"создано пар: {result.occurrences_created}, "
                f"отменено: {result.occurrences_cancelled}"
            )
        return 0 if result.status != "error" else 1


def cmd_sync_all(args: argparse.Namespace) -> int:
    init_db()
    with SessionLocal() as db:
        outcomes = scheduler.sync_due_groups(
            db,
            hours=args.hours,
            force=args.force,
            terms=[args.term] if args.term else None,
            delay=args.delay,
        )
    if not outcomes:
        print("Все расписания свежие — обновлять нечего.")
        return 0
    for outcome in outcomes:
        print(
            f"{outcome.code} · семестр {outcome.term}: "
            f"{outcome.status} — {outcome.message}"
        )
    return 0 if all(o.status != "error" for o in outcomes) else 1


def cmd_create_group(args: argparse.Namespace) -> int:
    init_db()
    with SessionLocal() as db:
        user = _dev_user(db)
        try:
            group, _membership = create_group(
                db, user=user, code=args.code, name=args.name
            )
        except GroupError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"Группа {group.code} создана. Код приглашения: {group.invite_code}")
    return 0


def _user_by_telegram(db, telegram_id: int) -> User | None:
    return db.scalar(select(User).where(User.telegram_id == telegram_id))


def cmd_admin_list(_args: argparse.Namespace) -> int:
    init_db()
    with SessionLocal() as db:
        admins = db.scalars(
            select(User).where(User.is_superuser.is_(True)).order_by(User.id)
        ).all()
        if not admins:
            print("Администраторов нет.")
            return 0
        for user in admins:
            source = " .env" if user.telegram_id in settings.admin_ids else ""
            print(
                f"{user.id}\t{user.telegram_id or '—'}\t"
                f"{user.full_name}\t@{user.username or '—'}{source}"
            )
    return 0


def cmd_admin_grant(args: argparse.Namespace) -> int:
    init_db()
    with SessionLocal() as db:
        user = _user_by_telegram(db, args.telegram_id)
        if user is None:
            print(
                "Пользователь ещё не открывал бота. Пусть сначала откроет "
                "приложение, затем повторите.",
                file=sys.stderr,
            )
            return 1
        user.is_superuser = True
        audit_service.log(
            db,
            action="admin.user.grant",
            entity_type="user",
            entity_id=user.id,
            payload={"telegram_id": user.telegram_id, "source": "cli"},
        )
        db.commit()
        print(f"Права администратора выданы: {user.full_name} ({user.telegram_id}).")
    return 0


def cmd_admin_revoke(args: argparse.Namespace) -> int:
    init_db()
    with SessionLocal() as db:
        user = _user_by_telegram(db, args.telegram_id)
        if user is None:
            print("Пользователь не найден.", file=sys.stderr)
            return 1
        if user.telegram_id in settings.admin_ids:
            print(
                "Это постоянный админ из ADMIN_TELEGRAM_IDS. Уберите ID из .env "
                "и перезапустите приложение.",
                file=sys.stderr,
            )
            return 1
        user.is_superuser = False
        audit_service.log(
            db,
            action="admin.user.revoke",
            entity_type="user",
            entity_id=user.id,
            payload={"telegram_id": user.telegram_id, "source": "cli"},
        )
        db.commit()
        print(f"Права администратора сняты: {user.full_name} ({user.telegram_id}).")
    return 0


def cmd_user_list(args: argparse.Namespace) -> int:
    """Список пользователей, чтобы найти нужный Telegram ID."""
    init_db()
    with SessionLocal() as db:
        users = list(db.scalars(select(User).order_by(User.id)).all())
        needle = (getattr(args, "query", "") or "").strip().casefold()
        if needle:
            users = [
                user
                for user in users
                if needle in (user.full_name or "").casefold()
                or needle in (user.username or "").casefold()
                or needle in str(user.telegram_id or "")
            ]
        if not users:
            print("Пользователи не найдены.")
            return 0
        for user in users:
            groups = ", ".join(
                f"{membership.group.code}:{membership.role}"
                for membership in user.memberships
                if membership.group is not None
            ) or "—"
            print(
                f"{user.id}\t{user.telegram_id or '—'}\t"
                f"{user.full_name}\t@{user.username or '—'}\t{groups}"
            )
    return 0


def cmd_user_delete(args: argparse.Namespace) -> int:
    """Удаляет аккаунт Telegram со всеми членствами и посещаемостью.

    Документы и журнал действий остаются: у них только обнуляются ссылки на
    пользователя. Перед удалением сохраняем .db затронутых групп.
    """
    init_db()
    with SessionLocal() as db:
        user = _user_by_telegram(db, args.telegram_id)
        if user is None:
            print(
                f"Пользователь с Telegram ID {args.telegram_id} не найден.",
                file=sys.stderr,
            )
            return 1
        if user.telegram_id in settings.admin_ids:
            print(
                "Это постоянный админ из ADMIN_TELEGRAM_IDS. Уберите ID из .env "
                "и перезапустите приложение — иначе аккаунт создастся заново.",
                file=sys.stderr,
            )
            return 1

        full_name = user.full_name
        telegram_id = user.telegram_id
        username = user.username
        user_id = user.id

        memberships = [
            membership
            for membership in user.memberships
            if membership.group is not None
        ]
        groups: dict[int, Group] = {}
        for membership in memberships:
            groups.setdefault(membership.group_id, membership.group)
        group_lines = [
            f"{membership.group.code} ({membership.role})"
            for membership in memberships
        ]

        if not args.yes:
            print(
                f"Будет удалён аккаунт: {full_name} (Telegram {telegram_id}).",
                file=sys.stderr,
            )
            if group_lines:
                print("Группы: " + ", ".join(group_lines), file=sys.stderr)
            print(
                "Вместе с аккаунтом удалятся членства и отметки посещаемости. "
                "Документы и журнал останутся без привязки к пользователю.",
                file=sys.stderr,
            )
            print(
                "Повторите с --yes:\n"
                f"  python -m app.cli user delete --telegram-id {telegram_id} --yes",
                file=sys.stderr,
            )
            return 1

        exports: list[str] = []
        if not args.no_export:
            try:
                for group in groups.values():
                    path = group_db_service.export_group(db, group)
                    exports.append(str(path))
                    print(f"Экспорт группы {group.code}: {path}")
            except Exception as exc:  # noqa: BLE001 - показываем причину в консоли
                print(f"Не удалось сохранить экспорт: {exc}", file=sys.stderr)
                return 1

        audit_service.log(
            db,
            action="admin.user.delete",
            entity_type="user",
            entity_id=user_id,
            payload={
                "telegram_id": telegram_id,
                "full_name": full_name,
                "username": username,
                "groups": [group.code for group in groups.values()],
                "exports": exports,
                "source": "cli",
            },
        )
        # TiDB не проверяет внешние ключи: обнуляем ссылки сами, иначе после
        # удаления останутся висячие id в документах и журнале.
        member_ids = [membership.id for membership in memberships]
        if member_ids:
            db.execute(
                document_students.delete().where(
                    document_students.c.membership_id.in_(member_ids)
                )
            )
            db.execute(
                update(Document)
                .where(Document.student_id.in_(member_ids))
                .values(student_id=None)
            )
        db.execute(
            update(Document).where(Document.author_id == user_id).values(author_id=None)
        )
        db.execute(
            update(Attendance)
            .where(Attendance.marked_by_id == user_id)
            .values(marked_by_id=None)
        )
        db.execute(
            update(AuditLog).where(AuditLog.actor_id == user_id).values(actor_id=None)
        )
        db.delete(user)
        db.commit()
        print(f"Аккаунт удалён: {full_name} (Telegram {telegram_id}).")
    return 0


def cmd_delete_group(args: argparse.Namespace) -> int:
    init_db()
    with SessionLocal() as db:
        group = db.scalar(select(Group).where(Group.code == args.code))
        if group is None:
            print(f"Группа {args.code!r} не найдена.", file=sys.stderr)
            return 1
        if not args.yes:
            print(
                "Удаление необратимо. Сначала сделайте экспорт и повторите "
                f"с --yes:\n  python -m app.cli delete-group --code {group.code} --yes",
                file=sys.stderr,
            )
            return 1

        path = group_db_service.export_group(db, group)
        print(f"Экспорт группы: {path}")
        audit_service.log(
            db,
            action="admin.group.delete",
            group_id=group.id,
            entity_type="group",
            entity_id=group.id,
            payload={"code": group.code, "export": str(path)},
        )
        db.commit()
        # У снимков расписания и настроек нет ondelete=CASCADE в отношениях —
        # удаляем явно (на SQLite это требование внешних ключей, на TiDB —
        # иначе останутся висячие строки).
        file_keys = [
            document.file_path for document in group.documents if document.file_path
        ]
        db.execute(
            delete(ScheduleSnapshot).where(ScheduleSnapshot.group_id == group.id)
        )
        db.execute(
            delete(GroupSubjectSetting).where(
                GroupSubjectSetting.group_id == group.id
            )
        )
        db.execute(
            delete(GroupTeacherSetting).where(
                GroupTeacherSetting.group_id == group.id
            )
        )
        db.delete(group)
        for key in file_keys:
            storage_service.remove(db, key)
        db.commit()
        print(f"Группа {args.code} удалена. Экспорт сохранён: {path}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    init_db()
    with SessionLocal() as db:
        group = db.scalar(select(Group).where(Group.code == args.group))
        if group is None:
            print("Группа не найдена", file=sys.stderr)
            return 1
        members = db.scalars(
            select(Membership).where(Membership.group_id == group.id)
        ).all()
        print(f"{group.code} · {group.name} · id={group.id}")
        print(f"Код приглашения: {group.invite_code}")
        print(f"Участников: {len(members)}")
        for term in (1, 2):
            weeks = schedule_service.list_weeks(db, group.id, term)
            snapshot = schedule_service.latest_snapshot(db, group.id, term)
            if snapshot:
                print(
                    f"  семестр {term}: {snapshot.lessons_count} строк, "
                    f"{snapshot.weeks_count} недель, обновлено {snapshot.fetched_at:%d.%m %H:%M}"
                )
            elif weeks:
                print(f"  семестр {term}: {len(weeks)} недель")
    return 0


def _db_url(value: str) -> str:
    """Принимает URL базы или путь к файлу SQLite."""
    if "://" in value:
        return value
    return f"sqlite:///{Path(value).expanduser().resolve().as_posix()}"


def _db_value(value, target_url: str):
    """Готовит значение из курсора к вставке raw-SQL в другую СУБД."""
    if target_url.startswith("sqlite"):
        if isinstance(value, datetime):
            return (value.replace(tzinfo=None) if value.tzinfo else value).isoformat(
                sep=" "
            )
        if isinstance(value, (date, dt_time)):
            return value.isoformat()
        return value
    if isinstance(value, bool):
        return int(value)
    return value


def cmd_db_copy(args: argparse.Namespace) -> int:
    """Копирует все таблицы между SQLite-файлом и базой из DATABASE_URL.

    Нужно для переезда на облачную MySQL/TiDB и для резервных копий в
    обратную сторону. Пишет сырыми INSERT'ами, чтобы JSON и даты не
    перекодировались повторно.
    """
    from sqlalchemy import create_engine, text
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import SQLAlchemyError

    from . import models  # noqa: F401  (регистрирует таблицы в Base.metadata)
    from .db import Base

    if args.source is None and args.target is None:
        print(
            "Укажите --source (откуда) и/или --target (куда).\n"
            "Пример: python -m app.cli db-copy --source data/starosta.db",
            file=sys.stderr,
        )
        return 2

    source_url = _db_url(args.source or settings.database_url)
    target_url = _db_url(args.target or settings.database_url)
    if source_url == target_url:
        print("Источник и приёмник совпадают — копировать некуда.", file=sys.stderr)
        return 2

    def engine_for(url: str):
        kwargs: dict = {"pool_pre_ping": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
        return create_engine(url, **kwargs)

    source = engine_for(source_url)
    target = engine_for(target_url)
    if target_url.startswith("sqlite"):
        Path(target_url[len("sqlite:///") :]).parent.mkdir(parents=True, exist_ok=True)

    def quote(engine, name: str) -> str:
        return engine.dialect.identifier_preparer.quote(name)

    print(f"Источник:  {make_url(source_url).render_as_string(hide_password=True)}")
    print(f"Приёмник: {make_url(target_url).render_as_string(hide_password=True)}")

    try:
        Base.metadata.create_all(target)
        source_tables = set(sa_inspect(source).get_table_names())
        tables = [t for t in Base.metadata.sorted_tables if t.name in source_tables]
        if not tables:
            print("В источнике нет таблиц приложения.", file=sys.stderr)
            return 1

        with target.begin() as dst:
            counts = {
                table.name: dst.execute(
                    text(f"SELECT COUNT(*) FROM {quote(target, table.name)}")
                ).scalar_one()
                for table in tables
            }
        busy = {name: count for name, count in counts.items() if count}
        if busy and not args.force:
            summary = ", ".join(f"{name}={count}" for name, count in sorted(busy.items()))
            print(f"В приёмнике уже есть данные: {summary}", file=sys.stderr)
            print("Повторите с --force, чтобы очистить таблицы.", file=sys.stderr)
            return 1

        if busy:
            with target.begin() as dst:
                for table in reversed(tables):
                    if counts[table.name]:
                        dst.execute(text(f"DELETE FROM {quote(target, table.name)}"))
            print("Таблицы приёмника очищены (--force).")

        inserted: dict[str, int] = {}
        with source.connect() as src, target.begin() as dst:
            for table in tables:
                rows = src.exec_driver_sql(
                    f"SELECT * FROM {quote(source, table.name)}"
                ).mappings().all()
                if not rows:
                    continue
                target_columns = {column.name for column in table.columns}
                columns = [name for name in rows[0] if name in target_columns]
                if not columns:
                    continue
                statement = text(
                    "INSERT INTO "
                    f"{quote(target, table.name)} "
                    f"({', '.join(quote(target, name) for name in columns)}) "
                    f"VALUES ({', '.join(':' + name for name in columns)})"
                )
                payload = [
                    {name: _db_value(row[name], target_url) for name in columns}
                    for row in rows
                ]
                for start in range(0, len(payload), 500):
                    dst.execute(statement, payload[start : start + 500])
                inserted[table.name] = len(payload)
    except SQLAlchemyError as exc:
        print(f"Ошибка базы: {exc}", file=sys.stderr)
        return 1
    finally:
        source.dispose()
        target.dispose()

    total = sum(inserted.values())
    print(f"Скопировано строк: {total}")
    for name, count in inserted.items():
        print(f"  {name}: {count}")

    # Если писали в рабочую базу, доводим схему до актуальной.
    if target_url.rstrip("/") == settings.database_url.rstrip("/"):
        init_db()
        print("Схема обновлена (init-db).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Управление приложением «Староста»",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="запустить веб-сервер для локальной сети")
    p_serve.add_argument("--host", default=None, help="0.0.0.0 или 127.0.0.1")
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--reload", action="store_true", help="автоперезагрузка при разработке")
    p_serve.set_defaults(func=cmd_serve)

    p_stop = sub.add_parser("stop", help="остановить запущенный веб-сервер")
    p_stop.add_argument("--port", type=int, default=None)
    p_stop.set_defaults(func=cmd_stop)

    p_init = sub.add_parser("init-db", help="создать таблицы")
    p_init.set_defaults(func=cmd_init_db)

    p_seed = sub.add_parser("seed", help="загрузить демо-группу 24ИТ-2")
    p_seed.add_argument("--term", type=int, choices=(1, 2), default=1)
    p_seed.add_argument("--no-attendance", action="store_true", help="не генерировать посещаемость")
    p_seed.add_argument("--live", action="store_true", help="после демо обновить расписание с сайта")
    p_seed.set_defaults(func=cmd_seed)

    p_sync = sub.add_parser("sync", help="обновить расписание группы")
    p_sync.add_argument("--group", default="24ИТ-2")
    p_sync.add_argument("--term", type=int, choices=(1, 2), default=1)
    p_sync.add_argument("--force", action="store_true", help="импортировать даже без изменений")
    p_sync.set_defaults(func=cmd_sync)

    p_sync_all = sub.add_parser(
        "sync-all", help="обновить устаревшие расписания всех групп"
    )
    p_sync_all.add_argument("--hours", type=int, default=None, help="порог свежести в часах")
    p_sync_all.add_argument("--force", action="store_true", help="обновить даже свежие")
    p_sync_all.add_argument("--term", type=int, choices=(1, 2), default=None)
    p_sync_all.add_argument(
        "--delay", type=float, default=None, help="пауза между запросами, секунд"
    )
    p_sync_all.set_defaults(func=cmd_sync_all)

    p_group = sub.add_parser("create-group", help="создать пустую группу")
    p_group.add_argument("--code", required=True)
    p_group.add_argument("--name", default=None)
    p_group.set_defaults(func=cmd_create_group)

    p_show = sub.add_parser("show", help="показать состояние группы")
    p_show.add_argument("--group", default="24ИТ-2")
    p_show.set_defaults(func=cmd_show)

    p_admin = sub.add_parser("admin", help="администраторы приложения")
    admin_sub = p_admin.add_subparsers(dest="admin_command", required=True)
    p_admin_list = admin_sub.add_parser("list", help="список администраторов")
    p_admin_list.set_defaults(func=cmd_admin_list)
    p_admin_grant = admin_sub.add_parser("grant", help="выдать права администратора")
    p_admin_grant.add_argument("--telegram-id", type=int, required=True)
    p_admin_grant.set_defaults(func=cmd_admin_grant)
    p_admin_revoke = admin_sub.add_parser("revoke", help="снять права администратора")
    p_admin_revoke.add_argument("--telegram-id", type=int, required=True)
    p_admin_revoke.set_defaults(func=cmd_admin_revoke)

    p_user = sub.add_parser("user", help="пользователи приложения")
    user_sub = p_user.add_subparsers(dest="user_command", required=True)
    p_user_list = user_sub.add_parser("list", help="список пользователей")
    p_user_list.add_argument(
        "--query", default="", help="ФИО, @username или Telegram ID"
    )
    p_user_list.set_defaults(func=cmd_user_list)
    p_user_delete = user_sub.add_parser("delete", help="удалить аккаунт Telegram")
    p_user_delete.add_argument("--telegram-id", type=int, required=True)
    p_user_delete.add_argument(
        "--yes", action="store_true", help="подтвердить удаление"
    )
    p_user_delete.add_argument(
        "--no-export",
        action="store_true",
        help="не сохранять .db групп перед удалением",
    )
    p_user_delete.set_defaults(func=cmd_user_delete)

    p_delete = sub.add_parser(
        "delete-group",
        help="удалить группу навсегда (сначала делает экспорт .db)",
    )
    p_delete.add_argument("--code", required=True)
    p_delete.add_argument("--yes", action="store_true", help="подтвердить удаление")
    p_delete.set_defaults(func=cmd_delete_group)

    p_copy = sub.add_parser(
        "db-copy",
        help="перенести данные между SQLite и базой из DATABASE_URL",
    )
    p_copy.add_argument(
        "--source",
        default=None,
        help="файл SQLite или URL базы; по умолчанию DATABASE_URL",
    )
    p_copy.add_argument(
        "--target",
        default=None,
        help="файл SQLite или URL базы; по умолчанию DATABASE_URL",
    )
    p_copy.add_argument(
        "--force",
        action="store_true",
        help="очистить таблицы приёмника перед копированием",
    )
    p_copy.set_defaults(func=cmd_db_copy)
    return parser


def main(argv: list[str] | None = None) -> int:
    # В консоли Windows кодировка может быть cp1251: необычные символы в ФИО
    # не должны ронять команду. Заменяем их на «?» вместо исключения.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
