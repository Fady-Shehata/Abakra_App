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
    # the tournament gets its own "فريق قديم"; the existing one is untouched
    copies = db_session.query(models.Team).filter_by(name="فريق قديم").all()
    assert len(copies) == 2 and _members(db_session, existing.id) == set()

    # importing the same file again adds nothing to that tournament
    admin_client.post(
        "/teams/import",
        data={"tournament_ids": [t.id]},
        files={"file": ("teams.xlsx", buf.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert db_session.query(models.Team).filter_by(name="فريق مستورد").count() == 1


def test_team_names_unique_per_tournament(admin_client, db_session):
    t1, t2 = models.Tournament(name="خامسه"), models.Tournament(name="سادسه")
    db_session.add_all([t1, t2])
    db_session.commit()

    # one form, two tournaments -> two separate teams
    admin_client.post("/teams/create", data={"name": "Team A", "tournament_ids": [t1.id, t2.id]})
    teams = db_session.query(models.Team).filter_by(name="Team A").all()
    assert len(teams) == 2
    assert sorted(_members(db_session, tm.id).pop() for tm in teams) == sorted([t1.id, t2.id])

    # same name again in t1 is refused
    admin_client.post("/teams/create", data={"name": "team a", "tournament_ids": [t1.id]})
    assert db_session.query(models.Team).filter(models.Team.name.ilike("team a")).count() == 2

    # renaming into a clash inside the tournament is refused
    admin_client.post("/teams/create", data={"name": "Team B", "tournament_ids": [t1.id]})
    team_b = db_session.query(models.Team).filter_by(name="Team B").one()
    admin_client.post(f"/teams/{team_b.id}/update", data={"name": "Team A"})
    db_session.expire_all()
    assert db_session.get(models.Team, team_b.id).name == "Team B"

    # adding t1's Team A to t2 (which has its own Team A) is refused
    a1 = next(tm for tm in teams if _members(db_session, tm.id) == {t1.id})
    admin_client.post(f"/teams/{a1.id}/tournaments", data={"tournament_ids": [t1.id, t2.id]})
    assert _members(db_session, a1.id) == {t1.id}


def test_migration_drops_global_unique_team_name(db_session):
    from app.database import _drop_global_team_name_unique, engine

    t = models.Tournament(name="خامسه")
    team = make_team(db_session, "Team A")
    db_session.add(t)
    db_session.commit()
    db_session.add(models.TournamentTeam(tournament_id=t.id, team_id=team.id))
    db_session.commit()
    db_session.close()

    # recreate the old schema (UNIQUE(name)) with the existing row in it
    raw = engine.raw_connection()
    con = raw.driver_connection
    con.isolation_level = None
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("CREATE TABLE teams_old AS SELECT * FROM teams")
    con.execute("DROP TABLE teams")
    con.execute("""CREATE TABLE teams (id INTEGER NOT NULL, name VARCHAR(120) NOT NULL, level VARCHAR(80),
        member_count INTEGER NOT NULL, logo_path VARCHAR(255), is_active BOOLEAN NOT NULL,
        created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, PRIMARY KEY (id), UNIQUE (name))""")
    con.execute("INSERT INTO teams SELECT id, name, level, member_count, logo_path, is_active, created_at, updated_at FROM teams_old")
    con.execute("DROP TABLE teams_old")
    con.execute("PRAGMA foreign_keys=ON")
    raw.close()

    _drop_global_team_name_unique()
    _drop_global_team_name_unique()  # idempotent

    raw = engine.raw_connection()
    con = raw.driver_connection
    assert con.execute("PRAGMA index_list(teams)").fetchall() == []
    assert con.execute("SELECT name FROM teams").fetchall() == [("Team A",)]
    assert con.execute("SELECT count(*) FROM tournament_teams").fetchone()[0] == 1
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    raw.close()
