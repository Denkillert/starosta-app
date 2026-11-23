from __future__ import annotations

from sqlalchemy import select

from app.constants import AttendanceStatus, Role
from app.models import Attendance, Group, Membership, User
from app.services import attendance as attendance_service
from app.services import groups as groups_service


def _first_occurrence(api_client, seeded) -> dict:
    schedule = api_client.get(
        f"/api/groups/{seeded['group_id']}/schedule",
        params={"date": seeded["first_date"], "days": 1},
    ).json()
    return schedule["days"][0]["occurrences"][0]


def test_roster_is_alphabetical_regardless_of_role(db, seeded):
    group = db.get(Group, seeded["group_id"])
    assert group is not None
    members = list(
        db.scalars(
            select(Membership).where(Membership.group_id == group.id)
        ).all()
    )
    user = db.get(User, seeded["user_id"])
    assert user is not None

    # Должность не должна поднимать человека наверх списка.
    deputy = next(member for member in members if member.role != Role.HEAD)
    groups_service.update_member(db, membership=deputy, actor=user, role=Role.DEPUTY)

    names = [member.full_name for member in attendance_service.roster(db, group.id)]
    expected = sorted(
        names, key=lambda name: " ".join(name.casefold().replace("ё", "е").split())
    )
    assert names == expected


def test_batch_attendance_marks_everyone_in_one_request(api_client, seeded, session_factory):
    occurrence = _first_occurrence(api_client, seeded)
    changes = [
        {
            "occurrence_id": occurrence["id"],
            "member_id": member_id,
            "status": "absent",
        }
        for member_id in seeded["members"][:2]
    ]

    response = api_client.post(
        "/actions/attendance/batch",
        json={"group": seeded["group_id"], "changes": changes},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "saved": 2}

    with session_factory() as db:
        rows = list(
            db.scalars(
                select(Attendance).where(
                    Attendance.occurrence_id == occurrence["id"],
                    Attendance.member_id.in_([c["member_id"] for c in changes]),
                )
            ).all()
        )
        assert len(rows) == 2
        assert {row.status for row in rows} == {AttendanceStatus.ABSENT}


def test_batch_attendance_is_atomic_on_error(api_client, seeded, session_factory):
    occurrence = _first_occurrence(api_client, seeded)
    member_id = seeded["members"][0]

    first = api_client.post(
        "/actions/attendance/batch",
        json={
            "group": seeded["group_id"],
            "changes": [
                {
                    "occurrence_id": occurrence["id"],
                    "member_id": member_id,
                    "status": "absent",
                }
            ],
        },
    )
    assert first.status_code == 200

    # Одна корректная строка и одна ошибка: не должно сохраниться ничего.
    response = api_client.post(
        "/actions/attendance/batch",
        json={
            "group": seeded["group_id"],
            "changes": [
                {
                    "occurrence_id": occurrence["id"],
                    "member_id": member_id,
                    "status": "present",
                },
                {
                    "occurrence_id": occurrence["id"],
                    "member_id": 999999,
                    "status": "absent",
                },
            ],
        },
    )
    assert response.status_code == 409
    assert response.json()["ok"] is False

    with session_factory() as db:
        row = db.scalar(
            select(Attendance).where(
                Attendance.occurrence_id == occurrence["id"],
                Attendance.member_id == member_id,
            )
        )
        assert row is not None
        assert row.status == AttendanceStatus.ABSENT


def test_batch_attendance_rejects_excused_status(api_client, seeded):
    occurrence = _first_occurrence(api_client, seeded)
    response = api_client.post(
        "/actions/attendance/batch",
        json={
            "group": seeded["group_id"],
            "changes": [
                {
                    "occurrence_id": occurrence["id"],
                    "member_id": seeded["members"][0],
                    "status": "excused",
                }
            ],
        },
    )
    assert response.status_code == 409
    assert "присутствует" in response.json()["error"]


def test_journal_uses_local_marks_without_toggle_forms(api_client, seeded):
    page = api_client.get("/journal", params={"date": seeded["first_date"]})
    assert page.status_code == 200
    assert 'action="/actions/attendance/toggle"' not in page.text
    assert "data-att-commit" in page.text
    assert "data-att-save" in page.text
    assert "Подтвердить" in page.text
