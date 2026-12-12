from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import unquote

from sqlalchemy import select

from app.config import settings
from app.constants import OccurrenceStatus
from app.models import Lesson, LessonOccurrence, Membership, Subject
from app.security import sign_file_token
from app.services import attendance as attendance_service


def test_dashboard_renders(api_client):
    response = api_client.get("/")
    assert response.status_code == 200, response.text
    assert "Староста" in response.text
    assert "Пары сегодня" in response.text
    # Настройка учёта пропусков должна быть доступна старосте с главной.
    assert "Учёт пропусков" in response.text
    assert "#subjects" in response.text


def test_dashboard_hero_uses_member_subgroup(api_client, db, seeded, monkeypatch):
    fixed_day = date(2026, 9, 6)
    fixed_now = datetime(2026, 9, 6, 8, 0)
    monkeypatch.setattr("app.routers.web.today_local", lambda: fixed_day)
    monkeypatch.setattr("app.routers.web.now_local", lambda: fixed_now)

    staff = db.scalar(
        select(Membership).where(
            Membership.user_id == seeded["user_id"],
            Membership.group_id == seeded["group_id"],
        )
    )
    assert staff is not None
    staff.subgroup = 2

    own_subject = Subject(name="Пара второй подгруппы")
    other_subject = Subject(name="Пара первой подгруппы")
    db.add_all([own_subject, other_subject])
    db.flush()

    start, end = time(10, 5), time(11, 25)
    for subject, subgroup, key in (
        (other_subject, "1 группа", "test-subgroup-1"),
        (own_subject, "2 группа", "test-subgroup-2"),
    ):
        lesson = Lesson(
            group_id=seeded["group_id"],
            subject_id=subject.id,
            term=1,
            day_of_week=fixed_day.weekday(),
            start_time=start,
            end_time=end,
            kind="лаб.",
            room="101",
            teacher="Преподаватель",
            subgroup=subgroup,
            weeks=[],
            source_key=key,
            is_active=True,
        )
        db.add(lesson)
        db.flush()
        db.add(
            LessonOccurrence(
                lesson_id=lesson.id,
                group_id=seeded["group_id"],
                date=fixed_day,
                status=OccurrenceStatus.SCHEDULED,
            )
        )
    db.commit()

    page = api_client.get("/")
    assert page.status_code == 200, page.text
    hero = page.text.split('class="hero card"', 1)[1].split("</section>", 1)[0]
    assert "Пара второй подгруппы" in hero
    assert "Пара первой подгруппы" not in hero


def test_proxied_request_requires_telegram_auth(api_client):
    # Через туннель dev-режим не должен пускать кого угодно под старостой.
    response = api_client.get("/", headers={"cf-connecting-ip": "203.0.113.10"})
    assert response.status_code == 401, response.text
    assert "Telegram" in response.text
    # Страница ошибки должна сама обменять initData на сессию — иначе Mini App
    # через туннель упрётся в 401 и не загрузится.
    assert "/auth/telegram" in response.text


def test_schedule_page(api_client):
    response = api_client.get("/schedule")
    assert response.status_code == 200, response.text
    assert "Расписание" in response.text


def test_journal_page(api_client, seeded):
    response = api_client.get("/journal", params={"date": seeded["first_date"]})
    assert response.status_code == 200, response.text
    assert "Журнал" in response.text
    assert "Снять отметки за день" in response.text


def test_students_page_has_invite_code(api_client, seeded):
    response = api_client.get("/students")
    assert response.status_code == 200, response.text
    assert seeded["invite_code"] in response.text
    assert "Импорт студентов из Excel" in response.text


def test_documents_page_and_form(api_client):
    listing = api_client.get("/documents")
    assert listing.status_code == 200, listing.text
    assert "Документы" in listing.text
    # У документов нет статусов — фильтра по статусу быть не должно.
    assert 'name="status"' not in listing.text

    form = api_client.get("/documents/new", params={"type": "certificate"})
    assert form.status_code == 200, form.text
    assert "Справка" in form.text
    assert "Разрешение" not in form.text
    assert "Студент" in form.text

    statement = api_client.get("/documents/new", params={"type": "statement"})
    assert statement.status_code == 200, statement.text
    assert "Дата заявления" in statement.text
    assert "Действует с" in statement.text
    assert 'name="valid_from"' in statement.text
    assert 'name="valid_to"' in statement.text
    assert "На рассмотрении" not in statement.text
    assert "одобрение не требуется" in statement.text

    order = api_client.get("/documents/new", params={"type": "order"})
    assert order.status_code == 200, order.text
    number_input = re.search(r'<input name="number"[^>]*>', order.text)
    assert number_input is not None
    assert "required" not in number_input.group(0)


def test_documents_page_filters_by_month(api_client, seeded, monkeypatch):
    monkeypatch.setattr(
        "app.routers.web.today_local", lambda: date(2026, 10, 15)
    )

    def create(number: str, valid_from: str, valid_to: str) -> None:
        response = api_client.post(
            "/actions/documents/create",
            data={
                "group": seeded["group_id"],
                "type": "order",
                "number": number,
                "student_ids": seeded["members"][0],
                "issued_at": valid_from,
                "valid_from": valid_from,
                "valid_to": valid_to,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

    create("901", "2026-09-10", "2026-09-10")
    create("902", "2026-10-10", "2026-10-10")
    # Документ на два месяца виден в каждом из них.
    create("903", "2026-09-01", "2026-10-31")

    current = api_client.get("/documents")
    assert current.status_code == 200
    assert "№ 902" in current.text
    assert "№ 903" in current.text
    assert "№ 901" not in current.text

    september = api_client.get("/documents", params={"month": "2026-09"})
    assert september.status_code == 200
    assert "№ 901" in september.text
    assert "№ 903" in september.text
    assert "№ 902" not in september.text

    everything = api_client.get("/documents", params={"month": "all"})
    assert everything.status_code == 200
    assert "№ 901" in everything.text
    assert "№ 902" in everything.text
    assert "№ 903" in everything.text


def test_document_edit_page_and_action(api_client, seeded):
    first = seeded["first_date"]
    created = api_client.post(
        "/actions/documents/create",
        data={
            "group": seeded["group_id"],
            "type": "order",
            "student_ids": seeded["members"][0],
            "issued_at": first,
            "valid_from": first,
            "valid_to": first,
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    doc_id = int(created.headers["location"].split("?")[0].rstrip("/").split("/")[-1])

    edit_page = api_client.get(f"/documents/{doc_id}/edit")
    assert edit_page.status_code == 200, edit_page.text
    assert "Изменить документ" in edit_page.text
    assert 'name="number"' in edit_page.text
    assert 'name="valid_from_time"' in edit_page.text
    assert 'name="valid_to_time"' in edit_page.text

    updated = api_client.post(
        f"/actions/documents/{doc_id}/edit",
        data={
            "group": seeded["group_id"],
            "number": "777",
            "issued_at": first,
            "valid_from": first,
            "valid_to": first,
            "valid_from_time": "",
            "valid_to_time": "",
        },
        follow_redirects=False,
    )
    assert updated.status_code == 303

    detail = api_client.get(f"/documents/{doc_id}")
    assert detail.status_code == 200
    assert "777" in detail.text
    assert "Изменить даты, номер и время" in detail.text
    assert "Статус" not in detail.text


def test_web_attendance_form(api_client, seeded):
    page = api_client.get("/journal", params={"date": seeded["first_date"]})
    assert page.status_code == 200

    # Берём пару через API, чтобы не зависеть от порядка отрисовки.
    schedule = api_client.get(
        f"/api/groups/{seeded['group_id']}/schedule",
        params={"date": seeded["first_date"], "days": 1},
    ).json()
    occurrence = schedule["days"][0]["occurrences"][0]
    member_id = seeded["members"][0]

    response = api_client.post(
        "/actions/attendance/toggle",
        data={
            "occurrence_id": occurrence["id"],
            "member_id": member_id,
            "next": f"/journal?group={seeded['group_id']}&date={seeded['first_date']}",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "msg" in response.headers["location"]


def test_staff_can_move_and_restore_occurrence(api_client, seeded, session_factory):
    schedule = api_client.get(
        f"/api/groups/{seeded['group_id']}/schedule",
        params={"date": seeded["first_date"], "days": 1},
    ).json()
    occurrence_id = schedule["days"][0]["occurrences"][0]["id"]
    original = date.fromisoformat(seeded["first_date"])
    # Воскресенье: в шаблоне таких пар нет, конфликта по дате не будет.
    new_day = original + timedelta(days=120)
    new_day += timedelta(days=(6 - new_day.weekday()) % 7)

    response = api_client.post(
        f"/actions/occurrences/{occurrence_id}/move",
        data={
            "group": seeded["group_id"],
            "next": f"/schedule?group={seeded['group_id']}",
            "date": new_day.isoformat(),
            "start_time": "10:00",
            "end_time": "11:30",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "msg" in response.headers["location"]

    with session_factory() as db:
        occurrence = db.get(LessonOccurrence, occurrence_id)
        assert occurrence.date == new_day
        assert occurrence.status == OccurrenceStatus.MOVED
        assert occurrence.start_time == time(10, 0)
        assert occurrence.end_time == time(11, 30)

    # На новой дате пара видна, на исходной — пометка о переносе.
    page = api_client.get(
        "/schedule",
        params={"group": seeded["group_id"], "date": new_day.isoformat()},
    )
    assert page.status_code == 200
    assert "перенесена с" in page.text
    page = api_client.get(
        "/schedule",
        params={"group": seeded["group_id"], "date": original.isoformat()},
    )
    assert page.status_code == 200
    assert "Перенесена на" in page.text
    page = api_client.get(
        "/journal",
        params={"group": seeded["group_id"], "date": original.isoformat()},
    )
    assert page.status_code == 200
    assert "перенесена на" in page.text

    response = api_client.post(
        f"/actions/occurrences/{occurrence_id}/restore",
        data={
            "group": seeded["group_id"],
            "next": f"/schedule?group={seeded['group_id']}",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    with session_factory() as db:
        occurrence = db.get(LessonOccurrence, occurrence_id)
        assert occurrence.date == original
        assert occurrence.status == OccurrenceStatus.SCHEDULED
        assert occurrence.moved_from_date is None


def test_reports_page_has_month_vedomosti(api_client):
    response = api_client.get("/reports")
    assert response.status_code == 200, response.text
    assert "Ведомость учета учебных часов" in response.text
    assert "Ведомость учета платных отработок" in response.text
    assert "/reports/propuski.docx" in response.text
    assert "/reports/paid.docx" in response.text
    assert "token=" in response.text


def test_reports_page_lets_choose_any_month(api_client):
    # Даже в начале нового месяца можно открыть ведомость за прошедший:
    # месяц выбирается списком, а не только текущим.
    response = api_client.get("/reports", params={"month": "2026-09"})
    assert response.status_code == 200, response.text
    assert "Сентябрь 2026" in response.text
    assert "01.09.2026" in response.text
    assert "30.09.2026" in response.text
    assert 'name="month"' in response.text
    assert "month=2026-09" in response.text
    # В списке есть и соседние месяцы, за которые есть пары.
    assert "Октябрь 2026" in response.text


def test_reports_docx_for_chosen_month(api_client):
    response = api_client.get("/reports/propuski.docx", params={"month": "2026-09"})
    assert response.status_code == 200, response.text
    assert response.content[:2] == b"PK"
    disposition = unquote(response.headers["content-disposition"])
    assert "Сентябрь 2026" in disposition

    response = api_client.get("/reports/paid.docx", params={"month": "2026-09"})
    assert response.status_code == 200, response.text
    assert response.content[:2] == b"PK"
    disposition = unquote(response.headers["content-disposition"])
    assert "Сентябрь 2026" in disposition


def test_reports_docx_opens_with_token_without_cookie(client, seeded, monkeypatch):
    # Mini App открывает файл в системном браузере, где cookie нет.
    monkeypatch.setattr(settings, "dev_mode", False)
    token = sign_file_token(user_id=seeded["user_id"], group_id=seeded["group_id"])

    for name in ("propuski", "paid"):
        response = client.get(
            f"/reports/{name}.docx",
            params={"group": seeded["group_id"], "token": token},
        )
        assert response.status_code == 200, response.text
        assert response.content[:2] == b"PK"


def test_reports_docx_token_wins_over_dev_user_without_group(
    client, seeded, monkeypatch
):
    # Локальный dev-вход не должен перекрывать подписанную ссылку: иначе
    # скачивание из системного браузера отвечает 404, хотя токен валиден.
    monkeypatch.setattr(settings, "dev_telegram_id", 999000111)
    token = sign_file_token(user_id=seeded["user_id"], group_id=seeded["group_id"])

    response = client.get(
        "/reports/propuski.docx",
        params={
            "group": seeded["group_id"],
            "month": "2026-09",
            "token": token,
        },
    )
    assert response.status_code == 200, response.text
    assert response.content[:2] == b"PK"


def test_reports_docx_rejects_broken_token(client, seeded, monkeypatch):
    monkeypatch.setattr(settings, "dev_mode", False)

    response = client.get(
        "/reports/propuski.docx",
        params={"group": seeded["group_id"], "token": "1.1.9999999999.bad"},
    )
    assert response.status_code == 401


def test_staff_can_rename_student(api_client, seeded):
    member_id = seeded["members"][0]
    response = api_client.post(
        f"/actions/students/{member_id}/update",
        data={
            "group": seeded["group_id"],
            "full_name": "Иванова Анна Петровна",
            "role": "student",
            "status": "active",
            "funding": "budget",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    page = api_client.get("/students")
    assert "Иванова Анна Петровна" in page.text


def test_rename_rejects_duplicate_name(api_client, seeded):
    first, second = seeded["members"][0], seeded["members"][1]
    response = api_client.post(
        f"/actions/students/{second}/update",
        data={
            "group": seeded["group_id"],
            "full_name": "Иванова Анна Сергеевна",
            "role": "student",
            "status": "active",
            "funding": "budget",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "err" in response.headers["location"]
    page = api_client.get("/students")
    assert "уже есть в группе" not in page.text  # ошибка показывается один раз
    assert first != second


def test_reports_docx_download(api_client):
    response = api_client.get("/reports/propuski.docx")
    assert response.status_code == 200
    assert response.content[:2] == b"PK"
    assert "wordprocessingml" in response.headers["content-type"]

    response = api_client.get("/reports/paid.docx")
    assert response.status_code == 200
    assert response.content[:2] == b"PK"


def test_stats_csv(api_client):
    response = api_client.get("/stats.csv")
    assert response.status_code == 200
    assert "text/csv" in response.headers["content-type"]
    assert "Студент" in response.text


def test_404_page(api_client):
    response = api_client.get("/documents/999999")
    assert response.status_code == 404
    assert "не найдена" in response.text.lower()


def test_demo_action_removed(client):
    """Демо-группа убрана совсем: публичного маршрута больше нет."""
    response = client.post("/actions/demo")
    assert response.status_code == 404


def test_attendance_action_targets_group_from_form(api_client, seeded, session_factory):
    """У пользователя две группы: действие должно применяться к выбранной в форме."""
    from app.db import get_db  # noqa: F401
    from app.models import User
    from app.services import groups as groups_service
    from app.services.polessu import load_payload_file
    from app.services.schedule_sync import import_parsed

    root = Path(__file__).resolve().parent.parent

    with session_factory() as db:
        user = db.get(User, seeded["user_id"])
        second, _membership = groups_service.create_group(
            db, user=user, code="24ИТ-1", name="24ИТ-1 (тест)"
        )
        student = groups_service.add_member(
            db, group=second, full_name="Петров Пётр Петрович", actor=user
        )
        parsed = load_payload_file(
            root / "app" / "fixtures" / "schedule_24it2_term1.json"
        )
        import_parsed(db, second, 1, parsed, actor=user)
        second_id = second.id
        student_id = student.id

    schedule = api_client.get(
        f"/api/groups/{second_id}/schedule",
        params={"date": seeded["first_date"], "days": 1},
    ).json()
    occurrence = schedule["days"][0]["occurrences"][0]

    response = api_client.post(
        "/actions/attendance/toggle",
        data={
            "group": str(second_id),
            "occurrence_id": occurrence["id"],
            "member_id": student_id,
            "next": f"/journal?group={second_id}&date={seeded['first_date']}",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "err=" not in response.headers["location"]

    journal = api_client.get(
        f"/api/groups/{second_id}/journal", params={"date": seeded["first_date"]}
    ).json()
    target = next(
        o for o in journal["occurrences"] if o["occurrence_id"] == occurrence["id"]
    )
    entry = next(e for e in target["entries"] if e["member_id"] == student_id)
    assert entry["status"] == "absent"


def test_student_sees_only_personal_stats_and_no_documents(
    client, seeded, session_factory
):
    from app.constants import MemberStatus, Role
    from app.models import Membership
    from app.services.groups import ensure_user

    telegram_id = 555001
    with session_factory() as db:
        user = ensure_user(
            db, telegram_id=telegram_id, full_name="Студент Тестовый"
        )
        membership = Membership(
            group_id=seeded["group_id"],
            user_id=user.id,
            full_name="Студент Тестовый",
            role=Role.STUDENT,
            status=MemberStatus.ACTIVE,
        )
        db.add(membership)
        db.commit()
        own_name = membership.full_name
        others = [
            db.get(Membership, member_id).full_name
            for member_id in seeded["members"]
        ]

    headers = {"x-telegram-id": str(telegram_id)}
    page = client.get("/stats", headers=headers)
    assert page.status_code == 200, page.text
    assert own_name in page.text
    assert all(name not in page.text for name in others)
    assert "Моя статистика" in page.text
    assert "/documents" not in page.text

    documents = client.get("/documents", headers=headers, follow_redirects=False)
    assert documents.status_code == 303
    assert "/stats" in documents.headers["location"]
    assert "err=" in documents.headers["location"]

    students = client.get("/students", headers=headers, follow_redirects=False)
    assert students.status_code == 303
    assert "/stats" in students.headers["location"]

    csv_response = client.get("/stats.csv", headers=headers)
    assert csv_response.status_code == 200
    assert own_name in csv_response.text
    assert all(name not in csv_response.text for name in others)


def test_student_dashboard_shows_absences_and_warning(
    client, seeded, session_factory, monkeypatch
):
    from app.constants import AttendanceStatus, MemberStatus, Role
    from app.models import Membership, User
    from app.services.groups import ensure_user

    telegram_id = 555002
    with session_factory() as db:
        user = ensure_user(
            db, telegram_id=telegram_id, full_name="Пропускающий Студент"
        )
        membership = Membership(
            group_id=seeded["group_id"],
            user_id=user.id,
            full_name="Пропускающий Студент",
            role=Role.STUDENT,
            status=MemberStatus.ACTIVE,
        )
        db.add(membership)
        db.flush()

        occurrences = list(
            db.scalars(
                select(LessonOccurrence)
                .where(
                    LessonOccurrence.group_id == seeded["group_id"],
                    LessonOccurrence.status == OccurrenceStatus.SCHEDULED,
                )
                .order_by(LessonOccurrence.date, LessonOccurrence.id)
            ).all()
        )
        first = occurrences[0]
        same_month = [
            occurrence
            for occurrence in occurrences
            if (occurrence.date.year, occurrence.date.month)
            == (first.date.year, first.date.month)
        ][:3]
        actor = db.get(User, seeded["user_id"])
        for occurrence in same_month:
            attendance_service.mark(
                db,
                occurrence=occurrence,
                member=membership,
                status=AttendanceStatus.ABSENT,
                actor=actor,
            )
        db.commit()
        subject_name = same_month[0].lesson.subject.name
        fixed_day = first.date

    monkeypatch.setattr("app.routers.web.today_local", lambda: fixed_day)
    monkeypatch.setattr(
        "app.routers.web.now_local",
        lambda: datetime.combine(fixed_day, datetime.min.time()),
    )

    page = client.get("/", headers={"x-telegram-id": str(telegram_id)})
    assert page.status_code == 200, page.text
    assert "Много пропусков" in page.text
    assert "Мои пропуски" in page.text
    assert subject_name in page.text
    assert f"{attendance_service.HOURS_PER_LESSON * 3} ч" in page.text


def test_staff_can_exclude_only_elective_teacher(api_client, seeded, session_factory):
    """Физкультура-факультатив исключается отдельно от основного потока."""
    with session_factory() as db:
        subject = db.scalar(
            select(Subject).where(Subject.name == "Физическая культура")
        )
        assert subject is not None
        subject_id = subject.id

    page = api_client.get("/students")
    assert page.status_code == 200
    assert "Факультатив" in page.text
    assert "Снитко Алина Николаевна" in page.text

    response = api_client.post(
        f"/actions/subjects/{subject_id}/teachers/exclusion",
        data={
            "group": seeded["group_id"],
            "teacher": "Факультатив",
            "excluded": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "msg" in response.headers["location"]

    with session_factory() as db:
        pairs = attendance_service.excluded_teacher_pairs(db, seeded["group_id"])
        assert (subject_id, "Факультатив") in pairs
        # Сам предмет не исключён: обычная физкультура продолжает учитываться.
        assert subject_id not in attendance_service.excluded_subject_ids(
            db, seeded["group_id"]
        )

    page = api_client.get("/students")
    assert page.status_code == 200
    assert "не учитывается" in page.text
    assert "Факультатив" in page.text

    response = api_client.post(
        f"/actions/subjects/{subject_id}/teachers/exclusion",
        data={
            "group": seeded["group_id"],
            "teacher": "Факультатив",
            "excluded": "0",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory() as db:
        assert attendance_service.excluded_teacher_pairs(
            db, seeded["group_id"]
        ) == set()


def test_staff_can_exclude_subject_from_absence(api_client, seeded, session_factory):
    from app.models import User
    from app.services import groups as groups_service

    with session_factory() as db:
        subject = db.scalar(
            select(Subject).where(Subject.name == "Информационный час")
        )
        assert subject is not None
        subject_id = subject.id
        user = db.get(User, seeded["user_id"])
        other, _ = groups_service.create_group(
            db, user=user, code="24ИТ-8", name="24ИТ-8 (тест)"
        )
        other_id = other.id

    response = api_client.post(
        f"/actions/subjects/{subject_id}/exclusion",
        data={"group": seeded["group_id"], "excluded": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "msg" in response.headers["location"]

    with session_factory() as db:
        assert subject_id in attendance_service.excluded_subject_ids(
            db, seeded["group_id"]
        )
        # У каждой группы своя настройка: соседняя группа не затронута.
        assert attendance_service.excluded_subject_ids(db, other_id) == set()

    page = api_client.get("/students")
    assert page.status_code == 200
    assert "Информационный час" in page.text
    assert "весь предмет" in page.text

    response = api_client.post(
        f"/actions/subjects/{subject_id}/exclusion",
        data={"group": seeded["group_id"], "excluded": "0"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory() as db:
        assert subject_id not in attendance_service.excluded_subject_ids(
            db, seeded["group_id"]
        )

