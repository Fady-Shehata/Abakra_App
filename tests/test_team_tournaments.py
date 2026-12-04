from __future__ import annotations

import io

import openpyxl

from app import models
from tests.conftest import make_team


def _members(db, team_id):
    db.expire_all()
    return {tt.tournament_id for tt in db.query(models.TournamentTeam).filter_by(team_id=team_id)}


def test_admin_assigns_team_to_tournaments(admin_client, db_session):
    team = make_team(db_session, "فريق النور")
    other = make_team(db_session, "فريق السلام")
    t1, t2 = models.Tournament(name="خامسه"), models.Tournament(name="سادسه")
    db_session.add_all([t1, t2])
    db_session.commit()

    admin_client.post(f"/teams/{team.id}/tournaments", data={"tournament_ids": [t1.id, t2.id]})
    assert _members(db_session, team.id) == {t1.id, t2.id}

    page = admin_client.get(f"/teams?tournament={t1.id}")
    assert page.status_code == 200
    assert "فريق النور" in page.text and "فريق السلام" not in page.text
    assert admin_client.get("/teams?tournament=").status_code == 200

    # a team that already played in t1 stays there even when unticked
    db_session.add(models.Match(tournament_id=t1.id, team_a_id=team.id, team_b_id=other.id))
    db_session.commit()
    admin_client.post(f"/teams/{team.id}/tournaments", data={"tournament_ids": []})
    assert _members(db_session, team.id) == {t1.id}


def test_create_and_import_teams_into_tournament(admin_client, db_session):
    t = models.Tournament(name="خامسه")
    db_session.add(t)
    db_session.commit()
    existing = make_team(db_session, "فريق قديم")

    admin_client.post("/teams/create", data={"name": "فريق جديد", "tournament_ids": [t.id]})
    created = db_session.query(models.Team).filter_by(name="فريق جديد").one()
    assert _members(db_session, created.id) == {t.id}

    wb = openpyxl.Workbook()
    wb.active.append(["اسم الفريق"])
    wb.active.append(["فريق مستورد"])
    wb.active.append(["فريق قديم"])
    buf = io.BytesIO()
    wb.save(buf)
    r = admin_client.post(
        "/teams/import",
        data={"tournament_ids": [t.id]},
        files={"file": ("teams.xlsx", buf.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r.status_code == 200
    imported = db_session.query(models.Team).filter_by(name="فريق مستورد").one()
    assert _members(db_session, imported.id) == {t.id}
    assert _members(db_session, existing.id) == {t.id}
