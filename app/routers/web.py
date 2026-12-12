from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from ..config import settings
from ..constants import (
    AttendanceStatus,
    DocType,
    OccurrenceStatus,
    Role,
)
from ..deps import CurrentUser, DbSession, OptionalUser
from ..models import Document, LessonOccurrence, Membership, User
from ..security import (
    MARKER_COOKIE,
    SESSION_COOKIE,
    SESSION_TTL,
    session_secret,
    sign_file_token,
    sign_session,
    user_from_init_data,
    validate_init_data,
    verify_file_token,
)
from ..services import attendance as attendance_service
from ..services import audit, schedule_sync
from ..services import documents as documents_service
from ..services import group_db as group_db_service
from ..services import groups as groups_service
from ..services import notify as notify_service
from ..services import schedule as schedule_service
from ..services import students_import as students_import_service
from ..services import vedomosti as vedomosti_service
from ..utils import (
    format_date,
    format_period,
    lesson_fits_member,
    now_local,
    parse_date,
    parse_int,
    today_local,
)
from ..web import WebContext, build_context, render

router = APIRouter(include_in_schema=False)


def _safe_next(value: str | None, fallback: str = "/") -> str:
    """Разрешает только локальный путь без перехода на чужой сайт.

    «/\\evil.com» и «//evil.com» браузер понимает как внешний адрес, поэтому
    такие значения и управляющие символы отбрасываем.
    """
    if not value:
        return fallback
    value = value.strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return fallback
    if any(char in value for char in "\r\n\t"):
        return fallback
    return value


def _redirect(url: str, *, msg: str | None = None, err: str | None = None) -> RedirectResponse:
    if msg or err:
        params = {}
        if msg:
            params["msg"] = msg
        if err:
            params["err"] = err
        url = f"{url}{'&' if '?' in url else '?'}{urlencode(params)}"
    return RedirectResponse(url, status_code=303)


def _form_next(form, fallback: str) -> str:
    return _safe_next(form.get("next"), fallback)


def _form_group_id(form) -> int | None:
    """Группа из скрытого поля формы: без него build_context возьмёт первую."""
    raw = str(form.get("group") or "")
    return int(raw) if raw.isdigit() else None


def _form_subgroup(form) -> int | None:
    """Подгруппа из формы: пусто/0 — не указана, иначе только 1 или 2."""
    raw = str(form.get("subgroup") or "").strip()
    if not raw or raw == "0":
        return None
    if raw not in ("1", "2"):
        raise ValueError("Подгруппа может быть 1 или 2")
    return int(raw)


def _back(fallback: str, ctx) -> str:
    return f"{fallback}?group={ctx.group.id}" if ctx.group else fallback


def _ensure_staff(ctx) -> bool:
    return bool(ctx.is_staff)


def _parse_month(value: str | None, fallback: date | None = None) -> tuple[int, int]:
    base = fallback or today_local()
    if value:
        for fmt in ("%Y-%m", "%m.%Y"):
            try:
                parsed = datetime.strptime(value, fmt)
                return parsed.year, parsed.month
            except ValueError:
                continue
        # «2026-10» уже покрыт; на всякий случай принимаем только год-месяц.
        parts = value.replace(".", "-").split("-")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            year, month = int(parts[0]), int(parts[1])
            if 1 <= year <= 9999 and 1 <= month <= 12:
                return year, month
    return base.year, base.month


def _month_value(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def _parse_time(value):
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    return None


def _docx_response(data: bytes, filename: str) -> Response:
    return Response(
        content=data,
        media_type=(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ),
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"report.docx\"; "
                f"filename*=UTF-8''{quote(filename)}"
            )
        },
    )


@router.get("/")
def dashboard(request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="dashboard")
    if ctx.group is None:
        return render(request, "onboarding.html", ctx)

    today = today_local()
    term = schedule_service.terms_for_date(db, ctx.group, today)
    ctx.term = term
    weeks = schedule_service.list_weeks(db, ctx.group.id, term)
    week = schedule_service.week_for_date(weeks, today)

    views = attendance_service.day_overview(db, ctx.group.id, today, terms=term)
    own = ctx.membership
    # «Ближайшая пара» — личная: студент подгруппы 2 не должен видеть пару
    # подгруппы 1, даже если она стоит в то же время и идёт первой по списку.
    personal_views = (
        [view for view in views if view.applies(own)] if own is not None else views
    )
    now = now_local().time()
    upcoming = [
        view
        for view in personal_views
        if view.occurrence.status != OccurrenceStatus.CANCELLED
        and view.occurrence.end_time >= now
    ]
    tomorrow = today + timedelta(days=1)
    tomorrow_lessons = [
        o
        for o in schedule_service.list_day(db, ctx.group.id, tomorrow)
        if (o.lesson.term == term or o.status == OccurrenceStatus.MOVED)
        and o.status != OccurrenceStatus.CANCELLED
        and (
            ctx.is_staff
            or own is None
            or lesson_fits_member(o.lesson.subgroup, own.subgroup)
        )
    ]
    # Студенту показываем только пары его подгруппы; старосте — всю группу,
    # чтобы он видел обе подгруппы для отметок.
    visible_views = views if ctx.is_staff else personal_views

    month_start = today.replace(day=1)
    stats = attendance_service.summary(db, ctx.group.id, month_start, today)
    if ctx.is_staff:
        totals = attendance_service.totals(stats)
        members_count = len(stats)
    else:
        own = next(
            (item for item in stats if item.member.id == ctx.membership.id), None
        )
        totals = attendance_service.totals([own] if own else [])
        members_count = 0

    # Часы считаем по тому же месяцу, что и проценты: одна пара = 2 учебных
    # часа. Предупреждение показываем и старосте, и самому студенту.
    month_hours = attendance_service.month_matrix(
        db, ctx.group.id, today.year, today.month
    )
    warning_hours = settings.absence_warning_hours
    hour_warnings = (
        attendance_service.hour_warnings(month_hours.students, warning_hours)
        if ctx.is_staff
        else []
    )
    my_hours = None
    my_absences: list = []
    my_absences_more = 0
    my_warning = False
    if ctx.membership is not None and not ctx.is_staff:
        my_hours = next(
            (
                item
                for item in month_hours.students
                if item.member.id == ctx.membership.id
            ),
            None,
        )
        my_warning = bool(
            warning_hours > 0
            and my_hours
            and my_hours.absent_hours >= warning_hours
        )
        all_absences = attendance_service.member_absences(
            db,
            ctx.group.id,
            ctx.membership.id,
            month_start,
            today,
        )
        my_absences = all_absences[:12]
        my_absences_more = max(0, len(all_absences) - len(my_absences))

    doc_counts = (
        documents_service.counts_by_type(db, ctx.group.id) if ctx.is_staff else {}
    )

    return render(
        request,
        "dashboard.html",
        ctx,
        today=today,
        tomorrow=tomorrow,
        term=term,
        week=week,
        views=visible_views,
        upcoming=upcoming,
        tomorrow_lessons=tomorrow_lessons,
        stats=stats,
        totals=totals,
        members_count=members_count,
        doc_counts=doc_counts,
        last_sync=attendance_service.last_sync_info(db, ctx.group.id, term),
        now=now_local(),
        warning_hours=warning_hours,
        hour_warnings=hour_warnings,
        my_hours=my_hours,
        my_absences=my_absences,
        my_absences_more=my_absences_more,
        my_warning=my_warning,
        month_start=month_start,
    )


@router.get("/schedule")
def schedule_page(request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="schedule")
    if ctx.group is None:
        return render(request, "onboarding.html", ctx)

    today = today_local()
    day = parse_date(request.query_params.get("date"), today)
    term = parse_int(request.query_params.get("term"))
    if term not in (1, 2):
        term = schedule_service.terms_for_date(db, ctx.group, day)
    ctx.term = term

    start, end, grouped = schedule_service.list_week(db, ctx.group.id, day)
    weeks = schedule_service.list_weeks(db, ctx.group.id, term)
    week = schedule_service.week_for_date(weeks, day)
    # Пары, перенесённые с этой недели на другие дни: на исходной дате
    # показываем пометку, чтобы не казалось, что пара пропала.
    moved_from: dict[date, list] = {
        start + timedelta(days=offset): [] for offset in range(7)
    }
    for occurrence in schedule_service.moved_out(db, ctx.group.id, start, end):
        if occurrence.moved_from_date in moved_from:
            moved_from[occurrence.moved_from_date].append(occurrence)
    days = [
        {
            "date": start + timedelta(days=offset),
            "lessons": [
                o
                for o in grouped[start + timedelta(days=offset)]
                if (o.lesson.term == term or o.status == OccurrenceStatus.MOVED)
                and o.status != OccurrenceStatus.CANCELLED
            ],
            "moved_out": moved_from[start + timedelta(days=offset)],
        }
        for offset in range(7)
    ]

    term_options = []
    for value in (1, 2):
        term_weeks = schedule_service.list_weeks(db, ctx.group.id, value)
        if term_weeks:
            term_options.append(
                {
                    "term": value,
                    "start": term_weeks[0]["start"],
                    "end": term_weeks[-1]["end"],
                }
            )

    return render(
        request,
        "schedule.html",
        ctx,
        day=day,
        start=start,
        end=end,
        days=days,
        week=week,
        weeks=weeks,
        today=today,
        term=term,
        term_options=term_options,
        prev_week=day - timedelta(days=7),
        next_week=day + timedelta(days=7),
        last_sync=attendance_service.last_sync_info(db, ctx.group.id, term),
    )


@router.get("/journal")
def journal_page(request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="journal")
    if ctx.group is None:
        return render(request, "onboarding.html", ctx)

    today = today_local()
    day = parse_date(request.query_params.get("date"), today)
    term = parse_int(request.query_params.get("term"))
    if term not in (1, 2):
        term = schedule_service.terms_for_date(db, ctx.group, day)
    ctx.term = term

    views = attendance_service.day_overview(db, ctx.group.id, day, terms=term)
    roster = attendance_service.roster(db, ctx.group.id)
    moved_out = [
        occurrence
        for occurrence in schedule_service.moved_out(db, ctx.group.id, day, day)
        if occurrence.lesson.term == term
    ]

    return render(
        request,
        "journal.html",
        ctx,
        day=day,
        views=views,
        roster=roster,
        prev_day=day - timedelta(days=1),
        next_day=day + timedelta(days=1),
        today=today,
        moved_out=moved_out,
        exclusion_notes=attendance_service.exclusion_notes(db, ctx.group.id),
    )


@router.get("/students")
def students_page(request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="students")
    if ctx.group is None:
        return render(request, "onboarding.html", ctx)
    if not _ensure_staff(ctx):
        return _redirect(
            _back("/stats", ctx),
            err="Раздел «Студенты» доступен старосте и заместителю",
        )

    today = today_local()
    month_start = today.replace(day=1)
    stats = attendance_service.summary(db, ctx.group.id, month_start, today)
    stats_by_member = {item.member.id: item for item in stats}
    members = groups_service.group_members(db, ctx.group.id)
    pending_members = [member for member in members if member.needs_review]
    # Кого можно привязать к заявке: студенты, заведённые вручную без Telegram.
    link_candidates = [
        member
        for member in members
        if member.user_id is None and not member.needs_review
    ]

    return render(
        request,
        "students.html",
        ctx,
        members=members,
        stats_by_member=stats_by_member,
        month_start=month_start,
        today=today,
        pending_members=pending_members,
        link_candidates=link_candidates,
        db_token=sign_file_token(user_id=user.id, group_id=ctx.group.id),
        subject_groups=attendance_service.group_subject_teachers(db, ctx.group.id),
        excluded_subject_ids=attendance_service.excluded_subject_ids(db, ctx.group.id),
        excluded_teacher_pairs=attendance_service.excluded_teacher_pairs(
            db, ctx.group.id
        ),
    )


@router.get("/documents")
def documents_page(request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="documents")
    if ctx.group is None:
        return render(request, "onboarding.html", ctx)
    if not _ensure_staff(ctx):
        return _redirect(
            _back("/stats", ctx),
            err="Документы доступны старосте и заместителю",
        )

    type_ = request.query_params.get("type")
    if type_ not in DocType.ALL:
        type_ = None

    today = today_local()
    month_param = (request.query_params.get("month") or "").strip()
    show_all_months = month_param == "all"
    if show_all_months:
        year, month = today.year, today.month
        date_from = date_to = None
    else:
        year, month = _parse_month(month_param or None, today)
        date_from = date(year, month, 1)
        if month == 12:
            date_to = date(year + 1, 1, 1) - timedelta(days=1)
        else:
            date_to = date(year, month + 1, 1) - timedelta(days=1)

    items = documents_service.list_documents(
        db,
        ctx.group.id,
        type_=type_,
        date_from=date_from,
        date_to=date_to,
    )
    counts = documents_service.counts_by_type(
        db, ctx.group.id, date_from=date_from, date_to=date_to
    )

    # Месяцы для выбора: месяцы с парами и месяцы, которые задевают документы.
    month_keys = {
        (year, month),
        (today.year, today.month),
        *attendance_service.available_months(db, ctx.group.id),
        *documents_service.months_with_documents(db, ctx.group.id),
    }
    month_options = [
        {
            "value": _month_value(item_year, item_month),
            "label": f"{vedomosti_service.RU_MONTHS_NOM[item_month - 1]} {item_year}",
        }
        for item_year, item_month in sorted(month_keys, reverse=True)
    ]

    return render(
        request,
        "documents.html",
        ctx,
        items=items,
        counts=counts,
        selected_type=type_,
        month_value=_month_value(year, month),
        month_query="all" if show_all_months else _month_value(year, month),
        month_label=f"{vedomosti_service.RU_MONTHS_NOM[month - 1]} {year}",
        month_options=month_options,
        show_all_months=show_all_months,
    )


@router.get("/documents/new")
def document_new(request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="documents")
    if ctx.group is None:
        return render(request, "onboarding.html", ctx)
    if not _ensure_staff(ctx):
        return _redirect(
            _back("/stats", ctx),
            err="Создавать документы может староста или заместитель",
        )

    type_ = request.query_params.get("type", DocType.ORDER)
    if type_ not in DocType.ALL:
        type_ = DocType.ORDER
    students = attendance_service.roster(db, ctx.group.id)
    return render(
        request,
        "document_form.html",
        ctx,
        type_=type_,
        students=students,
        today=today_local(),
    )


@router.get("/documents/{doc_id}")
def document_detail(doc_id: int, request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="documents")
    if ctx.group is None:
        return render(request, "onboarding.html", ctx)
    if not _ensure_staff(ctx):
        return _redirect(
            _back("/stats", ctx),
            err="Документы доступны старосте и заместителю",
        )

    document = db.get(Document, doc_id)
    if document is None or document.group_id != ctx.group.id:
        raise HTTPException(status_code=404, detail="Документ не найден")

    student = db.get(Membership, document.student_id) if document.student_id else None
    students = list(document.students) or ([student] if student else [])
    excused_count = (document.meta or {}).get("excused_lessons")

    return render(
        request,
        "document_detail.html",
        ctx,
        document=document,
        student=student,
        students=students,
        excused_count=excused_count,
    )


@router.get("/documents/{doc_id}/edit")
def document_edit(doc_id: int, request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="documents")
    if ctx.group is None:
        return render(request, "onboarding.html", ctx)
    if not _ensure_staff(ctx):
        return _redirect(
            _back("/stats", ctx),
            err="Изменять документы может староста или заместитель",
        )

    document = db.get(Document, doc_id)
    if document is None or document.group_id != ctx.group.id:
        raise HTTPException(status_code=404, detail="Документ не найден")

    return render(request, "document_edit.html", ctx, document=document)


@router.get("/files/{doc_id}")
def document_file(doc_id: int, request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="documents")
    if ctx.group is None:
        raise HTTPException(status_code=404)
    if not _ensure_staff(ctx):
        raise HTTPException(status_code=403, detail="Документы доступны старосте и заместителю")
    document = db.get(Document, doc_id)
    if document is None or document.group_id != ctx.group.id:
        raise HTTPException(status_code=404, detail="Документ не найден")
    data = documents_service.read_file(db, document)
    if data is None:
        raise HTTPException(status_code=404, detail="Файл не прикреплён")
    return documents_service.file_response(document, data)


@router.get("/stats")
def stats_page(request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="stats")
    if ctx.group is None:
        return render(request, "onboarding.html", ctx)

    today = today_local()
    date_from = parse_date(request.query_params.get("from"), today.replace(day=1))
    date_to = parse_date(request.query_params.get("to"), today)
    if date_from > date_to:
        date_from, date_to = date_to, date_from

    # Студент видит только свою статистику, староста и зам — всю группу.
    personal_id = None if ctx.is_staff else ctx.membership.id
    stats = attendance_service.summary(db, ctx.group.id, date_from, date_to)
    if personal_id is not None:
        stats = [item for item in stats if item.member.id == personal_id]
    totals = attendance_service.totals(stats)
    subjects = attendance_service.subject_summary(
        db, ctx.group.id, date_from, date_to, member_id=personal_id
    )

    absences = []
    personal_absent_hours = 0
    personal_excused_hours = 0
    personal_warning = False
    if personal_id is not None:
        absences = attendance_service.member_absences(
            db, ctx.group.id, personal_id, date_from, date_to
        )
        for entry in absences:
            if entry.status == AttendanceStatus.EXCUSED:
                personal_excused_hours += entry.hours
            else:
                personal_absent_hours += entry.hours
        personal_warning = bool(
            settings.absence_warning_hours > 0
            and personal_absent_hours >= settings.absence_warning_hours
        )

    return render(
        request,
        "stats.html",
        ctx,
        stats=stats,
        totals=totals,
        subjects=subjects,
        date_from=date_from,
        date_to=date_to,
        today=today,
        exclusion_notes=attendance_service.exclusion_notes(db, ctx.group.id),
        absences=absences,
        personal_absent_hours=personal_absent_hours,
        personal_excused_hours=personal_excused_hours,
        personal_warning=personal_warning,
        warning_hours=settings.absence_warning_hours,
    )


@router.get("/stats.csv")
def stats_csv(request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="stats")
    if ctx.group is None:
        raise HTTPException(status_code=404)

    today = today_local()
    date_from = parse_date(request.query_params.get("from"), today.replace(day=1))
    date_to = parse_date(request.query_params.get("to"), today)
    if date_from > date_to:
        date_from, date_to = date_to, date_from
    personal_id = None if ctx.is_staff else ctx.membership.id
    stats = attendance_service.summary(db, ctx.group.id, date_from, date_to)
    if personal_id is not None:
        stats = [item for item in stats if item.member.id == personal_id]
    subjects = attendance_service.subject_summary(
        db, ctx.group.id, date_from, date_to, member_id=personal_id
    )

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    if ctx.is_staff:
        writer.writerow([f"Посещаемость группы {ctx.group.code}"])
    else:
        writer.writerow([f"Моя посещаемость · {ctx.membership.full_name}"])
    writer.writerow([f"Период: {format_period(date_from, date_to)}"])
    writer.writerow([])
    writer.writerow(
        ["Студент", "Был", "Не был", "Уважительная", "Посещаемость, %"]
    )
    for item in stats:
        writer.writerow(
            [
                item.member.full_name,
                item.present,
                item.absent,
                item.excused,
                item.percent if item.percent is not None else "",
            ]
        )
    writer.writerow([])
    writer.writerow(["Предмет", "Всего отметок", "Посещено", "Пропущено", "Уважительных", "%"])
    for subject in subjects:
        writer.writerow(
            [
                subject["name"],
                subject["total"],
                subject["attended"],
                subject["absent"],
                subject["excused"],
                subject["percent"] if subject["percent"] is not None else "",
            ]
        )

    content = "\ufeff" + buffer.getvalue()
    filename = f"attendance_{date_from.isoformat()}_{date_to.isoformat()}.csv"
    return Response(
        content=content.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/reports")
def reports_page(request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="reports")
    if ctx.group is None:
        return render(request, "onboarding.html", ctx)
    if not _ensure_staff(ctx):
        return _redirect(
            f"/?group={ctx.group.id}",
            err="Ведомости доступны старосте и заместителю",
        )

    today = today_local()
    year, month = _parse_month(request.query_params.get("month"), today)
    report = vedomosti_service.propuski_report(db, ctx.group, year, month)
    paid = vedomosti_service.paid_report(db, ctx.group, year, month)
    warning_hours = settings.absence_warning_hours
    hour_warnings = attendance_service.hour_warnings(
        report.students, warning_hours
    )

    # Список месяцев: все, за которые в группе есть пары, плюс текущий и
    # выбранный. Так ведомость можно скачать за любой месяц в любую дату.
    month_keys = {
        (year, month),
        (today.year, today.month),
        *attendance_service.available_months(db, ctx.group.id),
    }
    month_options = [
        {
            "value": _month_value(item_year, item_month),
            "label": f"{vedomosti_service.RU_MONTHS_NOM[item_month - 1]} {item_year}",
        }
        for item_year, item_month in sorted(month_keys, reverse=True)
    ]

    if month == 1:
        prev_year, prev_month = year - 1, 12
    else:
        prev_year, prev_month = year, month - 1
    if month == 12:
        next_year, next_month = year + 1, 1
    else:
        next_year, next_month = year, month + 1

    return render(
        request,
        "reports.html",
        ctx,
        report=report,
        paid=paid,
        month_value=_month_value(year, month),
        month_options=month_options,
        prev_month=_month_value(prev_year, prev_month),
        next_month=_month_value(next_year, next_month),
        today=today,
        # Ссылки на файлы: Mini App открывает их в системном браузере, где
        # cookie нет, поэтому права подтверждает подпись в самой ссылке.
        propuski_token=sign_file_token(user_id=user.id, group_id=ctx.group.id),
        paid_token=sign_file_token(user_id=user.id, group_id=ctx.group.id),
        warning_hours=warning_hours,
        hour_warnings=hour_warnings,
    )


def _download_context(
    request: Request,
    db: DbSession,
    user: User | None,
    token: str | None,
    *,
    group_id: int | None = None,
) -> WebContext:
    """Контекст скачивания: подписанная ссылка важнее cookie.

    Файл открывается в системном браузере, где cookie может не быть, поэтому
    сначала проверяем токен из ссылки. Если токен отсутствует или истёк, но
    пользователь уже вошёл, используем обычную сессию. Так локальный вход
    (dev-режим) не перекрывает валидную ссылку на файл.
    """
    payload = verify_file_token(token)
    if payload is not None:
        user_id, token_group_id = payload
        token_user = db.get(User, user_id)
        if token_user is None:
            raise HTTPException(status_code=401, detail="Ссылка на файл устарела")
        if group_id is not None and token_group_id != group_id:
            raise HTTPException(status_code=403, detail="Нет доступа к этой группе")
        ctx = build_context(
            request, db, token_user, page="reports", group_id=token_group_id
        )
    elif user is not None:
        ctx = build_context(request, db, user, page="reports", group_id=group_id)
    else:
        raise HTTPException(
            status_code=401,
            detail="Ссылка на файл устарела — откройте страницу отчётов заново",
        )

    if ctx.group is None:
        raise HTTPException(status_code=404)
    if not _ensure_staff(ctx):
        raise HTTPException(
            status_code=403, detail="Ведомости доступны старосте и заместителю"
        )
    return ctx


@router.get("/reports/propuski.docx")
def report_propuski(
    request: Request, db: DbSession, user: OptionalUser, token: str | None = None
):
    ctx = _download_context(request, db, user, token)
    year, month = _parse_month(request.query_params.get("month"), today_local())
    report = vedomosti_service.propuski_report(db, ctx.group, year, month)
    data = vedomosti_service.render_propuski(report)
    filename = (
        f"Ведомость пропусков {report.month_name} {year} {ctx.group.code}.docx"
    )
    return _docx_response(data, filename)


@router.get("/reports/paid.docx")
def report_paid(
    request: Request, db: DbSession, user: OptionalUser, token: str | None = None
):
    ctx = _download_context(request, db, user, token)
    year, month = _parse_month(request.query_params.get("month"), today_local())
    report = vedomosti_service.paid_report(db, ctx.group, year, month)
    data = vedomosti_service.render_paid(report)
    filename = (
        "Ведомость платных отработок "
        f"{report.month_name} {year} {ctx.group.code}.docx"
    )
    return _docx_response(data, filename)


@router.get("/groups/{group_id}/database.db")
def group_database(
    group_id: int,
    request: Request,
    db: DbSession,
    user: OptionalUser,
    token: str | None = None,
):
    ctx = _download_context(request, db, user, token, group_id=group_id)
    if ctx.group.id != group_id:
        raise HTTPException(status_code=404)
    path = group_db_service.export_group(db, ctx.group)
    return FileResponse(
        path,
        media_type="application/vnd.sqlite3",
        filename=f"starosta-{ctx.group.code}.db",
    )


@router.get("/help")
def help_page(request: Request, db: DbSession, user: CurrentUser):
    ctx = build_context(request, db, user, page="help")
    return render(request, "help.html", ctx)


@router.post("/auth/telegram", include_in_schema=False)
async def auth_telegram(request: Request, db: DbSession):
    """Обменивает подписанный initData на cookie-сессию для обычных переходов."""
    secret = session_secret()
    if not secret:
        raise HTTPException(
            status_code=503,
            detail="Не задан BOT_TOKEN или SESSION_SECRET для проверки Telegram",
        )
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - пустое/битое тело считаем отсутствием initData
        payload = {}
    init_data = str(payload.get("init_data") or "") if isinstance(payload, dict) else ""
    data = validate_init_data(init_data)
    if data is None:
        raise HTTPException(status_code=401, detail="Неверная или устаревшая подпись Telegram")
    telegram_id, full_name, username = user_from_init_data(data)
    if telegram_id is None:
        raise HTTPException(status_code=401, detail="Telegram не передал пользователя")

    user = groups_service.ensure_user(
        db,
        telegram_id=telegram_id,
        full_name=full_name or "Пользователь",
        username=username,
    )
    db.commit()

    secure = not settings.dev_mode
    response = JSONResponse({"ok": True, "user_id": user.id})
    response.set_cookie(
        SESSION_COOKIE,
        sign_session(user.id, secret=secret),
        max_age=SESSION_TTL,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )
    response.set_cookie(
        MARKER_COOKIE,
        "1",
        max_age=SESSION_TTL,
        samesite="lax",
        secure=secure,
        path="/",
    )
    return response


# --------------------------------------------------------------------------- #
# Действия из веб-интерфейса
# --------------------------------------------------------------------------- #
@router.post("/actions/groups/create")
async def action_create_group(request: Request, db: DbSession, user: CurrentUser):
    # Самостоятельное создание групп отключено: это делает администратор.
    # Оставляем понятный 403 вместо 404, чтобы старые закладки не пугали.
    raise HTTPException(
        status_code=403,
        detail="Группы создаёт администратор. Попросите у него код приглашения.",
    )


@router.post("/actions/groups/join")
async def action_join_group(request: Request, db: DbSession, user: CurrentUser):
    form = await request.form()
    try:
        group, membership = await run_in_threadpool(
            groups_service.join_by_invite,
            db,
            user=user,
            invite_code=str(form.get("invite_code") or ""),
        )
    except groups_service.GroupError as exc:
        return _redirect("/", err=str(exc))
    if membership.needs_review:
        # Не блокируем вход студента, если Telegram недоступен: уведомление
        # уходит «лучшим усилием».
        await notify_service.notify_staff_join(db, group, membership, user)
    return _redirect("/", msg=f"Вы присоединились к группе {group.code}")


@router.post("/actions/sync")
async def action_sync(request: Request, db: DbSession, user: CurrentUser):
    form = await request.form()
    ctx = build_context(
        request, db, user, page="schedule", group_id=_form_group_id(form)
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(_form_next(form, "/schedule"), err="Синхронизация доступна старосте и заместителю")

    term = parse_int(form.get("term"), ctx.term) or ctx.term
    if term not in (1, 2):
        term = ctx.term
    try:
        result = await run_in_threadpool(
            schedule_sync.sync_group, db, ctx.group, term, actor=user
        )
    except Exception as exc:  # noqa: BLE001 - показываем понятную ошибку в UI
        return _redirect(_form_next(form, "/schedule"), err=f"Ошибка синхронизации: {exc}")
    if result.status == "error":
        return _redirect(_form_next(form, "/schedule"), err=result.message)
    return _redirect(_form_next(form, "/schedule"), msg=result.message)


@router.post("/actions/attendance/toggle")
async def action_attendance_toggle(request: Request, db: DbSession, user: CurrentUser):
    form = await request.form()
    occurrence = db.get(LessonOccurrence, parse_int(form.get("occurrence_id"), 0) or 0)
    member = db.get(Membership, parse_int(form.get("member_id"), 0) or 0)
    ctx = build_context(
        request,
        db,
        user,
        page="journal",
        group_id=occurrence.group_id if occurrence else _form_group_id(form),
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(_form_next(form, "/journal"), err="Отмечать посещаемость может староста или заместитель")
    if occurrence is None or occurrence.group_id != ctx.group.id:
        return _redirect(_form_next(form, "/journal"), err="Пара не найдена")
    if member is None or member.group_id != ctx.group.id:
        return _redirect(_form_next(form, "/journal"), err="Студент не найден")

    try:
        status = await run_in_threadpool(
            attendance_service.toggle,
            db,
            occurrence=occurrence,
            member=member,
            actor=user,
        )
    except ValueError as exc:
        return _redirect(
            _form_next(form, f"/journal?group={ctx.group.id}&date={occurrence.date}"),
            err=str(exc),
        )
    message = (
        f"Пропуск: {member.full_name}"
        if status == AttendanceStatus.ABSENT
        else f"Снова присутствует: {member.full_name}"
    )
    return _redirect(
        _form_next(form, f"/journal?group={ctx.group.id}&date={occurrence.date}"),
        msg=message,
    )


@router.post("/actions/attendance/batch")
async def action_attendance_batch(request: Request, db: DbSession, user: CurrentUser):
    """Одна транзакция на все отметки, накопленные в журнале.

    Страница не перезагружается: JS собирает локальные изменения и
    отправляет их сюда одним JSON-запросом.
    """
    try:
        payload = await request.json()
    except (ValueError, TypeError):
        return JSONResponse(
            {"ok": False, "error": "Некорректный запрос"}, status_code=400
        )
    if not isinstance(payload, dict):
        return JSONResponse(
            {"ok": False, "error": "Некорректный запрос"}, status_code=400
        )

    ctx = build_context(
        request,
        db,
        user,
        page="journal",
        group_id=parse_int(payload.get("group"), 0) or 0,
    )
    if ctx.group is None:
        return JSONResponse(
            {"ok": False, "error": "Сначала создайте группу"}, status_code=400
        )
    if not _ensure_staff(ctx):
        return JSONResponse(
            {
                "ok": False,
                "error": "Отмечать посещаемость может староста или заместитель",
            },
            status_code=403,
        )

    changes = payload.get("changes")
    if not isinstance(changes, list) or not changes:
        return JSONResponse(
            {"ok": False, "error": "Нет изменений для сохранения"},
            status_code=400,
        )
    if len(changes) > 500:
        return JSONResponse(
            {"ok": False, "error": "Слишком много изменений за один раз"},
            status_code=400,
        )

    saved, errors = await run_in_threadpool(
        attendance_service.apply_changes,
        db,
        group_id=ctx.group.id,
        changes=changes,
        actor=user,
    )
    if errors:
        return JSONResponse(
            {
                "ok": False,
                "error": errors[0].get("reason", "Не удалось сохранить отметки"),
                "errors": errors,
            },
            status_code=409,
        )
    return JSONResponse({"ok": True, "saved": saved})


@router.post("/actions/attendance/reset-day")
async def action_attendance_reset(request: Request, db: DbSession, user: CurrentUser):
    form = await request.form()
    ctx = build_context(
        request, db, user, page="journal", group_id=_form_group_id(form)
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(_form_next(form, "/journal"), err="Недостаточно прав")

    day = parse_date(str(form.get("date") or ""), today_local())
    if day is None:
        return _redirect(_form_next(form, "/journal"), err="Не указана дата")
    removed = await run_in_threadpool(
        attendance_service.reset_day, db, ctx.group.id, day, actor=user
    )
    return _redirect(
        _form_next(form, f"/journal?group={ctx.group.id}&date={day}"),
        msg=(
            f"Снято ручных отметок: {removed}. "
            "Уважительные по документам остались."
        ),
    )


@router.post("/actions/occurrences/{occurrence_id}/note")
async def action_occurrence_note(
    occurrence_id: int, request: Request, db: DbSession, user: CurrentUser
):
    form = await request.form()
    occurrence = db.get(LessonOccurrence, occurrence_id)
    ctx = build_context(
        request,
        db,
        user,
        page="schedule",
        group_id=occurrence.group_id if occurrence else _form_group_id(form),
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(_form_next(form, "/schedule"), err="Недостаточно прав")
    if occurrence is None or occurrence.group_id != ctx.group.id:
        return _redirect(_form_next(form, "/schedule"), err="Пара не найдена")

    note = " ".join(str(form.get("note") or "").split())
    occurrence.note = note[:2000] or None
    audit.log(
        db,
        action="occurrence.note",
        group_id=ctx.group.id,
        actor_id=user.id,
        entity_type="occurrence",
        entity_id=occurrence.id,
        payload={"note": occurrence.note},
    )
    db.commit()
    return _redirect(
        _form_next(form, "/schedule"),
        msg="Заметка сохранена" if occurrence.note else "Заметка удалена",
    )


@router.post("/actions/occurrences/{occurrence_id}/move")
async def action_occurrence_move(
    occurrence_id: int, request: Request, db: DbSession, user: CurrentUser
):
    form = await request.form()
    occurrence = db.get(LessonOccurrence, occurrence_id)
    ctx = build_context(
        request,
        db,
        user,
        page="schedule",
        group_id=occurrence.group_id if occurrence else _form_group_id(form),
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(
            _form_next(form, "/schedule"),
            err="Переносить пары может староста или заместитель",
        )
    if occurrence is None or occurrence.group_id != ctx.group.id:
        return _redirect(_form_next(form, "/schedule"), err="Пара не найдена")

    try:
        moved = await run_in_threadpool(
            schedule_service.move_occurrence,
            db,
            occurrence,
            parse_date(str(form.get("date") or ""), None),
            start_time=_parse_time(form.get("start_time")),
            end_time=_parse_time(form.get("end_time")),
            actor=user,
        )
    except schedule_service.MoveError as exc:
        return _redirect(_form_next(form, "/schedule"), err=str(exc))
    return _redirect(
        _form_next(form, "/schedule"),
        msg=f"Пара перенесена на {format_date(moved.date)}",
    )


@router.post("/actions/occurrences/{occurrence_id}/restore")
async def action_occurrence_restore(
    occurrence_id: int, request: Request, db: DbSession, user: CurrentUser
):
    form = await request.form()
    occurrence = db.get(LessonOccurrence, occurrence_id)
    ctx = build_context(
        request,
        db,
        user,
        page="schedule",
        group_id=occurrence.group_id if occurrence else _form_group_id(form),
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(
            _form_next(form, "/schedule"),
            err="Возвращать пары может староста или заместитель",
        )
    if occurrence is None or occurrence.group_id != ctx.group.id:
        return _redirect(_form_next(form, "/schedule"), err="Пара не найдена")

    try:
        restored = await run_in_threadpool(
            schedule_service.restore_occurrence, db, occurrence, actor=user
        )
    except schedule_service.MoveError as exc:
        return _redirect(_form_next(form, "/schedule"), err=str(exc))
    return _redirect(
        _form_next(form, "/schedule"),
        msg=f"Пара возвращена на {format_date(restored.date)}",
    )


@router.post("/actions/students/add")
async def action_add_student(request: Request, db: DbSession, user: CurrentUser):
    form = await request.form()
    ctx = build_context(
        request, db, user, page="students", group_id=_form_group_id(form)
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(_back("/students", ctx), err="Добавлять студентов может староста или заместитель")
    try:
        groups_service.add_member(
            db,
            group=ctx.group,
            full_name=str(form.get("full_name") or ""),
            role=str(form.get("role") or Role.STUDENT),
            funding=str(form.get("funding") or "budget"),
            subgroup=_form_subgroup(form),
            actor=user,
        )
    except (groups_service.GroupError, ValueError) as exc:
        return _redirect(_back("/students", ctx), err=str(exc))
    return _redirect(_back("/students", ctx), msg="Студент добавлен")


@router.post("/actions/students/import")
async def action_import_students(request: Request, db: DbSession, user: CurrentUser):
    """Импорт списка студентов из Excel: ФИО, подгруппа, форма обучения."""
    form = await request.form()
    ctx = build_context(
        request, db, user, page="students", group_id=_form_group_id(form)
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(
            _back("/students", ctx),
            err="Импортировать студентов может староста или заместитель",
        )

    upload = form.get("file")
    filename = str(getattr(upload, "filename", "") or "")
    if not filename:
        return _redirect(_back("/students", ctx), err="Выберите файл .xlsx")
    if not filename.lower().endswith(".xlsx"):
        return _redirect(
            _back("/students", ctx),
            err="Поддерживается только Excel-файл .xlsx",
        )

    data = await upload.read()
    limit = max(1, settings.max_upload_mb) * 1024 * 1024
    if len(data) > limit:
        return _redirect(
            _back("/students", ctx),
            err=f"Файл больше {settings.max_upload_mb} МБ",
        )

    try:
        result = await run_in_threadpool(
            students_import_service.import_students,
            db,
            group=ctx.group,
            data=data,
            actor=user,
        )
    except students_import_service.StudentsImportError as exc:
        return _redirect(_back("/students", ctx), err=str(exc))

    error_text = None
    if result.errors:
        shown = result.errors[:4]
        error_text = "Не разобраны строки: " + "; ".join(shown)
        if len(result.errors) > len(shown):
            error_text += f" …ещё {len(result.errors) - len(shown)}"
    return _redirect(_back("/students", ctx), msg=result.summary, err=error_text)


@router.post("/actions/students/{member_id}/update")
async def action_update_student(
    member_id: int, request: Request, db: DbSession, user: CurrentUser
):
    form = await request.form()
    membership = db.get(Membership, member_id)
    ctx = build_context(
        request,
        db,
        user,
        page="students",
        group_id=membership.group_id if membership else _form_group_id(form),
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(_back("/students", ctx), err="Недостаточно прав")

    if membership is None or membership.group_id != ctx.group.id:
        return _redirect(_back("/students", ctx), err="Студент не найден")
    try:
        groups_service.update_member(
            db,
            membership=membership,
            actor=user,
            role=str(form.get("role") or "") or None,
            status=str(form.get("status") or "") or None,
            full_name=str(form.get("full_name") or "") or None,
            funding=str(form.get("funding") or "") or None,
            subgroup=_form_subgroup(form),
        )
    except (groups_service.GroupError, ValueError) as exc:
        return _redirect(_back("/students", ctx), err=str(exc))
    return _redirect(_back("/students", ctx), msg="Данные обновлены")


@router.post("/actions/students/{member_id}/link")
async def action_link_student(
    member_id: int, request: Request, db: DbSession, user: CurrentUser
):
    """Привязать Telegram из заявки к студенту, заведённому старостой."""
    form = await request.form()
    pending = db.get(Membership, member_id)
    ctx = build_context(
        request,
        db,
        user,
        page="students",
        group_id=pending.group_id if pending else _form_group_id(form),
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(_back("/students", ctx), err="Недостаточно прав")
    if pending is None or pending.group_id != ctx.group.id:
        return _redirect(_back("/students", ctx), err="Заявка не найдена")

    target_id = parse_int(form.get("target_member"), 0) or 0
    target = db.get(Membership, target_id) if target_id else None
    if target is None or target.group_id != ctx.group.id:
        return _redirect(_back("/students", ctx), err="Выберите студента из группы")

    try:
        groups_service.link_pending_to_member(
            db, pending=pending, target=target, actor=user
        )
    except groups_service.GroupError as exc:
        return _redirect(_back("/students", ctx), err=str(exc))
    return _redirect(
        _back("/students", ctx),
        msg=f"Telegram привязан к «{target.full_name}»",
    )


@router.post("/actions/subjects/{subject_id}/exclusion")
async def action_subject_exclusion(
    subject_id: int, request: Request, db: DbSession, user: CurrentUser
):
    """Староста включает/выключает учёт пропусков по предмету для группы."""
    form = await request.form()
    ctx = build_context(
        request, db, user, page="students", group_id=_form_group_id(form)
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(
            _back("/students", ctx),
            err="Настраивать учёт пропусков может староста или заместитель",
        )

    excluded = str(form.get("excluded") or "0") == "1"
    try:
        await run_in_threadpool(
            attendance_service.set_subject_excluded,
            db,
            group_id=ctx.group.id,
            subject_id=subject_id,
            excluded=excluded,
            actor=user,
        )
    except ValueError as exc:
        return _redirect(_back("/students", ctx), err=str(exc))

    return _redirect(
        _back("/students", ctx) + "#subjects",
        msg="Предмет исключён из учёта пропусков"
        if excluded
        else "Пропуски по предмету снова учитываются",
    )


@router.post("/actions/subjects/{subject_id}/teachers/exclusion")
async def action_teacher_exclusion(
    subject_id: int, request: Request, db: DbSession, user: CurrentUser
):
    """Не учитывать пары одного преподавателя (например, факультатив)."""
    form = await request.form()
    ctx = build_context(
        request, db, user, page="students", group_id=_form_group_id(form)
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(
            _back("/students", ctx),
            err="Настраивать учёт пропусков может староста или заместитель",
        )

    teacher = str(form.get("teacher") or "").strip()
    excluded = str(form.get("excluded") or "0") == "1"
    try:
        await run_in_threadpool(
            attendance_service.set_teacher_excluded,
            db,
            group_id=ctx.group.id,
            subject_id=subject_id,
            teacher=teacher,
            excluded=excluded,
            actor=user,
        )
    except ValueError as exc:
        return _redirect(_back("/students", ctx) + "#subjects", err=str(exc))

    return _redirect(
        _back("/students", ctx) + "#subjects",
        msg=(
            f"Пары преподавателя «{teacher}» исключены из учёта"
            if excluded
            else f"Пары преподавателя «{teacher}» снова учитываются"
        ),
    )


@router.post("/actions/documents/create")
async def action_create_document(request: Request, db: DbSession, user: CurrentUser):
    form = await request.form()
    ctx = build_context(
        request, db, user, page="documents", group_id=_form_group_id(form)
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect("/documents", err="Недостаточно прав")

    type_ = str(form.get("type") or DocType.ORDER)
    if type_ not in DocType.ALL:
        return _redirect(
            f"/documents?group={ctx.group.id}", err="Неизвестный тип документа"
        )
    back = f"/documents/new?group={ctx.group.id}&type={type_}"
    student_ids = [
        int(value)
        for value in form.getlist("student_ids")
        if str(value).isdigit()
    ]
    single_student = parse_int(form.get("student_id"))
    if single_student and single_student not in student_ids:
        student_ids.append(single_student)
    try:
        document = await run_in_threadpool(
            documents_service.create_document,
            db,
            group=ctx.group,
            author=user,
            type_=type_,
            title=str(form.get("title") or "") or None,
            number=str(form.get("number") or "") or None,
            student_id=single_student,
            student_ids=student_ids,
            issued_at=parse_date(str(form.get("issued_at") or ""), today_local()),
            valid_from=parse_date(str(form.get("valid_from") or "")),
            valid_to=parse_date(str(form.get("valid_to") or "")),
            valid_from_time=_parse_time(form.get("valid_from_time")),
            valid_to_time=_parse_time(form.get("valid_to_time")),
            body=str(form.get("body") or ""),
            reason=str(form.get("reason") or "") or None,
            status=str(form.get("status") or "") or None,
        )
    except documents_service.DocumentError as exc:
        return _redirect(back, err=str(exc))

    upload = form.get("file")
    if upload is not None and getattr(upload, "filename", ""):
        try:
            data = await upload.read()
            stored = await run_in_threadpool(
                documents_service.save_bytes, db, data, upload.filename
            )
            await run_in_threadpool(
                documents_service.attach_file,
                db,
                document=document,
                stored_name=stored,
                original_name=upload.filename,
                actor=user,
            )
        except documents_service.DocumentError as exc:
            return _redirect(
                f"/documents/{document.id}?group={ctx.group.id}",
                err=f"Документ создан, но файл не прикреплён: {exc}",
            )

    return _redirect(
        f"/documents/{document.id}?group={ctx.group.id}",
        msg=f"Документ {document.number or document.title} создан",
    )


@router.post("/actions/documents/{doc_id}/edit")
async def action_edit_document(
    doc_id: int, request: Request, db: DbSession, user: CurrentUser
):
    form = await request.form()
    document = db.get(Document, doc_id)
    ctx = build_context(
        request,
        db,
        user,
        page="documents",
        group_id=document.group_id if document else _form_group_id(form),
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(f"/documents/{doc_id}", err="Недостаточно прав")
    if document is None or document.group_id != ctx.group.id:
        return _redirect("/documents", err="Документ не найден")

    back = f"/documents/{doc_id}/edit?group={ctx.group.id}"
    fields: dict = {}
    issued_at = parse_date(str(form.get("issued_at") or ""))
    if issued_at:
        fields["issued_at"] = issued_at
    valid_from = parse_date(str(form.get("valid_from") or ""))
    if valid_from:
        fields["valid_from"] = valid_from
    valid_to = parse_date(str(form.get("valid_to") or ""))
    if valid_to:
        fields["valid_to"] = valid_to
    fields["valid_from_time"] = _parse_time(form.get("valid_from_time"))
    fields["valid_to_time"] = _parse_time(form.get("valid_to_time"))
    if document.type == DocType.ORDER:
        fields["number"] = str(form.get("number") or "").strip() or None

    try:
        await run_in_threadpool(
            documents_service.update_document,
            db,
            document=document,
            actor=user,
            **fields,
        )
    except documents_service.DocumentError as exc:
        return _redirect(back, err=str(exc))

    return _redirect(
        f"/documents/{document.id}?group={ctx.group.id}",
        msg="Документ обновлён",
    )


@router.post("/actions/documents/{doc_id}/file")
async def action_document_file(
    doc_id: int, request: Request, db: DbSession, user: CurrentUser
):
    form = await request.form()
    document = db.get(Document, doc_id)
    ctx = build_context(
        request,
        db,
        user,
        page="documents",
        group_id=document.group_id if document else _form_group_id(form),
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(f"/documents/{doc_id}", err="Недостаточно прав")

    if document is None or document.group_id != ctx.group.id:
        return _redirect("/documents", err="Документ не найден")

    upload = form.get("file")
    if upload is None or not getattr(upload, "filename", ""):
        return _redirect(f"/documents/{doc_id}?group={ctx.group.id}", err="Выберите файл")
    try:
        stored = await run_in_threadpool(
            documents_service.save_bytes, db, await upload.read(), upload.filename
        )
        await run_in_threadpool(
            documents_service.attach_file,
            db,
            document=document,
            stored_name=stored,
            original_name=upload.filename,
            actor=user,
        )
    except documents_service.DocumentError as exc:
        return _redirect(f"/documents/{doc_id}?group={ctx.group.id}", err=str(exc))
    return _redirect(f"/documents/{doc_id}?group={ctx.group.id}", msg="Файл прикреплён")


@router.post("/actions/documents/{doc_id}/delete")
async def action_document_delete(
    doc_id: int, request: Request, db: DbSession, user: CurrentUser
):
    form = await request.form()
    document = db.get(Document, doc_id)
    ctx = build_context(
        request,
        db,
        user,
        page="documents",
        group_id=document.group_id if document else _form_group_id(form),
    )
    if ctx.group is None:
        return _redirect("/", err="Сначала создайте группу")
    if not _ensure_staff(ctx):
        return _redirect(f"/documents/{doc_id}", err="Недостаточно прав")

    if document is None or document.group_id != ctx.group.id:
        return _redirect("/documents", err="Документ не найден")

    await run_in_threadpool(
        documents_service.delete_document, db, document=document, actor=user
    )
    return _redirect(_back("/documents", ctx), msg="Документ удалён")
