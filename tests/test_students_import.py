from __future__ import annotations

import io

from openpyxl import Workbook
from sqlalchemy import func, select

from app.constants import Funding
from app.models import Group, Membership
from app.services import students_import


def _workbook(rows: list[list]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["ФИО", "Подгруппа", "Форма (Б/П, необязательно)"])
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def test_import_adds_and_updates_students(db, seeded):
    group = db.get(Group, seeded["group_id"])
    assert group is not None
    data = _workbook(
        [
            ["Петров Пётр Петрович", 1, "Б"],
            ["Сидорова Анна Игоревна", 2, "П"],
            ["Петров Пётр Петрович", 2, "П"],  # дубль внутри файла
        ]
    )

    result = students_import.import_students(
        db, group=group, data=data, actor=None
    )
    assert result.added == 2
    assert result.updated == 0
    assert any("уже встречается" in error for error in result.errors)

    petrov = db.scalar(
        select(Membership).where(Membership.full_name == "Петров Пётр Петрович")
    )
    sidorova = db.scalar(
        select(Membership).where(Membership.full_name == "Сидорова Анна Игоревна")
    )
    assert petrov is not None and petrov.group_id == group.id
    assert petrov.subgroup == 1
    assert petrov.funding == Funding.BUDGET
    assert sidorova is not None and sidorova.subgroup == 2
    assert sidorova.funding == Funding.PAID

    # Повторный импорт обновляет подгруппу и форму, но не создаёт дубликатов.
    updated = _workbook([["Петров Пётр Петрович", 2, "П"]])
    result = students_import.import_students(
        db, group=group, data=updated, actor=None
    )
    assert result.added == 0
    assert result.updated == 1
    db.refresh(petrov)
    assert petrov.subgroup == 2
    assert petrov.funding == Funding.PAID

    count = db.scalar(
        select(func.count(Membership.id)).where(
            Membership.group_id == group.id,
            Membership.full_name == "Петров Пётр Петрович",
        )
    )
    assert count == 1


def test_import_reports_unclear_funding(db, seeded):
    group = db.get(Group, seeded["group_id"])
    assert group is not None
    data = _workbook([["Непонятнов Фёдор Иванович", 1, "что-то"]])

    result = students_import.import_students(
        db, group=group, data=data, actor=None
    )
    assert result.added == 0
    assert any("форма обучения" in error for error in result.errors)


def test_students_page_import_route(api_client, db, seeded):
    data = _workbook([["Импортный Иван Иванович", 1, "Б"]])
    response = api_client.post(
        "/actions/students/import",
        data={"group": str(seeded["group_id"])},
        files={
            "file": (
                "students.xlsx",
                data,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "msg=" in response.headers["location"]
    assert "err=" not in response.headers["location"]

    member = db.scalar(
        select(Membership).where(
            Membership.group_id == seeded["group_id"],
            Membership.full_name == "Импортный Иван Иванович",
        )
    )
    assert member is not None
    assert member.subgroup == 1
