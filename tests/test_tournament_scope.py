from __future__ import annotations

import json

from app import game as ge, models, scoring
from tests.conftest import make_category, make_team


def _setup(db):
    cat5 = make_category(db, "أيام الخليقة")
    cat6 = make_category(db, "أبونا إسحق")
    t5 = models.Tournament(name="بطولة خامسه", settings_json=json.dumps({"category_ids": [cat5.id]}))
    t6 = models.Tournament(name="بطولة سادسه", settings_json=json.dumps({"category_ids": [cat6.id]}))
    db.add_all([t5, t6])
    db.commit()
    a, b, c = make_team(db, "فريق ألف"), make_team(db, "فريق باء"), make_team(db, "فريق جيم")
    db.add_all([models.TournamentTeam(tournament_id=t5.id, team_id=a.id),
                models.TournamentTeam(tournament_id=t5.id, team_id=b.id),
                models.TournamentTeam(tournament_id=t6.id, team_id=c.id)])
    db.add(models.Match(tournament_id=t5.id, team_a_id=a.id, team_b_id=b.id, round_name="جولة-خامسه"))
    db.add(models.Match(tournament_id=t6.id, team_a_id=c.id, team_b_id=c.id, round_name="جولة-سادسه"))
    db.commit()
    return t5, t6


def test_switcher_scopes_pages(admin_client, db_session):
    t5, t6 = _setup(db_session)

    # all tournaments: everything visible
    assert "أبونا إسحق" in admin_client.get("/categories").text
    r = admin_client.post("/scope", data={"tournament_id": str(t5.id)},
                          headers={"referer": "http://evil.example/matches"}, follow_redirects=False)
    assert r.headers["location"] == "/matches"

    page = admin_client.get("/categories").text
    assert "أيام الخليقة" in page and "أبونا إسحق" not in page
    page = admin_client.get("/teams").text
    assert "فريق ألف" in page and "فريق جيم" not in page
    page = admin_client.get("/matches").text
    assert "جولة-خامسه" in page and "جولة-سادسه" not in page
    page = admin_client.get("/questions").text
    assert "أبونا إسحق" not in page
    assert admin_client.get("/").status_code == 200
    assert admin_client.get("/reports").status_code == 200

    # opening another tournament switches to it
    admin_client.get(f"/tournaments/{t6.id}")
    page = admin_client.get("/teams").text
    assert "فريق جيم" in page and "فريق ألف" not in page

    # back to all
    admin_client.post("/scope", data={"tournament_id": ""})
    page = admin_client.get("/teams").text
    assert "فريق ألف" in page and "فريق جيم" in page


def test_sections_are_per_tournament(admin_client, db_session):
    t5, t6 = _setup(db_session)
    admin_client.post("/scope", data={"tournament_id": str(t5.id)})
    admin_client.post("/sections/1/update", data={"name": "فقرة خامسه", "template_id": 1, "order": 1, "enabled": "on"})
    db_session.expire_all()
    t5 = db_session.get(models.Tournament, t5.id)
    t6 = db_session.get(models.Tournament, t6.id)
    assert scoring.section_names(db_session, tournament=t5)[1] == "فقرة خامسه"
    assert scoring.section_names(db_session, tournament=t6)[1] == scoring.SECTION_NAMES[1]
    assert scoring.section_names(db_session)[1] == scoring.SECTION_NAMES[1]
    # category ids survive the sections save
    assert ge.tournament_category_ids(t5)

    # a game in t5 uses t5's sections
    m = db_session.query(models.Match).filter_by(tournament_id=t5.id).first()
    m.session = models.GameSession(status="ready")
    db_session.commit()
    admin_client.post(f"/sections/{2}/update", data={"name": "x", "template_id": 2, "order": 2})  # disable 2 in t5
    db_session.expire_all()
    assert 2 not in scoring.section_order(db_session, tournament=db_session.get(models.Tournament, t5.id))

    admin_client.post("/sections/reset")
    db_session.expire_all()
    assert not scoring.tournament_has_own_sections(db_session.get(models.Tournament, t5.id))
