from __future__ import annotations

import pytest
from sqlalchemy import select

from app.constants import AttendanceStatus, DocStatus, DocType, OccurrenceStatus
from app.models import Attendance, Group, LessonOccurrence, Membership, Subject, User
from app.services import attendance as attendance_service
from app.services import documents as documents_service


def _occurrences(db, group_id: int) -> list[LessonOccurrence]:
    return list(
        db.scalars(
            select(LessonOccurrence)
            .where(LessonOccurrence.group_id == group_id)
            .order_by(LessonOccurrence.date, LessonOccurrence.id)
        ).all()
    )


def test_default_present_and_absent(db, seeded):
    occurrences = _occurrences(db, seeded["group_id"])
    first = occurrences[0]
    member = db.get(Membership, seeded["members"][0])
    user = db.get(User, seeded["user_id"])
    assert member is not None and user is not None

    same_day = [o for o in occurrences if o.date == first.date]
    total = len(same_day)

    # Без отметок все считаются присутствующими.
    stats = attendance_service.summary(
        db, seeded["group_id"], first.date, first.date
    )
    item = next(s for s in stats if s.member.id == member.id)
    assert item.present == total
    assert item.absent == 0
    assert item.percent == 100

    attendance_service.mark(
        db,
        occurrence=first,
        member=member,
        status=AttendanceStatus.ABSENT,
        actor=user,
    )
    stats = attendance_service.summary(
        db, seeded["group_id"], first.date, first.date
    )
    item = next(s for s in stats if s.member.id == member.id)
    assert item.absent == 1
    assert item.present == total - 1
    assert item.percent == round((total - 1) * 100 / total)


def test_toggle_marks_only_absent(db, seeded):
    occurrence = _occurrences(db, seeded["group_id"])[0]
    member = db.get(Membership, seeded["members"][0])
    user = db.get(User, seeded["user_id"])

    assert (
        attendance_service.toggle(
            db, occurrence=occurrence, member=member, actor=user
        )
        == AttendanceStatus.ABSENT
    )
    assert (
        attendance_service.toggle(
            db, occurrence=occurrence, member=member, actor=user
        )
        == AttendanceStatus.PRESENT
    )


def test_certificate_auto_excuses_and_revoke(db, seeded):
    occurrence = _occurrences(db, seeded["group_id"])[0]
    member = db.get(Membership, seeded["members"][1])
    user = db.get(User, seeded["user_id"])
    group = db.get(Group, seeded["group_id"])

    document = documents_service.create_document(
        db,
        group=group,
        author=user,
        type_=DocType.CERTIFICATE,
        title="Справка",
        student_id=member.id,
        valid_from=occurrence.date,
        valid_to=occurrence.date,
        reason="Семейные обстоятельства",
        status=DocStatus.ACTIVE,
    )

    row = db.scalar(
        select(Attendance).where(
            Attendance.occurrence_id == occurrence.id,
            Attendance.member_id == member.id,
        )
    )
    assert row is not None
    assert row.status == AttendanceStatus.EXCUSED
    assert row.document_id == document.id
    assert (document.meta or {}).get("excused_lessons", 0) >= 1

    row_id = row.id
    documents_service.set_status(
        db, document=document, status=DocStatus.REVOKED, actor=user
    )
    # Документ сам создал отметку: после отзыва она исчезает, а не
    # превращается в неуважительный пропуск.
    assert db.get(Attendance, row_id) is None


def test_revoke_keeps_manual_absent(db, seeded):
    occurrence = _occurrences(db, seeded["group_id"])[0]
    member = db.get(Membership, seeded["members"][0])
    user = db.get(User, seeded["user_id"])
    group = db.get(Group, seeded["group_id"])

    attendance_service.mark(
        db,
        occurrence=occurrence,
        member=member,
        status=AttendanceStatus.ABSENT,
        actor=user,
    )
    document = documents_service.create_document(
        db,
        group=group,
        author=user,
        type_=DocType.CERTIFICATE,
        title="Справка",
        student_id=member.id,
        valid_from=occurrence.date,
        valid_to=occurrence.date,
        reason="Семейные обстоятельства",
        status=DocStatus.ACTIVE,
    )
    row = db.scalar(
        select(Attendance).where(
            Attendance.occurrence_id == occurrence.id,
            Attendance.member_id == member.id,
        )
    )
    assert row is not None and row.status == AttendanceStatus.EXCUSED

    documents_service.set_status(
        db, document=document, status=DocStatus.REVOKED, actor=user
    )
    db.refresh(row)
    # Пропуск стоял до документа — после отзыва он возвращается.
    assert row.status == AttendanceStatus.ABSENT
    assert row.document_id is None


def test_cancelled_occurrence_cannot_be_marked(db, seeded):
    occurrence = _occurrences(db, seeded["group_id"])[0]
    occurrence.status = OccurrenceStatus.CANCELLED
    db.commit()
    member = db.get(Membership, seeded["members"][0])

    with pytest.raises(ValueError):
        attendance_service.mark(
            db,
            occurrence=occurrence,
            member=member,
            status=AttendanceStatus.PRESENT,
        )


def test_member_absences_show_dates_and_hours(db, seeded):
    occurrences = [
        occurrence
        for occurrence in _occurrences(db, seeded["group_id"])
        if occurrence.status == OccurrenceStatus.SCHEDULED
    ][:3]
    member = db.get(Membership, seeded["members"][0])
    other = db.get(Membership, seeded["members"][1])
    user = db.get(User, seeded["user_id"])
    assert member is not None and other is not None and user is not None

    statuses = [
        AttendanceStatus.ABSENT,
        AttendanceStatus.ABSENT,
        AttendanceStatus.EXCUSED,
    ]
    for occurrence, status in zip(occurrences, statuses, strict=True):
        attendance_service.mark(
            db, occurrence=occurrence, member=member, status=status, actor=user
        )

    entries = attendance_service.member_absences(
        db,
        seeded["group_id"],
        member.id,
        occurrences[0].date,
        occurrences[-1].date,
    )
    assert len(entries) == 3
    assert {entry.status for entry in entries} == {
        AttendanceStatus.ABSENT,
        AttendanceStatus.EXCUSED,
    }
    assert all(entry.hours == attendance_service.HOURS_PER_LESSON for entry in entries)
    assert all(entry.subject for entry in entries)
    # Сначала свежие пропуски.
    assert [entry.day for entry in entries] == sorted(
        (entry.day for entry in entries), reverse=True
    )

    foreign = attendance_service.member_absences(
        db,
        seeded["group_id"],
        other.id,
        occurrences[0].date,
        occurrences[-1].date,
    )
    assert foreign == []


def test_hour_warnings_use_month_matrix(db, seeded):
    occurrences = [
        occurrence
        for occurrence in _occurrences(db, seeded["group_id"])
        if occurrence.status == OccurrenceStatus.SCHEDULED
    ]
    first = occurrences[0]
    same_month = [
        occurrence
        for occurrence in occurrences
        if (occurrence.date.year, occurrence.date.month)
        == (first.date.year, first.date.month)
    ]
    assert len(same_month) >= 3

    member = db.get(Membership, seeded["members"][0])
    user = db.get(User, seeded["user_id"])
    assert member is not None and user is not None
    for occurrence in same_month[:3]:
        attendance_service.mark(
            db,
            occurrence=occurrence,
            member=member,
            status=AttendanceStatus.ABSENT,
            actor=user,
        )

    matrix = attendance_service.month_matrix(
        db, seeded["group_id"], first.date.year, first.date.month
    )
    risky = attendance_service.hour_warnings(
        matrix.students, attendance_service.HOURS_PER_LESSON * 3
    )
    assert [item.member.id for item in risky] == [member.id]
    assert risky[0].absent_hours == attendance_service.HOURS_PER_LESSON * 3

    assert (
        attendance_service.hour_warnings(
            matrix.students, attendance_service.HOURS_PER_LESSON * 3 + 1
        )
        == []
    )


def test_subject_summary_returns_subjects(db, seeded):
    occurrences = _occurrences(db, seeded["group_id"])
    first, last = occurrences[0], occurrences[-1]
    member = db.get(Membership, seeded["members"][0])
    user = db.get(User, seeded["user_id"])
    attendance_service.mark(
        db,
        occurrence=first,
        member=member,
        status=AttendanceStatus.ABSENT,
        actor=user,
    )

    subjects = attendance_service.subject_summary(
        db, seeded["group_id"], first.date, last.date
    )
    assert subjects
    assert subjects[0]["name"]
    assert subjects[0]["percent"] is not None


def test_subject_summary_for_one_student(db, seeded):
    occurrences = [
        occurrence
        for occurrence in _occurrences(db, seeded["group_id"])
        if occurrence.status == OccurrenceStatus.SCHEDULED
    ]
    first, last = occurrences[0], occurrences[-1]
    member = db.get(Membership, seeded["members"][0])
    other = db.get(Membership, seeded["members"][1])
    user = db.get(User, seeded["user_id"])

    # Чужой пропуск не должен попасть в личную статистику.
    attendance_service.mark(
        db,
        occurrence=first,
        member=other,
        status=AttendanceStatus.ABSENT,
        actor=user,
    )

    personal = attendance_service.subject_summary(
        db,
        seeded["group_id"],
        first.date,
        last.date,
        member_id=member.id,
    )
    assert personal
    expected: dict[int, int] = {}
    for occurrence in occurrences:
        if first.date <= occurrence.date <= last.date:
            subject_id = occurrence.lesson.subject_id
            expected[subject_id] = expected.get(subject_id, 0) + 1
    for item in personal:
        assert item["total"] == expected[item["id"]]
        assert item["absent"] == 0

    group_wide = attendance_service.subject_summary(
        db, seeded["group_id"], first.date, last.date
    )
    assert sum(item["absent"] for item in group_wide) == 1


def test_teacher_exclusion_skips_only_elective_pe(db, seeded):
    occurrences = [
        occurrence
        for occurrence in _occurrences(db, seeded["group_id"])
        if occurrence.status == OccurrenceStatus.SCHEDULED
    ]
    pe = [
        occurrence
        for occurrence in occurrences
        if occurrence.lesson.subject.name == "Физическая культура"
    ]
    elective = [
        occurrence for occurrence in pe if occurrence.lesson.teacher == "Факультатив"
    ]
    regular = [
        occurrence
        for occurrence in pe
        if occurrence.lesson.teacher == "Снитко Алина Николаевна"
    ]
    assert elective and regular

    subject_id = pe[0].lesson.subject_id
    member = db.get(Membership, seeded["members"][0])
    user = db.get(User, seeded["user_id"])
    target = elective[0]
    date_from, date_to = occurrences[0].date, occurrences[-1].date

    attendance_service.mark(
        db,
        occurrence=target,
        member=member,
        status=AttendanceStatus.ABSENT,
        actor=user,
    )
    before = next(
        item
        for item in attendance_service.summary(
            db, seeded["group_id"], date_from, date_to
        )
        if item.member.id == member.id
    )
    assert before.absent == 1

    attendance_service.set_teacher_excluded(
        db,
        group_id=seeded["group_id"],
        subject_id=subject_id,
        teacher="Факультатив",
        excluded=True,
        actor=user,
    )
    assert (subject_id, "Факультатив") in attendance_service.excluded_teacher_pairs(
        db, seeded["group_id"]
    )
    assert subject_id not in attendance_service.excluded_subject_ids(
        db, seeded["group_id"]
    )

    after = next(
        item
        for item in attendance_service.summary(
            db, seeded["group_id"], date_from, date_to
        )
        if item.member.id == member.id
    )
    # Ушли только пары «Факультатива», остальная физкультура на месте.
    assert after.absent == 0
    assert after.total == before.total - len(elective)

    # В журнале дня факультативных пар больше нет, обычные остаются.
    day_views = attendance_service.day_overview(
        db, seeded["group_id"], target.date
    )
    assert all(
        not (
            view.lesson.subject_id == subject_id
            and view.lesson.teacher == "Факультатив"
        )
        for view in day_views
    )
    same_day_regular = [o for o in regular if o.date == target.date]
    assert len(day_views) >= len(same_day_regular)

    with pytest.raises(ValueError):
        attendance_service.mark(
            db,
            occurrence=target,
            member=member,
            status=AttendanceStatus.PRESENT,
            actor=user,
        )

    # Повторное включение возвращает прежние счётчики.
    attendance_service.set_teacher_excluded(
        db,
        group_id=seeded["group_id"],
        subject_id=subject_id,
        teacher="Факультатив",
        excluded=False,
        actor=user,
    )
    again = next(
        item
        for item in attendance_service.summary(
            db, seeded["group_id"], date_from, date_to
        )
        if item.member.id == member.id
    )
    assert again.absent == before.absent
    assert again.total == before.total


def test_whole_subject_exclusion_clears_teacher_rules(db, seeded):
    subject = db.scalar(
        select(Subject).where(Subject.name == "Физическая культура")
    )
    assert subject is not None
    user = db.get(User, seeded["user_id"])

    attendance_service.set_teacher_excluded(
        db,
        group_id=seeded["group_id"],
        subject_id=subject.id,
        teacher="Факультатив",
        excluded=True,
        actor=user,
    )
    attendance_service.set_subject_excluded(
        db,
        group_id=seeded["group_id"],
        subject_id=subject.id,
        excluded=True,
        actor=user,
    )
    assert attendance_service.excluded_teacher_pairs(db, seeded["group_id"]) == set()
    assert subject.id in attendance_service.excluded_subject_ids(
        db, seeded["group_id"]
    )

    attendance_service.set_subject_excluded(
        db,
        group_id=seeded["group_id"],
        subject_id=subject.id,
        excluded=False,
        actor=user,
    )
    assert attendance_service.excluded_teacher_pairs(db, seeded["group_id"]) == set()


def test_excluded_subject_is_not_counted(db, seeded):
    occurrences = [
        occurrence
        for occurrence in _occurrences(db, seeded["group_id"])
        if occurrence.status == OccurrenceStatus.SCHEDULED
    ]
    info = next(
        occurrence
        for occurrence in occurrences
        if occurrence.lesson.subject.name == "Информационный час"
    )
    day = info.date
    same_day = [occurrence for occurrence in occurrences if occurrence.date == day]
    info_count = sum(
        1
        for occurrence in same_day
        if occurrence.lesson.subject_id == info.lesson.subject_id
    )
    member = db.get(Membership, seeded["members"][0])
    user = db.get(User, seeded["user_id"])
    group_id = seeded["group_id"]

    attendance_service.mark(
        db,
        occurrence=info,
        member=member,
        status=AttendanceStatus.ABSENT,
        actor=user,
    )
    before = next(
        item
        for item in attendance_service.summary(db, group_id, day, day)
        if item.member.id == member.id
    )
    assert before.absent == 1
    assert before.total == len(same_day)

    attendance_service.set_subject_excluded(
        db,
        group_id=group_id,
        subject_id=info.lesson.subject_id,
        excluded=True,
        actor=user,
    )

    after = next(
        item
        for item in attendance_service.summary(db, group_id, day, day)
        if item.member.id == member.id
    )
    assert after.absent == 0
    assert after.total == before.total - info_count

    # Пара остаётся в расписании, но в журнале её нет и отметить её нельзя.
    views = attendance_service.day_overview(db, group_id, day)
    assert all(view.lesson.subject_id != info.lesson.subject_id for view in views)
    with pytest.raises(ValueError):
        attendance_service.mark(
            db,
            occurrence=info,
            member=member,
            status=AttendanceStatus.ABSENT,
            actor=user,
        )

    names = [
        item["name"]
        for item in attendance_service.subject_summary(db, group_id, day, day)
    ]
    assert "Информационный час" not in names

    matrix = attendance_service.month_matrix(db, group_id, day.year, day.month)
    assert all(
        entry.subject != "Информационный час" for entry in matrix.paid_entries
    )

    # Повторное включение возвращает прежние счётчики: отметки не удалялись.
    attendance_service.set_subject_excluded(
        db,
        group_id=group_id,
        subject_id=info.lesson.subject_id,
        excluded=False,
        actor=user,
    )
    again = next(
        item
        for item in attendance_service.summary(db, group_id, day, day)
        if item.member.id == member.id
    )
    assert again.absent == before.absent
    assert again.total == before.total


def test_statement_without_period_acts_on_its_date(db, seeded):
    occurrences = [
        occurrence
        for occurrence in _occurrences(db, seeded["group_id"])
        if occurrence.status == OccurrenceStatus.SCHEDULED
    ]
    occurrence = occurrences[0]
    member = db.get(Membership, seeded["members"][0])
    user = db.get(User, seeded["user_id"])
    group = db.get(Group, seeded["group_id"])

    document = documents_service.create_document(
        db,
        group=group,
        author=user,
        type_=DocType.STATEMENT,
        title="Заявление",
        student_id=member.id,
        issued_at=occurrence.date,
        reason="Семейные обстоятельства",
    )

    # Заявление — сразу действующий факт, без «на рассмотрении» и одобрения.
    # Период не указан — значит, действует в день подачи, как раньше.
    assert document.status == DocStatus.ACTIVE
    assert document.valid_from == occurrence.date
    assert document.valid_to == occurrence.date
    assert document.valid_from_time is None
    assert document.valid_to_time is None

    same_day = [o for o in occurrences if o.date == occurrence.date]
    rows = db.scalars(
        select(Attendance).where(Attendance.document_id == document.id)
    ).all()
    assert {row.occurrence_id for row in rows} == {o.id for o in same_day}
    assert {row.status for row in rows} == {AttendanceStatus.EXCUSED}

    # На другие дни заявление не распространяется.
    later = {
        o.id for o in occurrences if o.date > occurrence.date
    }
    assert not ({row.occurrence_id for row in rows} & later)


def test_statement_period_excuses_every_day(db, seeded):
    """Заявление с периодом освобождает все дни периода, а не только первый."""
    occurrences = [
        occurrence
        for occurrence in _occurrences(db, seeded["group_id"])
        if occurrence.status == OccurrenceStatus.SCHEDULED
    ]
    days = sorted({occurrence.date for occurrence in occurrences})
    first, last = days[0], days[2]
    member = db.get(Membership, seeded["members"][0])
    user = db.get(User, seeded["user_id"])
    group = db.get(Group, seeded["group_id"])

    document = documents_service.create_document(
        db,
        group=group,
        author=user,
        type_=DocType.STATEMENT,
        title="Заявление",
        student_id=member.id,
        issued_at=first,
        valid_from=first,
        valid_to=last,
        reason="Семейные обстоятельства",
    )

    assert document.status == DocStatus.ACTIVE
    assert (document.valid_from, document.valid_to) == (first, last)

    expected = {o.id for o in occurrences if first <= o.date <= last}
    assert len({o.date for o in occurrences if first <= o.date <= last}) == 3
    rows = db.scalars(
        select(Attendance).where(Attendance.document_id == document.id)
    ).all()
    assert {row.occurrence_id for row in rows} == expected
    assert {row.status for row in rows} == {AttendanceStatus.EXCUSED}
    assert (document.meta or {}).get("excused_lessons") == len(expected)

    # За пределами периода заявление ничего не освобождает.
    outside = {
        o.id for o in occurrences if o.date < first or o.date > last
    }
    assert not ({row.occurrence_id for row in rows} & outside)
