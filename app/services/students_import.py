"""Импорт студентов из Excel (``.xlsx``).

Формат файла — как у списков групп: первая строка с заголовками
«ФИО», «Подгруппа», «Форма (Б/П, необязательно)». Дополнительные колонки
игнорируются. Импорт не создаёт дубликатов: студента ищем по ФИО без учёта
регистра и обновляем подгруппу/форму обучения, если они указаны.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field

from openpyxl import load_workbook
from sqlalchemy.orm import Session

from ..constants import Funding
from ..models import Group, Membership, User
from ..utils import subgroup_number
from . import groups

MAX_ROWS = 2000
MAX_ERRORS = 20


class StudentsImportError(ValueError):
    """Файл не удалось прочитать целиком."""


@dataclass(slots=True)
class ImportResult:
    added: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        parts = [f"добавлено: {self.added}", f"обновлено: {self.updated}"]
        if self.skipped:
            parts.append(f"без изменений: {self.skipped}")
        return "Импорт студентов — " + ", ".join(parts) + "."


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _header_key(value: str) -> str:
    return " ".join(value.replace("ё", "е").replace("Ё", "Е").split()).casefold()


def _find_columns(row: tuple) -> dict[str, int] | None:
    """Ищет колонки по заголовкам. None — это не строка заголовков."""
    columns: dict[str, int] = {}
    for index, value in enumerate(row):
        key = _header_key(_text(value))
        if not key:
            continue
        if "фио" in key or key.startswith("ф.и.о") or "студент" in key:
            columns.setdefault("name", index)
        elif "подгруп" in key:
            columns.setdefault("subgroup", index)
        elif "форма" in key or "бюдж" in key or "плат" in key:
            columns.setdefault("funding", index)
    return columns if "name" in columns else None


def _parse_funding(value: str) -> str | None:
    """«Б»/«бюджет» -> budget, «П»/«платно» -> paid, пусто -> None."""
    key = _header_key(value)
    if not key:
        return None
    if key in {"б", "бюджет", "бюджетная", "budget", "b"} or "бюдж" in key:
        return Funding.BUDGET
    if (
        key in {"п", "платно", "платная", "контракт", "paid", "p"}
        or "плат" in key
        or "контр" in key
    ):
        return Funding.PAID
    return None


def _load_rows(data: bytes):
    try:
        workbook = load_workbook(
            io.BytesIO(data), read_only=True, data_only=True
        )
    except Exception as exc:
        raise StudentsImportError(
            "Не удалось открыть файл. Нужен Excel-файл .xlsx."
        ) from exc

    try:
        sheet = workbook.worksheets[0]
        rows = sheet.iter_rows(values_only=True)
        columns: dict[str, int] | None = None
        # Заголовок может быть не в первой строке: над ним иногда печатают
        # название группы. Ищем первую строку с колонкой «ФИО».
        for row_number, row in enumerate(rows, start=1):
            if columns is None:
                columns = _find_columns(row)
                if columns is not None:
                    continue
                continue
            yield row_number, columns, row
        if columns is None:
            raise StudentsImportError(
                "В файле нет колонки «ФИО». Ожидаются столбцы: ФИО, "
                "Подгруппа, Форма (Б/П)."
            )
    finally:
        workbook.close()


def _cell(row: tuple, columns: dict[str, int], name: str) -> str:
    index = columns.get(name)
    if index is None or index >= len(row):
        return ""
    return _text(row[index])


def import_students(
    db: Session,
    *,
    group: Group,
    data: bytes,
    actor: User | None = None,
) -> ImportResult:
    """Добавляет и обновляет студентов группы по файлу Excel."""
    if not data:
        raise StudentsImportError("Файл пустой.")

    result = ImportResult()
    seen: set[str] = set()
    existing = {
        " ".join(member.full_name.split()).casefold(): member
        for member in groups.group_members(db, group.id)
    }

    for row_number, columns, row in _load_rows(data):
        if result.added + result.updated + result.skipped >= MAX_ROWS:
            result.errors.append(
                f"Обработаны только первые {MAX_ROWS} строк — файл слишком большой."
            )
            break

        full_name = " ".join(_cell(row, columns, "name").split())
        if not full_name or _header_key(full_name) in {"фио", "ф.и.о"}:
            continue
        if len(full_name) < 2:
            result.errors.append(f"Строка {row_number}: пустое ФИО.")
            continue
        if len(full_name) > 160:
            result.errors.append(f"Строка {row_number}: ФИО длиннее 160 символов.")
            continue

        key = full_name.casefold()
        if key in seen:
            result.errors.append(
                f"Строка {row_number}: {full_name} уже встречается в файле."
            )
            continue
        seen.add(key)

        subgroup = subgroup_number(_cell(row, columns, "subgroup"))
        funding = _parse_funding(_cell(row, columns, "funding"))
        raw_funding = _cell(row, columns, "funding")
        if raw_funding and funding is None:
            result.errors.append(
                f"Строка {row_number}: непонятная форма обучения "
                f"«{raw_funding}» (ожидается Б или П)."
            )
            continue

        member: Membership | None = existing.get(key)
        try:
            if member is None:
                member = groups.add_member(
                    db,
                    group=group,
                    full_name=full_name,
                    funding=funding or Funding.BUDGET,
                    subgroup=subgroup,
                    actor=actor,
                )
                existing[key] = member
                result.added += 1
                continue

            changes: dict = {}
            if subgroup is not None and member.subgroup != subgroup:
                changes["subgroup"] = subgroup
            if funding is not None and member.funding != funding:
                changes["funding"] = funding
            if not changes:
                result.skipped += 1
                continue
            groups.update_member(
                db, membership=member, actor=actor, **changes
            )
            result.updated += 1
        except (groups.GroupError, ValueError) as exc:
            result.errors.append(f"Строка {row_number}: {exc}")

    if len(result.errors) > MAX_ERRORS:
        extra = len(result.errors) - MAX_ERRORS
        result.errors = result.errors[:MAX_ERRORS]
        result.errors.append(f"…и ещё {extra} ошибок.")
    return result
