"""Админ-панель: страницы и POST-действия.

Все маршруты закрыты ``AdminUser``: обычный студент или староста получает 403.
GET-страницы ничего не меняют, все изменения — только POST.
"""

from __future__ import annotations

from datetime import date
from math import ceil

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from ..config import settings
from ..constants import Role
from ..deps import AdminUser, DbSession
from ..models import Document, Group, Membership, User
from ..services import admin as admin_service
from ..services import audit as audit_service
from ..services import documents as documents_service
from ..services import group_db as group_db_service
from ..services import groups as groups_service
from ..services import schedule_sync, scheduler
from ..services import students_import as students_import_service
from ..utils import parse_date, parse_int
from ..web import templates

router = APIRouter(prefix="/admin", include_in_schema=False)


def _redirect(
    url: str, *, msg: str | None = None, err: str | None = None
) -> RedirectResponse:
    from urllib.parse import urlencode

    if msg or err:
        params = {}
        if msg:
            params["msg"] = msg
        if err:
            params["err"] = err
        url = f"{url}{'&' if '?' in url else '?'}{urlencode(params)}"
    return RedirectResponse(url, status_code=303)


def _render(request: Request, name: str, user: User, section: str, **extra):
    payload = {
        "request": request,
        "user": user,
        "page": section,
        "flash": request.query_params.get("msg"),
        "error": request.query_params.get("err"),
        **extra,
    }
    response = templates.TemplateResponse(request, f"admin/{name}", payload)
    response.headers["Cache-Control"] = "no-store"
    return response


def _group_or_404(db, group_id: int) -> Group:
    group = db.get(Group, group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    return group


def _member_or_404(db, group: Group, member_id: int) -> Membership:
    member = db.get(Membership, member_id)
    if member is None or member.group_id != group.id:
        raise HTTPException(status_code=404, detail="Участник не найден")
    return member


def _subgroup(form) -> int | None:
    raw = str(form.get("subgroup") or "").strip()
    if raw in ("", "0"):
        return None
    return int(raw) if raw in ("1", "2") else None


def _int_form(form, name: str, fallback: int | None = None) -> int | None:
    return parse_int(form.get(name), fallback)


# --------------------------------------------------------------------------- #
# Дашборд
# --------------------------------------------------------------------------- #
@router.get("")
def dashboard(request: Request, db: DbSession, user: AdminUser):
    return _render(
        request,
        "dashboard.html",
        user,
        "dashboard",
        data=admin_service.dashboard(db),
        action_label=admin_service.action_label,
    )


# --------------------------------------------------------------------------- #
# Группы
# --------------------------------------------------------------------------- #
@router.get("/groups")
def groups_page(request: Request, db: DbSession, user: AdminUser):
    q = request.query_params.get("q", "")
    show = request.query_params.get("show", "active")
    if show not in ("active", "archived", "all"):
        show = "active"
    return _render(
        request,
        "groups.html",
        user,
        "groups",
        rows=admin_service.group_rows(db, q=q, show=show),
        q=q,
        show=show,
    )


@router.get("/groups/new")
def group_new(request: Request, db: DbSession, user: AdminUser):
    return _render(request, "group_new.html", user, "groups")


@router.post("/groups/new")
async def group_create(request: Request, db: DbSession, user: AdminUser):
    form = await request.form()
    code = str(form.get("code") or "")
    name = str(form.get("name") or "")
    university = str(form.get("university") or "ПолесГУ")
    current_term = _int_form(form, "current_term", 1) or 1
    head_id = str(form.get("head_telegram_id") or "").strip()

    try:
        group = await run_in_threadpool(
            groups_service.create_group_as_admin,
            db,
            actor=user,
            code=code,
            name=name,
            university=university,
            current_term=current_term,
        )
    except groups_service.GroupError as exc:
        return _redirect("/admin/groups/new", err=str(exc))

    if head_id:
        if not head_id.isdigit():
            return _redirect(
                f"/admin/groups/{group.id}",
                msg="Группа создана.",
                err="Telegram ID должен состоять только из цифр.",
            )
        try:
            await run_in_threadpool(
                admin_service.assign_head_by_telegram,
                db,
                group=group,
                telegram_id=int(head_id),
                actor=user,
            )
        except groups_service.GroupError as exc:
            return _redirect(
                f"/admin/groups/{group.id}", msg="Группа создана.", err=str(exc)
            )

    return _redirect(
        f"/admin/groups/{group.id}",
        msg="Группа создана. Отправьте старосте ссылку из блока «Приглашения».",
    )


@router.get("/groups/{group_id}")
def group_page(group_id: int, request: Request, db: DbSession, user: AdminUser):
    group = _group_or_404(db, group_id)
    return _render(
        request,
        "group.html",
        user,
        "groups",
        group=group,
        data=admin_service.group_card(db, group),
        action_label=admin_service.action_label,
    )


@router.post("/groups/{group_id}/edit")
async def group_edit(group_id: int, request: Request, db: DbSession, user: AdminUser):
    group = _group_or_404(db, group_id)
    form = await request.form()
    try:
        await run_in_threadpool(
            admin_service.update_group,
            db,
            group=group,
            actor=user,
            code=str(form.get("code") or ""),
            name=str(form.get("name") or ""),
            university=str(form.get("university") or ""),
            current_term=_int_form(form, "current_term", group.current_term)
            or group.current_term,
        )
    except groups_service.GroupError as exc:
        return _redirect(f"/admin/groups/{group.id}", err=str(exc))
    return _redirect(f"/admin/groups/{group.id}", msg="Основные данные сохранены.")


@router.post("/groups/{group_id}/archive")
async def group_archive(group_id: int, db: DbSession, user: AdminUser):
    group = _group_or_404(db, group_id)
    await run_in_threadpool(
        admin_service.set_archived, db, group=group, actor=user, archived=True
    )
    return _redirect("/admin/groups", msg=f"Группа {group.code} отправлена в архив.")


@router.post("/groups/{group_id}/unarchive")
async def group_unarchive(group_id: int, db: DbSession, user: AdminUser):
    group = _group_or_404(db, group_id)
    await run_in_threadpool(
        admin_service.set_archived, db, group=group, actor=user, archived=False
    )
    return _redirect(f"/admin/groups/{group.id}", msg="Группа возвращена из архива.")


@router.post("/groups/{group_id}/sync")
async def group_sync(group_id: int, request: Request, db: DbSession, user: AdminUser):
    group = _group_or_404(db, group_id)
    if group.is_archived:
        return _redirect(
            f"/admin/groups/{group.id}", err="Архивную группу не синхронизируем."
        )
    form = await request.form()
    term = _int_form(form, "term", group.current_term) or group.current_term
    if term not in (1, 2):
        term = group.current_term
    try:
        result = await run_in_threadpool(
            schedule_sync.sync_group, db, group, term, actor=user, force=True
        )
    except Exception as exc:  # noqa: BLE001 - показываем причину в UI
        return _redirect(
            f"/admin/groups/{group.id}", err=f"Ошибка синхронизации: {exc}"
        )
    if result.status == "error":
        return _redirect(f"/admin/groups/{group.id}", err=result.message)
    return _redirect(f"/admin/groups/{group.id}", msg=result.message)


@router.post("/groups/{group_id}/assign-head")
async def group_assign_head(
    group_id: int, request: Request, db: DbSession, user: AdminUser
):
    group = _group_or_404(db, group_id)
    form = await request.form()
    raw = str(form.get("telegram_id") or "").strip()
    if not raw.isdigit():
        return _redirect(
            f"/admin/groups/{group.id}", err="Укажите Telegram ID цифрами."
        )
    try:
        await run_in_threadpool(
            admin_service.assign_head_by_telegram,
            db,
            group=group,
            telegram_id=int(raw),
            actor=user,
        )
    except groups_service.GroupError as exc:
        return _redirect(f"/admin/groups/{group.id}", err=str(exc))
    return _redirect(f"/admin/groups/{group.id}", msg="Староста назначен.")


@router.post("/groups/{group_id}/invite/regenerate")
async def group_invite_regenerate(group_id: int, db: DbSession, user: AdminUser):
    group = _group_or_404(db, group_id)
    code = await run_in_threadpool(
        admin_service.regenerate_invite, db, group=group, actor=user, head=False
    )
    return _redirect(
        f"/admin/groups/{group.id}", msg=f"Новый код приглашения: {code}"
    )


@router.post("/groups/{group_id}/head-invite/regenerate")
async def group_head_invite_regenerate(
    group_id: int, db: DbSession, user: AdminUser
):
    group = _group_or_404(db, group_id)
    code = await run_in_threadpool(
        admin_service.regenerate_invite, db, group=group, actor=user, head=True
    )
    return _redirect(
        f"/admin/groups/{group.id}", msg=f"Новая ссылка старосты: {code}"
    )


@router.post("/groups/{group_id}/members/import")
async def member_import(
    group_id: int, request: Request, db: DbSession, user: AdminUser
):
    """Массовый импорт студентов группы из Excel (ФИО, подгруппа, форма)."""
    group = _group_or_404(db, group_id)
    form = await request.form()
    upload = form.get("file")
    filename = str(getattr(upload, "filename", "") or "")
    if not filename:
        return _redirect(f"/admin/groups/{group.id}", err="Выберите файл .xlsx")
    if not filename.lower().endswith(".xlsx"):
        return _redirect(
            f"/admin/groups/{group.id}",
            err="Поддерживается только Excel-файл .xlsx",
        )
    data = await upload.read()
    limit = max(1, settings.max_upload_mb) * 1024 * 1024
    if len(data) > limit:
        return _redirect(
            f"/admin/groups/{group.id}",
            err=f"Файл больше {settings.max_upload_mb} МБ",
        )
    try:
        result = await run_in_threadpool(
            students_import_service.import_students,
            db,
            group=group,
            data=data,
            actor=user,
        )
    except students_import_service.StudentsImportError as exc:
        return _redirect(f"/admin/groups/{group.id}", err=str(exc))

    error_text = None
    if result.errors:
        shown = result.errors[:4]
        error_text = "Не разобраны строки: " + "; ".join(shown)
        if len(result.errors) > len(shown):
            error_text += f" …ещё {len(result.errors) - len(shown)}"
    return _redirect(
        f"/admin/groups/{group.id}", msg=result.summary, err=error_text
    )


@router.post("/groups/{group_id}/members/add")
async def member_add(group_id: int, request: Request, db: DbSession, user: AdminUser):
    group = _group_or_404(db, group_id)
    form = await request.form()
    try:
        await run_in_threadpool(
            groups_service.add_member,
            db,
            group=group,
            full_name=str(form.get("full_name") or ""),
            role=str(form.get("role") or Role.STUDENT),
            actor=user,
            funding=str(form.get("funding") or "budget"),
            subgroup=_subgroup(form),
        )
    except groups_service.GroupError as exc:
        return _redirect(f"/admin/groups/{group.id}", err=str(exc))
    return _redirect(f"/admin/groups/{group.id}", msg="Участник добавлен.")


@router.post("/groups/{group_id}/members/{member_id}/update")
async def member_update(
    group_id: int, member_id: int, request: Request, db: DbSession, user: AdminUser
):
    group = _group_or_404(db, group_id)
    member = _member_or_404(db, group, member_id)
    form = await request.form()
    try:
        await run_in_threadpool(
            groups_service.update_member,
            db,
            membership=member,
            actor=user,
            role=str(form.get("role") or member.role),
            status=str(form.get("status") or member.status),
            full_name=str(form.get("full_name") or "") or None,
            funding=str(form.get("funding") or member.funding),
            subgroup=_subgroup(form),
        )
    except groups_service.GroupError as exc:
        return _redirect(f"/admin/groups/{group.id}", err=str(exc))
    return _redirect(f"/admin/groups/{group.id}", msg="Участник обновлён.")


@router.post("/groups/{group_id}/members/{member_id}/unlink")
async def member_unlink(group_id: int, member_id: int, db: DbSession, user: AdminUser):
    group = _group_or_404(db, group_id)
    member = _member_or_404(db, group, member_id)
    try:
        await run_in_threadpool(
            admin_service.unlink_member, db, member=member, actor=user
        )
    except groups_service.GroupError as exc:
        return _redirect(f"/admin/groups/{group.id}", err=str(exc))
    return _redirect(f"/admin/groups/{group.id}", msg="Telegram отвязан от участника.")


@router.post("/groups/{group_id}/members/link")
async def member_link(group_id: int, request: Request, db: DbSession, user: AdminUser):
    group = _group_or_404(db, group_id)
    form = await request.form()
    pending = _member_or_404(
        db, group, _int_form(form, "pending_id", 0) or 0
    )
    target = _member_or_404(db, group, _int_form(form, "target_id", 0) or 0)
    try:
        await run_in_threadpool(
            groups_service.link_pending_to_member,
            db,
            pending=pending,
            target=target,
            actor=user,
        )
    except groups_service.GroupError as exc:
        return _redirect(f"/admin/groups/{group.id}", err=str(exc))
    return _redirect(f"/admin/groups/{group.id}", msg="Заявка привязана к студенту.")


@router.post("/groups/{group_id}/documents/{document_id}/delete")
async def document_delete(
    group_id: int, document_id: int, db: DbSession, user: AdminUser
):
    group = _group_or_404(db, group_id)
    document = db.get(Document, document_id)
    if document is None or document.group_id != group.id:
        raise HTTPException(status_code=404, detail="Документ не найден")
    await run_in_threadpool(
        documents_service.delete_document, db, document=document, actor=user
    )
    return _redirect(f"/admin/groups/{group.id}", msg="Документ удалён.")


@router.get("/groups/{group_id}/database.db")
def group_export(group_id: int, db: DbSession, user: AdminUser):
    group = _group_or_404(db, group_id)
    path = group_db_service.export_group(db, group)
    audit_service.log(
        db,
        action="admin.group.export",
        group_id=group.id,
        actor_id=user.id,
        entity_type="group",
        entity_id=group.id,
    )
    db.commit()
    return FileResponse(
        path,
        media_type="application/vnd.sqlite3",
        filename=f"starosta-{group.code}.db",
    )


# --------------------------------------------------------------------------- #
# Пользователи
# --------------------------------------------------------------------------- #
@router.get("/users")
def users_page(request: Request, db: DbSession, user: AdminUser):
    q = request.query_params.get("q", "")
    show = request.query_params.get("show", "all")
    if show not in ("all", "admins", "no_group"):
        show = "all"
    return _render(
        request,
        "users.html",
        user,
        "users",
        rows=admin_service.user_rows(db, q=q, show=show),
        q=q,
        show=show,
        env_admin_ids=sorted(settings.admin_ids),
    )


@router.get("/users/{user_id}")
def user_page(user_id: int, request: Request, db: DbSession, user: AdminUser):
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    return _render(
        request,
        "user.html",
        user,
        "users",
        target=target,
        data=admin_service.user_card(db, target),
        action_label=admin_service.action_label,
    )


@router.post("/users/{user_id}/grant")
async def user_grant(user_id: int, db: DbSession, user: AdminUser):
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    await run_in_threadpool(
        admin_service.grant_admin, db, user=target, actor=user
    )
    return _redirect(f"/admin/users/{target.id}", msg="Права администратора выданы.")


@router.post("/users/{user_id}/revoke")
async def user_revoke(user_id: int, db: DbSession, user: AdminUser):
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    try:
        await run_in_threadpool(
            admin_service.revoke_admin, db, user=target, actor=user
        )
    except ValueError as exc:
        return _redirect(f"/admin/users/{target.id}", err=str(exc))
    return _redirect(f"/admin/users/{target.id}", msg="Права администратора сняты.")


# --------------------------------------------------------------------------- #
# Журнал действий
# --------------------------------------------------------------------------- #
def _audit_filters(request: Request) -> dict:
    params = request.query_params

    def _date(name: str) -> date | None:
        raw = params.get(name)
        if not raw:
            return None
        return parse_date(raw, None)

    return {
        "action": params.get("action", ""),
        "group_id": int(params["group"]) if params.get("group", "").isdigit() else None,
        "user_id": int(params["user"]) if params.get("user", "").isdigit() else None,
        "date_from": _date("date_from"),
        "date_to": _date("date_to"),
    }


@router.get("/audit")
def audit_page(request: Request, db: DbSession, user: AdminUser):
    filters = _audit_filters(request)
    page = max(1, parse_int(request.query_params.get("page"), 1) or 1)
    entries, total = admin_service.audit_entries(db, **filters, page=page, per_page=50)
    return _render(
        request,
        "audit.html",
        user,
        "audit",
        entries=entries,
        total=total,
        page=page,
        pages=max(1, ceil(total / 50)),
        filters=filters,
        actions=admin_service.audit_actions(db),
        groups=list(db.scalars(select(Group).order_by(Group.code)).all()),
        action_label=admin_service.action_label,
    )


@router.get("/audit.csv")
def audit_csv(request: Request, db: DbSession, user: AdminUser):
    filters = _audit_filters(request)
    entries, _total = admin_service.audit_entries(
        db, **filters, page=1, per_page=100000, max_per_page=100000
    )
    data = admin_service.audit_csv(entries)
    return Response(
        data,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": "attachment; filename=\"audit.csv\"",
            "Cache-Control": "no-store",
        },
    )


# --------------------------------------------------------------------------- #
# Система
# --------------------------------------------------------------------------- #
@router.get("/system")
def system_page(request: Request, db: DbSession, user: AdminUser):
    return _render(
        request,
        "system.html",
        user,
        "system",
        data=admin_service.system_info(db),
    )


@router.post("/system/sync-all")
async def system_sync_all(
    request: Request,
    db: DbSession,
    user: AdminUser,
    background_tasks: BackgroundTasks,
):
    form = await request.form()
    term = _int_form(form, "term", 0) or 0
    terms = [term] if term in (1, 2) else None
    audit_service.log(
        db,
        action="admin.system.sync_all",
        actor_id=user.id,
        entity_type="system",
        payload={"term": terms},
    )
    db.commit()
    background_tasks.add_task(scheduler.run_once, force=True, terms=terms)
    return _redirect(
        "/admin/system",
        msg="Синхронизация запущена в фоне. Результат появится в логах и на странице группы.",
    )


@router.get("/system/backup.db")
def system_backup(db: DbSession, user: AdminUser):
    path = admin_service.database_path()
    if path is None or not path.exists():
        raise HTTPException(
            status_code=400,
            detail="Резервная копия доступна только для файловой базы SQLite.",
        )
    audit_service.log(
        db,
        action="admin.system.backup",
        actor_id=user.id,
        entity_type="system",
    )
    db.commit()
    return FileResponse(
        path,
        media_type="application/vnd.sqlite3",
        filename="starosta-backup.db",
    )
