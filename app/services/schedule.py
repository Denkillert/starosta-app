from __future__ import annotations

from datetime import date, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from ..constants import OccurrenceStatus
from ..models import Group, Lesson, LessonOccurrence, ScheduleSnapshot, User
from . import audit
from .schedule_sync import latest_snapshot


def _occurrence_query():
    return (
        select(LessonOccurrence)
        .join(Lesson, LessonOccurrence.lesson_id == Lesson.id)
        .options(joinedload(LessonOccurrence.lesson).joinedload(Lesson.subject))
    )


def list_range(
    db: Session, group_id: int, date_from: date, date_to: date
) -> list[LessonOccurrence]:
    return list(
        db.scalars(
            _occurrence_query()
            .where(
                LessonOccurrence.group_id == group_id,
                LessonOccurrence.date >= date_from,
                LessonOccurrence.date <= date_to,
            )
            .order_by(
                LessonOccurrence.date,
                func.coalesce(
                    LessonOccurrence.start_time_override, Lesson.start_time
                ),
                Lesson.subgroup,
                Lesson.id,
            )
        ).all()
    )


def list_day(db: Session, group_id: int, day: date) -> list[LessonOccurrence]:
    return list_range(db, group_id, day, day)


def list_week(
    db: Session, group_id: int, day: date
) -> tuple[date, date, dict[date, list[LessonOccurrence]]]:
    start = day - timedelta(days=day.weekday())
    end = start + timedelta(days=6)
    grouped: dict[date, list[LessonOccurrence]] = {start + timedelta(days=i): [] for i in range(7)}
    for occurrence in list_range(db, group_id, start, end):
        grouped[occurrence.date].append(occurrence)
    return start, end, grouped


def terms_for_date(db: Session, group: Group, day: date) -> int:
    snapshots = db.scalars(
        select(ScheduleSnapshot)
        .where(
            ScheduleSnapshot.group_id == group.id,
            ScheduleSnapshot.status == "ok",
        )
        .order_by(ScheduleSnapshot.id.desc())
    ).all()
    seen: set[int] = set()
    for snapshot in snapshots:
        if snapshot.term in seen:
            continue
        seen.add(snapshot.term)
        weeks: list[dict] = []
        for week in (snapshot.payload or {}).get("weeks", []):
            try:
                weeks.append(
                    {
                        "start": date.fromisoformat(week["start"]),
                        "end": date.fromisoformat(week["end"]),
                    }
                )
            except (KeyError, ValueError):
                continue
        semester_start = _weeks_semester_start(weeks)
        for week in weeks:
            if _week_contains(week, day, semester_start):
                return snapshot.term
    return group.current_term


def list_weeks(db: Session, group_id: int, term: int) -> list[dict]:
    snapshot = latest_snapshot(db, group_id, term)
    weeks: list[dict] = []
    if snapshot and snapshot.payload:
        for item in snapshot.payload.get("weeks", []):
            try:
                weeks.append(
                    {
                        "number": int(item["number"]),
                        "start": date.fromisoformat(item["start"]),
                        "end": date.fromisoformat(item["end"]),
                    }
                )
            except (KeyError, ValueError):
                continue
    if weeks:
        return weeks

    occurrences = list_range(db, group_id, date(2000, 1, 1), date(2100, 1, 1))
    if not occurrences:
        return []
    first = min(o.date for o in occurrences)
    last = max(o.date for o in occurrences)
    start = first - timedelta(days=first.weekday())
    number = 1
    while start <= last:
        weeks.append({"number": number, "start": start, "end": start + timedelta(days=5)})
        start += timedelta(days=7)
        number += 1
    return weeks


def _weeks_semester_start(weeks: list[dict]) -> date | None:
    return min((week["start"] for week in weeks), default=None)


def _week_contains(week: dict, day: date, semester_start: date | None) -> bool:
    # Сайт ПолесГУ нумерует недели со вторника по воскресенье, поэтому
    # понедельник относится к той же неделе, что и её вторник. Исключение —
    # понедельник до начала семестра: он не должен попадать в первую неделю.
    if week["start"] <= day <= week["end"]:
        return True
    return bool(semester_start and semester_start <= day < week["start"])


def week_for_date(weeks: list[dict], day: date) -> dict | None:
    semester_start = _weeks_semester_start(weeks)
    for week in weeks:
        if _week_contains(week, day, semester_start):
            return week
    return None


class MoveError(ValueError):
    """Перенос невозможен; текст показывается старосте в интерфейсе."""


def moved_out(
    db: Session, group_id: int, date_from: date, date_to: date
) -> list[LessonOccurrence]:
    """Пары, перенесённые с дат периода на другие дни."""
    return list(
        db.scalars(
            _occurrence_query()
            .where(
                LessonOccurrence.group_id == group_id,
                LessonOccurrence.status == OccurrenceStatus.MOVED,
                LessonOccurrence.moved_from_date >= date_from,
                LessonOccurrence.moved_from_date <= date_to,
            )
            .order_by(
                LessonOccurrence.moved_from_date,
                func.coalesce(
                    LessonOccurrence.start_time_override, Lesson.start_time
                ),
            )
        ).all()
    )


def _has_same_lesson_on(db: Session, occurrence: LessonOccurrence, day: date) -> bool:
    """Есть ли на дату другая пара того же шаблона.

    Проверяем и отменённые пары: уникальный индекс «шаблон + дата» не
    позволяет держать две строки, даже если одна из них отменена.
    """
    return (
        db.scalar(
            select(LessonOccurrence.id).where(
                LessonOccurrence.lesson_id == occurrence.lesson_id,
                LessonOccurrence.date == day,
                LessonOccurrence.id != occurrence.id,
            )
        )
        is not None
    )


def move_occurrence(
    db: Session,
    occurrence: LessonOccurrence,
    new_date: date | None,
    *,
    start_time: time | None = None,
    end_time: time | None = None,
    actor: User | None = None,
) -> LessonOccurrence:
    """Перенести пару на другую дату (и, при необходимости, время)."""
    if occurrence.status == OccurrenceStatus.CANCELLED:
        raise MoveError("Отменённую пару нельзя перенести")
    if new_date is None:
        raise MoveError("Не указана новая дата")
    if start_time is None or end_time is None:
        raise MoveError("Укажите время начала и окончания")
    if start_time >= end_time:
        raise MoveError("Время окончания должно быть позже начала")
    if _has_same_lesson_on(db, occurrence, new_date):
        raise MoveError("На эту дату уже стоит эта же пара")

    lesson = occurrence.lesson
    start_override = start_time if start_time != lesson.start_time else None
    end_override = end_time if end_time != lesson.end_time else None
    original = occurrence.moved_from_date or occurrence.date
    if (
        new_date == occurrence.date
        and start_override == occurrence.start_time_override
        and end_override == occurrence.end_time_override
    ):
        raise MoveError("Пара уже стоит на эту дату и время")

    old_date = occurrence.date
    occurrence.date = new_date
    occurrence.start_time_override = start_override
    occurrence.end_time_override = end_override
    if new_date == original:
        # Вернули на исходную дату — перенос больше не нужен.
        occurrence.status = OccurrenceStatus.SCHEDULED
        occurrence.moved_from_date = None
    else:
        occurrence.status = OccurrenceStatus.MOVED
        occurrence.moved_from_date = original

    audit.log(
        db,
        action="occurrence.move",
        group_id=occurrence.group_id,
        actor_id=actor.id if actor else None,
        entity_type="occurrence",
        entity_id=occurrence.id,
        payload={
            "from": old_date.isoformat(),
            "to": new_date.isoformat(),
            "start": start_time.strftime("%H:%M"),
            "end": end_time.strftime("%H:%M"),
        },
    )
    _refresh_documents(db, occurrence.group_id)
    db.commit()
    return occurrence


def restore_occurrence(
    db: Session, occurrence: LessonOccurrence, *, actor: User | None = None
) -> LessonOccurrence:
    """Вернуть перенесённую пару на исходную дату и время."""
    if occurrence.status != OccurrenceStatus.MOVED or not occurrence.moved_from_date:
        raise MoveError("Пара не была перенесена")
    target = occurrence.moved_from_date
    if _has_same_lesson_on(db, occurrence, target):
        raise MoveError("На исходную дату уже стоит другая пара")

    old_date = occurrence.date
    occurrence.date = target
    occurrence.status = OccurrenceStatus.SCHEDULED
    occurrence.moved_from_date = None
    occurrence.start_time_override = None
    occurrence.end_time_override = None

    audit.log(
        db,
        action="occurrence.restore",
        group_id=occurrence.group_id,
        actor_id=actor.id if actor else None,
        entity_type="occurrence",
        entity_id=occurrence.id,
        payload={"from": old_date.isoformat(), "to": target.isoformat()},
    )
    _refresh_documents(db, occurrence.group_id)
    db.commit()
    return occurrence


def _refresh_documents(db: Session, group_id: int) -> None:
    """Пересчитать «У» по документам: их действие привязано к датам."""
    from .attendance import reapply_documents

    reapply_documents(db, group_id)
