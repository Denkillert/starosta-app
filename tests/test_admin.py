"""Админ-панель: доступ, группы, старосты, архив, журнал и экспорт."""

from __future__ import annotations

import sqlite3
from datetime import date

import pytest
from sqlalchemy import select

from app.config import settings
from app.constants import DocType, MemberStatus, Role
from app.models import AuditLog, Group, Membership, User
from app.services import documents as documents_service
from app.services import group_db as group_db_service
from app.services import groups as groups_service
from app.services.groups import ensure_user, join_by_invite


@pytest.fixture()
def admin_client(client, seeded, session_factory):
    """Тот же dev-пользователь, но с флагом администратора."""
    with session_factory() as db:
        user = db.get(User, seeded["user_id"])
        user.is_superuser = True
        db.commit()
    return client


def test_admin_requires_superuser(client, seeded):
    response = client.get("/admin")
    assert response.status_code == 403
    assert "Доступ только администратору" in response.text


def test_admin_dashboard_renders(admin_client):
    response = admin_client.get("/admin")
    assert response.status_code == 200, response.text
    assert "Админ-панель" in response.text
    assert "24ИТ-2" in response.text


def test_admin_pages_render(admin_client, seeded, session_factory):
    group_id = seeded["group_id"]
    with session_factory() as db:
        group = db.get(Group, group_id)
        documents_service.create_document(
            db,
            group=group,
            author=None,
            type_=DocType.STATEMENT,
            title="Заявление на освобождение",
            student_ids=[seeded["members"][0]],
            issued_at=date(2026, 12, 1),
        )
    for path in (
        "/admin/groups",
        f"/admin/groups/{group_id}",
        "/admin/groups/new",
        "/admin/users",
        f"/admin/users/{seeded['user_id']}",
        "/admin/audit",
        "/admin/system",
    ):
        response = admin_client.get(path)
        assert response.status_code == 200, (path, response.text[:400])


def test_admin_creates_group_with_head_invite(admin_client, session_factory):
    response = admin_client.post(
        "/admin/groups/new",
        data={
            "code": "25ИТ-1",
            "name": "25ИТ-1 (админ)",
            "university": "ПолесГУ",
            "current_term": "1",
            "head_telegram_id": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert "/admin/groups/" in response.headers["location"]

    with session_factory() as db:
        group = db.scalar(select(Group).where(Group.code == "25ИТ-1"))
        assert group is not None
        assert group.head_invite_code
        code = group.head_invite_code

        student = ensure_user(db, telegram_id=200000002, full_name="Новый Староста")
        db.commit()
        joined, membership = join_by_invite(db, user=student, invite_code=code)
        assert joined.id == group.id
        assert membership.role == Role.HEAD
        assert membership.status == MemberStatus.ACTIVE
        db.refresh(group)
        assert group.head_invite_code is None

        # Код одноразовый: повторный вход по нему уже не сработает.
        with pytest.raises(groups_service.GroupError):
            join_by_invite(db, user=student, invite_code=code)

        audited = db.scalar(
            select(AuditLog).where(AuditLog.action == "admin.group.create")
        )
        assert audited is not None


def test_regular_invite_creates_student(seeded, session_factory):
    with session_factory() as db:
        student = ensure_user(db, telegram_id=200000010, full_name="Обычный Студент")
        db.commit()
        group, membership = join_by_invite(
            db, user=student, invite_code=seeded["invite_code"]
        )
    assert group.id == seeded["group_id"]
    assert membership.role == Role.STUDENT
    assert membership.needs_review is True


def test_non_admin_cannot_create_group(client, seeded, session_factory):
    response = client.post(
        "/actions/groups/create",
        data={"code": "99ИТ-9", "name": "Нельзя"},
    )
    assert response.status_code == 403
    with session_factory() as db:
        assert db.scalar(select(Group).where(Group.code == "99ИТ-9")) is None


def test_onboarding_has_no_create_group_form(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Присоединиться" in response.text
    assert "Создать группу" not in response.text


def test_admin_assigns_head_by_telegram(admin_client, seeded, session_factory):
    with session_factory() as db:
        target = ensure_user(db, telegram_id=200000003, full_name="Назначенный Староста")
        db.commit()
        target_id = target.id

    response = admin_client.post(
        f"/admin/groups/{seeded['group_id']}/assign-head",
        data={"telegram_id": "200000003"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text

    with session_factory() as db:
        head = db.scalar(
            select(Membership).where(
                Membership.group_id == seeded["group_id"],
                Membership.user_id == target_id,
            )
        )
        assert head is not None
        assert head.role == Role.HEAD
        old_head = db.scalar(
            select(Membership).where(
                Membership.group_id == seeded["group_id"],
                Membership.user_id == seeded["user_id"],
            )
        )
        assert old_head.role == Role.STUDENT


def test_admin_archive_hides_group_from_members(admin_client, seeded, session_factory):
    group_id = seeded["group_id"]
    response = admin_client.post(
        f"/admin/groups/{group_id}/archive", follow_redirects=False
    )
    assert response.status_code == 303, response.text

    with session_factory() as db:
        group = db.get(Group, group_id)
        assert group.is_archived is True
        assert groups_service.memberships_for_user(db, seeded["user_id"]) == []
        assert (
            groups_service.membership_for_telegram(
                db, settings.dev_telegram_id, group_id=group_id
            )
            is None
        )

    response = admin_client.get("/admin/groups?show=archived")
    assert response.status_code == 200
    assert "24ИТ-2" in response.text

    response = admin_client.post(
        f"/admin/groups/{group_id}/unarchive", follow_redirects=False
    )
    assert response.status_code == 303
    with session_factory() as db:
        assert db.get(Group, group_id).is_archived is False


def test_admin_grant_and_revoke(admin_client, session_factory):
    with session_factory() as db:
        user = ensure_user(db, telegram_id=200000004, full_name="Будущий Админ")
        db.commit()
        user_id = user.id

    response = admin_client.post(
        f"/admin/users/{user_id}/grant", follow_redirects=False
    )
    assert response.status_code == 303
    with session_factory() as db:
        assert db.get(User, user_id).is_superuser is True

    response = admin_client.post(
        f"/admin/users/{user_id}/revoke", follow_redirects=False
    )
    assert response.status_code == 303
    with session_factory() as db:
        assert db.get(User, user_id).is_superuser is False


def test_env_admin_cannot_be_revoked(admin_client, seeded, session_factory):
    env_id = next(iter(settings.admin_ids), None)
    if env_id is None:
        pytest.skip("ADMIN_TELEGRAM_IDS не задан")
    with session_factory() as db:
        user = ensure_user(db, telegram_id=env_id, full_name="Постоянный Админ")
        db.commit()
        user_id = user.id
        assert user.is_superuser is True

    response = admin_client.post(
        f"/admin/users/{user_id}/revoke", follow_redirects=False
    )
    assert response.status_code == 303
    assert "err=" in response.headers["location"]
    with session_factory() as db:
        assert db.get(User, user_id).is_superuser is True


def test_admin_audit_page_and_csv(admin_client, seeded):
    response = admin_client.get("/admin/audit")
    assert response.status_code == 200
    assert "Журнал действий" in response.text

    response = admin_client.get("/admin/audit.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "Дата;Действие" in response.text


def test_group_export_zeroes_superuser(admin_client, seeded, session_factory, tmp_path, monkeypatch):
    monkeypatch.setattr(group_db_service, "EXPORT_DIR", tmp_path)

    with session_factory() as db:
        group = db.get(Group, seeded["group_id"])
        path = group_db_service.export_group(db, group)

    with sqlite3.connect(path) as conn:
        rows = conn.execute("SELECT is_superuser FROM users").fetchall()
    assert rows, "в экспорте должны быть пользователи группы"
    assert all(row[0] == 0 for row in rows)


def test_create_group_as_admin_requires_unique_code(admin_client, seeded, session_factory):
    with session_factory() as db:
        admin = db.get(User, seeded["user_id"])
        with pytest.raises(groups_service.GroupError):
            groups_service.create_group_as_admin(db, actor=admin, code="24ИТ-2")
