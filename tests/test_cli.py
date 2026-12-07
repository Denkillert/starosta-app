from __future__ import annotations

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import cli
from app.db import Base
from app.models import AuditLog, Group, Membership, User
from app.services.groups import create_group, ensure_user


def test_stop_command_is_available():
    args = cli.build_parser().parse_args(["stop"])
    assert args.func is cli.cmd_stop
    assert args.port is None


def test_user_delete_command_is_available():
    args = cli.build_parser().parse_args(
        ["user", "delete", "--telegram-id", "123", "--yes"]
    )
    assert args.func is cli.cmd_user_delete
    assert args.telegram_id == 123
    assert args.yes is True


def _cli_db(monkeypatch, session_factory):
    monkeypatch.setattr(cli, "init_db", lambda: None)
    monkeypatch.setattr(cli, "SessionLocal", session_factory)


def _delete_args(telegram_id: int, *, yes: bool, no_export: bool = True):
    class Args:
        pass

    args = Args()
    args.telegram_id = telegram_id
    args.yes = yes
    args.no_export = no_export
    return args


def test_user_delete_requires_confirmation(
    monkeypatch, session_factory, capsys
):
    _cli_db(monkeypatch, session_factory)
    with session_factory() as db:
        user = ensure_user(db, telegram_id=300000001, full_name="Удаляемый")
        db.commit()
        user_id = user.id

    assert cli.cmd_user_delete(_delete_args(300000001, yes=False)) == 1
    output = capsys.readouterr().err
    assert "Повторите с --yes" in output

    with session_factory() as db:
        assert db.get(User, user_id) is not None


def test_user_delete_removes_account_memberships_and_exports(
    monkeypatch, session_factory, tmp_path, capsys
):
    _cli_db(monkeypatch, session_factory)
    monkeypatch.setattr(cli.group_db_service, "EXPORT_DIR", tmp_path)

    with session_factory() as db:
        user = ensure_user(db, telegram_id=300000002, full_name="Удаляемый Студент")
        db.commit()
        group, _membership = create_group(db, user=user, code="99ИТ-1")
        db.commit()
        user_id = user.id
        group_id = group.id

    assert (
        cli.cmd_user_delete(
            _delete_args(300000002, yes=True, no_export=False)
        )
        == 0
    )

    with session_factory() as db:
        assert db.get(User, user_id) is None
        assert db.get(Group, group_id) is not None
        assert (
            db.scalar(
                select(Membership).where(Membership.group_id == group_id)
            )
            is None
        )
        audited = db.scalar(
            select(AuditLog).where(AuditLog.action == "admin.user.delete")
        )
        assert audited is not None
        assert audited.entity_id == user_id

    assert list(tmp_path.glob("*.db"))


def test_user_delete_refuses_env_admin(monkeypatch, session_factory, capsys):
    _cli_db(monkeypatch, session_factory)
    with session_factory() as db:
        user = ensure_user(
            db, telegram_id=1376977967, full_name="Постоянный Админ"
        )
        db.commit()
        user_id = user.id

    class StubSettings:
        admin_ids = {1376977967}

    monkeypatch.setattr(cli, "settings", StubSettings())
    assert cli.cmd_user_delete(_delete_args(1376977967, yes=True)) == 1
    assert "ADMIN_TELEGRAM_IDS" in capsys.readouterr().err

    with session_factory() as db:
        assert db.get(User, user_id) is not None


def test_serve_on_busy_port_reports_already_running(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_port_busy", lambda host, port: True)
    monkeypatch.setattr(cli, "_health_ok", lambda port: True)
    monkeypatch.setattr(cli, "local_ip", lambda: "192.168.0.10")

    class Args:
        host = "0.0.0.0"
        port = 8000
        reload = False

    assert cli.cmd_serve(Args()) == 0
    output = capsys.readouterr().out
    assert "уже запущен" in output
    assert "http://192.168.0.10:8000" in output
    assert "app.cli stop" in output


def test_db_copy_copies_sqlite_to_sqlite(tmp_path):
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"

    source_engine = create_engine(f"sqlite:///{source.as_posix()}")
    Base.metadata.create_all(source_engine)
    with Session(source_engine) as db:
        user = ensure_user(db, telegram_id=400000001, full_name="Переносимый")
        db.commit()
        group, _membership = create_group(db, user=user, code="98ИТ-1")
        db.commit()
        group_id = group.id
    source_engine.dispose()

    args = type(
        "Args",
        (),
        {"source": str(source), "target": str(target), "force": False},
    )()

    assert cli.cmd_db_copy(args) == 0

    target_engine = create_engine(f"sqlite:///{target.as_posix()}")
    with Session(target_engine) as db:
        copied = db.get(Group, group_id)
        assert copied is not None
        assert copied.code == "98ИТ-1"
        assert db.scalar(select(User.full_name).where(User.telegram_id == 400000001))
    target_engine.dispose()

