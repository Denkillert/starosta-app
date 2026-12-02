from __future__ import annotations

from datetime import time, timedelta
from pathlib import Path

from sqlalchemy import select

from app.constants import OccurrenceStatus
from app.models import Group, LessonOccurrence, User
from app.services import attendance as attendance_service
from app.services import schedule as schedule_service
from app.services import schedule_sync

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _fetcher(_url: str) -> str:
    return (FIXTURES / "ruz_24it2_term1.html").read_text(encoding="utf-8")


def test_reimport_is_idempotent_and_unchanged(db, seeded):
    group = db.get(Group, seeded["group_id"])
    user = db.get(User, seeded["user_id"])

    result = schedule_sync.sync_group(
        db, group, 1, fetcher=_fetcher, actor=user, force=True
    )
    assert result.status == "ok"
    assert result.lessons == 324
    assert result.weeks == 16
    assert result.occurrences_created == 0
    assert result.created_lessons == 0

    again = schedule_sync.sync_group(db, group, 1, fetcher=_fetcher, actor=user)
    assert again.status == "unchanged"
    assert again.changed is False


def test_manual_cancel_survives_resync(db, seeded):
    group = db.get(Group, seeded["group_id"])
    occurrence = db.scalar(
        select(LessonOccurrence)
        .where(LessonOccurrence.group_id == group.id)
        .order_by(LessonOccurrence.date)
        .limit(1)
    )
    occurrence.status = OccurrenceStatus.CANCELLED
    occurrence.note = "Отменено старостой"
    db.commit()

    schedule_sync.sync_group(db, group, 1, fetcher=_fetcher, force=True)
    db.refresh(occurrence)
    assert occurrence.status == OccurrenceStatus.CANCELLED
    assert occurrence.note == "Отменено старостой"


def test_move_is_visible_and_survives_resync(db, seeded):
    group = db.get(Group, seeded["group_id"])
    user = db.get(User, seeded["user_id"])
    occurrence = db.scalar(
        select(LessonOccurrence)
        .where(LessonOccurrence.group_id == group.id)
        .order_by(LessonOccurrence.date, LessonOccurrence.id)
        .limit(1)
    )
    original = occurrence.date
    lesson_id = occurrence.lesson_id
    # Дата, которой точно нет в шаблоне: перенос не должен конфликтовать
    # с обычной парой этой же дисциплины.
    busy = set(
        db.scalars(
            select(LessonOccurrence.date).where(
                LessonOccurrence.lesson_id == lesson_id
            )
        ).all()
    )
    new_date = original + timedelta(days=120)
    while new_date in busy:
        new_date += timedelta(days=1)

    schedule_service.move_occurrence(
        db,
        occurrence,
        new_date,
        start_time=time(10, 0),
        end_time=time(11, 30),
        actor=user,
    )
    assert occurrence.status == OccurrenceStatus.MOVED
    assert occurrence.moved_from_date == original
    assert occurrence.date == new_date
    assert occurrence.start_time == time(10, 0)
    assert occurrence.end_time == time(11, 30)

    # Пара видна на новой дате и помечена на исходной.
    assert occurrence in schedule_service.list_day(db, group.id, new_date)
    assert occurrence in schedule_service.moved_out(
        db, group.id, original, original
    )
    new_day = attendance_service.day_overview(db, group.id, new_date)
    old_day = attendance_service.day_overview(db, group.id, original)
    assert any(view.occurrence.id == occurrence.id for view in new_day)
    assert all(view.occurrence.id != occurrence.id for view in old_day)

    # Синхронизация не должна отменять или воскрешать перенесённую пару.
    schedule_sync.sync_group(db, group, 1, fetcher=_fetcher, actor=user, force=True)
    db.refresh(occurrence)
    assert occurrence.status == OccurrenceStatus.MOVED
    assert occurrence.date == new_date
    assert occurrence.moved_from_date == original
    assert (
        db.scalar(
            select(LessonOccurrence.id).where(
                LessonOccurrence.lesson_id == lesson_id,
                LessonOccurrence.date == original,
            )
        )
        is None
    )


def test_restore_returns_occurrence_to_original_date(db, seeded):
    group = db.get(Group, seeded["group_id"])
    user = db.get(User, seeded["user_id"])
    occurrence = db.scalar(
        select(LessonOccurrence)
        .where(LessonOccurrence.group_id == group.id)
        .order_by(LessonOccurrence.date, LessonOccurrence.id)
        .limit(1)
    )
    original = occurrence.date
    new_date = original + timedelta(days=121)

    schedule_service.move_occurrence(
        db, occurrence, new_date,
        start_time=time(9, 0), end_time=time(10, 30), actor=user,
    )
    schedule_service.restore_occurrence(db, occurrence, actor=user)

    assert occurrence.date == original
    assert occurrence.status == OccurrenceStatus.SCHEDULED
    assert occurrence.moved_from_date is None
    assert occurrence.start_time_override is None
    assert occurrence.end_time_override is None


def test_fetch_error_is_reported(db, seeded):
    group = db.get(Group, seeded["group_id"])

    def broken(_url: str) -> str:
        raise schedule_sync.ScheduleFetchError("сеть недоступна")

    result = schedule_sync.sync_group(db, group, 1, fetcher=broken, force=True)
    assert result.status == "error"
    assert "сеть недоступна" in result.message
