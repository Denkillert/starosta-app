"""Выборки и действия админ-панели.

Здесь нет HTML: только данные, которые удобно отдать шаблонам, и операции,
которые меняют состояние. Все изменения пишутся в ``audit_log``.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import BASE_DIR, settings
from ..constants import AttendanceStatus, DocStatus, MemberStatus, Role
from ..models import (
    Attendance,
    AuditLog,
    Document,
    Group,
    Lesson,
    LessonOccurrence,
    Membership,
    ScheduleSnapshot,
    User,
)
from ..utils import TZ, today_local
from . import audit as audit_service
from . import documents as documents_service
from . import groups as groups_service
from . import schedule_sync, scheduler

ACTION_LABELS = {
    "attendance.batch": "Посещаемость: пакетная отметка",
    "attendance.mark": "Посещаемость: отметка",
    "attendance.reset_day": "Посещаемость: сброс дня",
    "document.create": "Документ создан",
    "document.delete": "Документ удалён",
    "document.file": "Файл документа",
    "document.status": "Статус документа",
    "document.update": "Документ изменён",
    "group.create": "Группа создана",
    "group.head_invite": "Староста по одноразовой ссылке",
    "group.join": "Вход в группу",
    "member.add": "Участник добавлен",
    "member.link": "Заявка привязана",
    "member.update": "Участник изменён",
    "occurrence.move": "Пара перенесена",
    "occurrence.note": "Заметка к паре",
    "occurrence.restore": "Пара возвращена",
    "schedule.sync": "Расписание синхронизировано",
    "schedule.sync_error": "Ошибка синхронизации",
    "subject.exclusion": "Предмет исключён из учёта",
    "teacher.exclusion": "Преподаватель исключён из учёта",
    "admin.group.create": "Админ: группа создана",
    "admin.group.update": "Админ: группа изменена",
    "admin.group.archive": "Админ: группа в архиве",
    "admin.group.unarchive": "Админ: группа разархивирована",
    "admin.group.delete": "Админ: группа удалена",
    "admin.group.export": "Админ: экспорт группы",
    "admin.group.assign_head": "Админ: назначен староста",
    "admin.group.invite_regenerate": "Админ: новый код приглашения",
    "admin.group.head_invite_regenerate": "Админ: новая ссылка старосты",
    "admin.group.member_unlink": "Админ: Telegram отвязан",
    "admin.user.grant": "Админ: выданы права",
    "admin.user.revoke": "Админ: сняты права",
    "admin.user.delete": "Админ: аккаунт удалён",
    "admin.system.sync_all": "Админ: синхронизация всех",
    "admin.system.backup": "Админ: резервная копия",
}


def action_label(value: str) -> str:
    return ACTION_LABELS.get(value, value)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _count(db: Session, model, *conditions) -> int:
    return int(db.scalar(select(func.count(model.id)).where(*conditions)) or 0)


def _active_heads(db: Session, group_id: int) -> list[Membership]:
    return list(
        db.scalars(
            select(Membership).where(
                Membership.group_id == group_id,
                Membership.role == Role.HEAD,
                Membership.status == MemberStatus.ACTIVE,
            )
        ).all()
    )


def _latest_snapshot(db: Session, group_id: int) -> ScheduleSnapshot | None:
    return db.scalar(
        select(ScheduleSnapshot)
        .where(ScheduleSnapshot.group_id == group_id)
        .order_by(ScheduleSnapshot.fetched_at.desc(), ScheduleSnapshot.id.desc())
        .limit(1)
    )


def dashboard(db: Session) -> dict[str, Any]:
    today = today_local()
    month_start = today.replace(day=1)

    groups_total = _count(db, Group)
    groups_archived = _count(db, Group, Group.is_archived.is_(True))
    users_total = _count(db, User)
    students = int(
        db.scalar(
            select(func.count(Membership.id))
            .join(Group, Membership.group_id == Group.id)
            .where(
                Membership.status == MemberStatus.ACTIVE,
                Membership.role == Role.STUDENT,
                Group.is_archived.is_(False),
            )
        )
        or 0
    )
    staff = int(
        db.scalar(
            select(func.count(Membership.id))
            .join(Group, Membership.group_id == Group.id)
            .where(
                Membership.status == MemberStatus.ACTIVE,
                Membership.role.in_((Role.HEAD, Role.DEPUTY)),
                Group.is_archived.is_(False),
            )
        )
        or 0
    )
    documents = int(
        db.scalar(
            select(func.count(Document.id))
            .join(Group, Document.group_id == Group.id)
            .where(
                Document.status == DocStatus.ACTIVE,
                Group.is_archived.is_(False),
            )
        )
        or 0
    )

    attendance_rows = db.execute(
        select(Attendance.status, func.count(Attendance.id))
        .join(LessonOccurrence, Attendance.occurrence_id == LessonOccurrence.id)
        .join(Group, LessonOccurrence.group_id == Group.id)
        .where(
            LessonOccurrence.date >= month_start,
            LessonOccurrence.date <= today,
            Group.is_archived.is_(False),
        )
        .group_by(Attendance.status)
    ).all()
    by_status = {status: count for status, count in attendance_rows}
    present = by_status.get(AttendanceStatus.PRESENT, 0) + by_status.get(
        AttendanceStatus.LATE, 0
    )
    absent = by_status.get(AttendanceStatus.ABSENT, 0)
    excused = by_status.get(AttendanceStatus.EXCUSED, 0)
    base = present + absent
    percent = round(present * 100 / base) if base else None

    return {
        "groups_total": groups_total,
        "groups_active": groups_total - groups_archived,
        "groups_archived": groups_archived,
        "users_total": users_total,
        "students": students,
        "staff": staff,
        "documents": documents,
        "attendance": {
            "present": present,
            "absent": absent,
            "excused": excused,
            "percent": percent,
            "month": today.strftime("%m.%Y"),
        },
        "attention": attention_groups(db),
        "audit": audit_entries(db, per_page=20)[0],
    }


def attention_groups(db: Session) -> list[dict[str, Any]]:
    groups = list(
        db.scalars(
            select(Group).where(Group.is_archived.is_(False)).order_by(Group.code)
        ).all()
    )
    now = datetime.now(UTC)
    result: list[dict[str, Any]] = []
    for group in groups:
        reasons: list[str] = []
        if not _active_heads(db, group.id):
            reasons.append("Нет старосты")
        occurrences = _count(db, LessonOccurrence, LessonOccurrence.group_id == group.id)
        if not occurrences:
            reasons.append("Нет расписания")
        pending = _count(
            db,
            Membership,
            Membership.group_id == group.id,
            Membership.needs_review.is_(True),
        )
        if pending:
            reasons.append(f"Заявок на проверку: {pending}")
        latest = _latest_snapshot(db, group.id)
        if latest is not None:
            if latest.status == "error":
                reasons.append("Ошибка синхронизации")
            fetched = _aware(latest.fetched_at)
            if fetched is not None and now - fetched > timedelta(hours=24):
                reasons.append("Расписание старше суток")
        if reasons:
            result.append({"group": group, "reasons": reasons})
    return result


def group_rows(db: Session, *, q: str = "", show: str = "active") -> list[dict[str, Any]]:
    stmt = select(Group)
    if show == "active":
        stmt = stmt.where(Group.is_archived.is_(False))
    elif show == "archived":
        stmt = stmt.where(Group.is_archived.is_(True))
    if q.strip():
        needle = q.strip().casefold()
        # SQLite не умеет регистронезависимый LIKE для кириллицы.
        groups = [
            group
            for group in db.scalars(stmt.order_by(Group.code)).all()
            if needle in (group.code or "").casefold()
            or needle in (group.name or "").casefold()
            or needle in (group.university or "").casefold()
        ]
    else:
        groups = list(db.scalars(stmt.order_by(Group.code)).all())

    rows = []
    for group in groups:
        rows.append(
            {
                "group": group,
                "heads": _active_heads(db, group.id),
                "members": _count(
                    db,
                    Membership,
                    Membership.group_id == group.id,
                    Membership.status == MemberStatus.ACTIVE,
                ),
                "pending": _count(
                    db,
                    Membership,
                    Membership.group_id == group.id,
                    Membership.needs_review.is_(True),
                ),
                "snapshot": _latest_snapshot(db, group.id),
            }
        )
    return rows


def group_card(db: Session, group: Group) -> dict[str, Any]:
    members = groups_service.group_members(db, group.id)
    heads = [m for m in members if m.role == Role.HEAD and m.status == MemberStatus.ACTIVE]
    pending = [m for m in members if m.needs_review]
    unlinked = [
        m for m in members if m.user_id is None and m.status == MemberStatus.ACTIVE
    ]
    documents = documents_service.list_documents(
        db, group.id, status=DocStatus.ACTIVE, limit=100
    )
    snapshots = {
        term: schedule_sync.latest_snapshot(db, group.id, term) for term in (1, 2)
    }
    entries, _total = audit_entries(db, group_id=group.id, per_page=20)
    return {
        "members": members,
        "heads": heads,
        "pending": pending,
        "unlinked": unlinked,
        "documents": documents,
        "snapshots": snapshots,
        "audit": entries,
    }


def update_group(
    db: Session,
    *,
    group: Group,
    actor: User,
    code: str,
    name: str,
    university: str,
    current_term: int,
) -> Group:
    code = " ".join((code or "").split())
    if not code:
        raise groups_service.GroupError("Укажите номер группы")
    if len(code) > 32:
        raise groups_service.GroupError("Слишком длинный номер группы")
    duplicate = db.scalar(
        select(Group.id).where(Group.code == code, Group.id != group.id)
    )
    if duplicate:
        raise groups_service.GroupError("Группа с таким номером уже существует")

    before = {
        "code": group.code,
        "name": group.name,
        "university": group.university,
        "current_term": group.current_term,
    }
    group.code = code
    group.name = (name or "").strip() or code
    group.university = (university or "").strip() or "ПолесГУ"
    group.current_term = current_term if current_term in (1, 2) else 1
    audit_service.log(
        db,
        action="admin.group.update",
        group_id=group.id,
        actor_id=actor.id,
        entity_type="group",
        entity_id=group.id,
        payload={
            "before": before,
            "after": {
                "code": group.code,
                "name": group.name,
                "university": group.university,
                "current_term": group.current_term,
            },
        },
    )
    db.commit()
    return group


def set_archived(
    db: Session, *, group: Group, actor: User, archived: bool
) -> None:
    group.is_archived = archived
    audit_service.log(
        db,
        action="admin.group.archive" if archived else "admin.group.unarchive",
        group_id=group.id,
        actor_id=actor.id,
        entity_type="group",
        entity_id=group.id,
    )
    db.commit()


def regenerate_invite(
    db: Session, *, group: Group, actor: User, head: bool = False
) -> str:
    if head:
        group.head_invite_code = groups_service.generate_head_invite_code(db)
        action = "admin.group.head_invite_regenerate"
        code = group.head_invite_code
    else:
        group.invite_code = groups_service.generate_invite_code(db)
        action = "admin.group.invite_regenerate"
        code = group.invite_code
    audit_service.log(
        db,
        action=action,
        group_id=group.id,
        actor_id=actor.id,
        entity_type="group",
        entity_id=group.id,
    )
    db.commit()
    return code


def assign_head_by_telegram(
    db: Session, *, group: Group, telegram_id: int, actor: User
) -> Membership:
    target = db.scalar(select(User).where(User.telegram_id == telegram_id))
    if target is None:
        raise groups_service.GroupError(
            "Пользователь ещё не открывал бота. Отправьте ему ссылку для старосты."
        )
    return groups_service.assign_head(
        db, group=group, user=target, actor=actor, demote_others=True
    )


def unlink_member(db: Session, *, member: Membership, actor: User) -> None:
    if member.role == Role.HEAD and member.status == MemberStatus.ACTIVE:
        others = _count(
            db,
            Membership,
            Membership.group_id == member.group_id,
            Membership.role == Role.HEAD,
            Membership.status == MemberStatus.ACTIVE,
            Membership.user_id.is_not(None),
            Membership.id != member.id,
        )
        if not others:
            raise groups_service.GroupError(
                "Сначала назначьте другого старосту, потом отвязывайте Telegram."
            )
    member.user_id = None
    audit_service.log(
        db,
        action="admin.group.member_unlink",
        group_id=member.group_id,
        actor_id=actor.id,
        entity_type="membership",
        entity_id=member.id,
        payload={"full_name": member.full_name},
    )
    db.commit()


def user_rows(db: Session, *, q: str = "", show: str = "all") -> list[dict[str, Any]]:
    stmt = select(User)
    if show == "admins":
        stmt = stmt.where(User.is_superuser.is_(True))
    users = list(db.scalars(stmt).all())

    if q.strip():
        needle = q.strip().casefold()
        users = [
            user
            for user in users
            if needle in (user.full_name or "").casefold()
            or needle in (user.username or "").casefold()
            or needle in str(user.telegram_id or "")
        ]

    rows = []
    for user in users:
        memberships = [
            membership
            for membership in user.memberships
            if membership.status == MemberStatus.ACTIVE
        ]
        if show == "no_group" and memberships:
            continue
        rows.append({"user": user, "memberships": memberships})
    rows.sort(
        key=lambda row: (
            not row["user"].is_superuser,
            (row["user"].full_name or "").casefold(),
            row["user"].id,
        )
    )
    return rows


def user_card(db: Session, user: User) -> dict[str, Any]:
    memberships = sorted(
        user.memberships,
        key=lambda membership: (
            membership.status != MemberStatus.ACTIVE,
            membership.group.code if membership.group else "",
            membership.id,
        ),
    )
    entries, _total = audit_entries(db, user_id=user.id, per_page=20)
    return {
        "memberships": memberships,
        "audit": entries,
        "is_env_admin": user.telegram_id in settings.admin_ids,
    }


def grant_admin(db: Session, *, user: User, actor: User) -> None:
    user.is_superuser = True
    audit_service.log(
        db,
        action="admin.user.grant",
        actor_id=actor.id,
        entity_type="user",
        entity_id=user.id,
        payload={"telegram_id": user.telegram_id},
    )
    db.commit()


def revoke_admin(db: Session, *, user: User, actor: User) -> None:
    if user.telegram_id is not None and user.telegram_id in settings.admin_ids:
        raise ValueError(
            "Это постоянный админ из ADMIN_TELEGRAM_IDS. Уберите ID из .env "
            "и перезапустите приложение."
        )
    user.is_superuser = False
    audit_service.log(
        db,
        action="admin.user.revoke",
        actor_id=actor.id,
        entity_type="user",
        entity_id=user.id,
        payload={"telegram_id": user.telegram_id},
    )
    db.commit()


def audit_entries(
    db: Session,
    *,
    action: str = "",
    group_id: int | None = None,
    user_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = 1,
    per_page: int = 50,
    max_per_page: int = 200,
) -> tuple[list[dict[str, Any]], int]:
    conditions = []
    if action:
        conditions.append(AuditLog.action == action)
    if group_id is not None:
        conditions.append(AuditLog.group_id == group_id)
    if user_id is not None:
        conditions.append(AuditLog.actor_id == user_id)
    if date_from is not None:
        conditions.append(
            AuditLog.created_at >= datetime.combine(date_from, time.min)
        )
    if date_to is not None:
        conditions.append(
            AuditLog.created_at <= datetime.combine(date_to, time.max)
        )

    total = int(
        db.scalar(select(func.count(AuditLog.id)).where(*conditions)) or 0
    )
    page = max(1, page)
    per_page = max(1, min(per_page, max_per_page))
    rows = db.execute(
        select(AuditLog, Group.code, User.full_name, User.username)
        .outerjoin(Group, AuditLog.group_id == Group.id)
        .outerjoin(User, AuditLog.actor_id == User.id)
        .where(*conditions)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    ).all()
    entries = [
        {
            "log": log,
            "group_code": group_code,
            "actor_name": actor_name,
            "actor_username": actor_username,
        }
        for log, group_code, actor_name, actor_username in rows
    ]
    return entries, total


def audit_actions(db: Session) -> list[str]:
    return list(
        db.scalars(select(AuditLog.action).distinct().order_by(AuditLog.action)).all()
    )


def audit_csv(entries: list[dict[str, Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Дата", "Действие", "Группа", "Пользователь", "Объект", "Данные"])
    for entry in entries:
        log = entry["log"]
        created = _aware(log.created_at)
        writer.writerow(
            [
                created.astimezone(TZ).strftime("%d.%m.%Y %H:%M")
                if created
                else "",
                action_label(log.action),
                entry["group_code"] or "",
                entry["actor_name"] or entry["actor_username"] or "",
                f"{log.entity_type}:{log.entity_id or ''}",
                log.payload or "",
            ]
        )
    return "\ufeff" + buffer.getvalue()


def database_path() -> Path | None:
    url = settings.database_url
    if not url.startswith("sqlite"):
        return None
    if url.startswith("sqlite:///"):
        raw = url[len("sqlite:///") :]
    elif url.startswith("sqlite://"):
        raw = url[len("sqlite://") :]
    else:
        return None
    if not raw or raw == ":memory:":
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = BASE_DIR / path
    return path


def system_info(db: Session) -> dict[str, Any]:
    path = database_path()
    size = path.stat().st_size if path is not None and path.exists() else None
    counts = {
        "groups": _count(db, Group),
        "users": _count(db, User),
        "memberships": _count(db, Membership),
        "lessons": _count(db, Lesson),
        "occurrences": _count(db, LessonOccurrence),
        "documents": _count(db, Document),
        "attendance": _count(db, Attendance),
        "audit": _count(db, AuditLog),
    }
    latest_sync = db.scalar(
        select(ScheduleSnapshot)
        .order_by(ScheduleSnapshot.fetched_at.desc(), ScheduleSnapshot.id.desc())
        .limit(1)
    )
    return {
        "scheduler": scheduler.status(),
        "database_path": path,
        "database_size": size,
        "counts": counts,
        "latest_sync": latest_sync,
        "bot_token_set": bool(settings.bot_token),
        "web_url": settings.web_url,
        "web_app_enabled": settings.web_app_enabled,
        "dev_mode": settings.dev_mode,
        "admin_ids": sorted(settings.admin_ids),
    }
