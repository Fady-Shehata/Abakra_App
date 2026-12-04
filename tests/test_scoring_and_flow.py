from __future__ import annotations

import random

from app import game as ge, models, scoring
from tests.conftest import make_category, make_match_with_session, make_question, make_source


def _clear_categories(db):
    db.query(models.Category).delete()
    db.commit()


def test_original_correct_is_5(db_session):
    _clear_categories(db_session)
    cat = make_category(db_session, "كتاب لاهوت", True, True)
    src = make_source(db_session, "s1.xlsx")
    make_question(db_session, cat.id, src.id, "Q1", "h1")
    m = make_match_with_session(db_session)

    ge.start_section(db_session, m.session, 2)
    ge.select_question(db_session, m.session, 2, cat.id, None, None)
    ge.reveal(db_session, m.session)
    ge.mark_correct(db_session, m.session, "a", None)

    m2 = db_session.get(models.Match, m.id)
    assert m2.score_a == 5
    assert m2.score_b == 0


def test_yellow_card_subtracts_three_and_records_event(db_session):
    m = make_match_with_session(db_session)
    m.status = "in_progress"
    db_session.commit()

    ge.apply_yellow_card(db_session, m.session, "b", None)

    db_session.expire_all()
    updated = db_session.get(models.Match, m.id)
    event = db_session.query(models.ScoreEvent).filter_by(match_id=m.id, reason="yellow_card").one()
    assert updated.score_a == 0
    assert updated.score_b == -3
    assert event.team_id == updated.team_b_id
    assert event.delta == -3
    assert event.section is None
    assert event.question_id is None


def test_rebound_correct_is_10_for_opponent(db_session):
    _clear_categories(db_session)
    cat = make_category(db_session, "كتاب لاهوت", True, True)
    src = make_source(db_session, "s2.xlsx")
    make_question(db_session, cat.id, src.id, "Q1", "h2")
    m = make_match_with_session(db_session)

    ge.start_section(db_session, m.session, 2)
    ge.select_question(db_session, m.session, 2, cat.id, None, None)
    ge.reveal(db_session, m.session)
    ge.mark_wrong(db_session, m.session, None)
    ge.rebound_correct(db_session, m.session, None)

    m2 = db_session.get(models.Match, m.id)
    assert m2.score_a + m2.score_b == 10


def test_failed_rebound_is_zero(db_session):
    _clear_categories(db_session)
    cat = make_category(db_session, "كتاب لاهوت", True, True)
    src = make_source(db_session, "s3.xlsx")
    make_question(db_session, cat.id, src.id, "Q1", "h3")
    m = make_match_with_session(db_session)

    ge.start_section(db_session, m.session, 2)
    ge.select_question(db_session, m.session, 2, cat.id, None, None)
    ge.reveal(db_session, m.session)
    ge.mark_wrong(db_session, m.session, None)
    ge.rebound_wrong(db_session, m.session, None)

    m2 = db_session.get(models.Match, m.id)
    assert m2.score_a == 0
    assert m2.score_b == 0


def test_individual_rebound_awards_chosen_team(db_session):
    # Section 3 (individual) supports rebound: the host chooses which team
    # is awarded the +10 rebound points.
    _clear_categories(db_session)
    cat = make_category(db_session, "كتاب لاهوت", True, True)
    src = make_source(db_session, "s4.xlsx")
    make_question(db_session, cat.id, src.id, "Q1", "h4")
    m = make_match_with_session(db_session)

    ge.start_section(db_session, m.session, 3)
    ge.select_question(db_session, m.session, 3, cat.id, None, None)
    ge.reveal(db_session, m.session)
    ge.mark_wrong(db_session, m.session, None)

    st = ge.load_state(m.session)
    assert st["current"]["phase"] == "rebound_open"

    ge.rebound_correct(db_session, m.session, None, team="b")
    m2 = db_session.get(models.Match, m.id)
    assert m2.score_a == 0
    assert m2.score_b == 10


def test_father_asks_awards_10(db_session):
    _clear_categories(db_session)
    special = make_category(db_session, "أبونا بيسأل", False, False)
    src = make_source(db_session, "s5.xlsx")
    make_question(db_session, special.id, src.id, "Q1", "h5")
    m = make_match_with_session(db_session)

    ge.start_section(db_session, m.session, 5)
    ge.select_question(db_session, m.session, 5, special.id, None, None)
    ge.reveal(db_session, m.session)
    ge.father_award(db_session, m.session, "b", None)

    m2 = db_session.get(models.Match, m.id)
    assert m2.score_b == 10


def test_skip_replaces_question_without_revealing_or_advancing(db_session):
    _clear_categories(db_session)
    cat = make_category(db_session, "كتاب لاهوت", True, True)
    src = make_source(db_session, "skip.xlsx")
    q1 = make_question(db_session, cat.id, src.id, "Q_skip_1", "h_skip_1")
    q2 = make_question(db_session, cat.id, src.id, "Q_skip_2", "h_skip_2")
    m = make_match_with_session(db_session)

    ge.start_section(db_session, m.session, 2)
    ge.select_question(db_session, m.session, 2, cat.id, None, None)
    first = ge.load_state(m.session)["current"]["question_id"]

    st = ge.skip_question(db_session, m.session, None)
    replacement = st["current"]
    usage = db_session.get(models.QuestionUsage, replacement["usage_id"])
    skipped_usage = (
        db_session.query(models.QuestionUsage)
        .filter(
            models.QuestionUsage.question_id == first,
            models.QuestionUsage.session_id == m.session.id,
        )
        .one()
    )

    assert first in {q1.id, q2.id}
    assert replacement["question_id"] in {q1.id, q2.id} - {first}
    assert replacement["phase"] == "selected"
    assert replacement["category_id"] == cat.id
    assert usage.state == "selected"
    assert skipped_usage.state == "skipped"
    assert st["sections"]["2"]["index"] == 0


def test_admin_category_delete_removes_questions_and_usages(admin_client, db_session):
    _clear_categories(db_session)
    cat = make_category(db_session, "Delete Me", True, True)
    src = make_source(db_session, "delete_cat.xlsx")
    q = make_question(db_session, cat.id, src.id, "Q_delete_cat", "h_delete_cat")
    cat_id = cat.id
    question_id = q.id
    m = make_match_with_session(db_session)
    ge.start_section(db_session, m.session, 2)
    ge.select_question(db_session, m.session, 2, cat.id, None, None)
    db_session.add(models.ScoreEvent(
        match_id=m.id,
        session_id=m.session.id,
        section=2,
        team_id=m.team_a_id,
        question_id=q.id,
        delta=5,
        reason="test",
        host_id=None,
    ))
    db_session.commit()

    r = admin_client.post(f"/categories/{cat_id}/delete", follow_redirects=False)

    assert r.status_code in (302, 303)
    db_session.expire_all()
    assert db_session.get(models.Category, cat_id) is None
    assert db_session.query(models.Question).filter_by(category_id=cat_id).count() == 0
    assert db_session.query(models.QuestionUsage).filter_by(question_id=question_id).count() == 0
    event = db_session.query(models.ScoreEvent).filter_by(match_id=m.id, reason="test").one()
    assert event.question_id is None


def test_admin_custom_section_can_start_with_selected_structure(admin_client, db_session):
    _clear_categories(db_session)
    cat = make_category(db_session, "Custom Section Cat", True, True)
    src = make_source(db_session, "custom_section.xlsx")
    make_question(db_session, cat.id, src.id, "Q_custom_section", "h_custom_section")

    page = admin_client.get("/sections")
    assert page.status_code == 200
    r = admin_client.post(
        "/sections/create",
        data={"name": "Custom Speed", "template_id": "2", "order": "0"},
        follow_redirects=False,
    )

    assert r.status_code in (302, 303)
    db_session.expire_all()
    sections = scoring.load_section_config(db_session, include_disabled=False)
    custom = next(row for row in sections if row["name"] == "Custom Speed")
    m = make_match_with_session(db_session)
    st = ge.start_section(db_session, m.session, custom["id"])

    assert st["current_section"] == custom["id"]
    assert st["sections"][str(custom["id"])]["section_type"] == 2
    assert scoring.section_order(db_session)[0] == custom["id"]


def test_section1_mental_ability_exception(db_session):
    _clear_categories(db_session)
    cat1 = make_category(db_session, "كتاب لاهوت", True, True)
    cat2 = make_category(db_session, "قدرات ذهنية", True, True)
    src = make_source(db_session, "s6.xlsx")
    # Section 1 needs 4 questions for normal categories and 2 for قدرات ذهنية.
    for i in range(1, 5):
        make_question(db_session, cat1.id, src.id, f"C1_{i}", f"h_c1_{i}")
    for i in range(1, 3):
        make_question(db_session, cat2.id, src.id, f"C2_{i}", f"h_c2_{i}")
    m = make_match_with_session(db_session)

    st = ge.start_section(db_session, m.session, 1)
    slots = st["sections"]["1"]["plan"]
    per_cat_team = {}
    for s in slots:
        key = (s["category_name"], s["team"])
        per_cat_team[key] = per_cat_team.get(key, 0) + 1

    assert per_cat_team[("كتاب لاهوت", "a")] == 2
    assert per_cat_team[("كتاب لاهوت", "b")] == 2
    assert per_cat_team[("قدرات ذهنية", "a")] == 1
    assert per_cat_team[("قدرات ذهنية", "b")] == 1


def test_speed_buzzer_lock(db_session):
    _clear_categories(db_session)
    cat = make_category(db_session, "كتاب لاهوت", True, True)
    src = make_source(db_session, "s7.xlsx")
    make_question(db_session, cat.id, src.id, "Q_lock", "h_lock")
    m = make_match_with_session(db_session)
    ge.start_section(db_session, m.session, 2)
    ge.set_buzz(db_session, m.session, "a")
    ge.set_buzz(db_session, m.session, "b")
    st = ge.load_state(m.session)
    assert st["buzzer"]["team"] == "a"


def test_wheel_three_spins_each_and_joker(db_session, monkeypatch):
    _clear_categories(db_session)
    make_category(db_session, "كتاب لاهوت", True, True)
    make_category(db_session, "قدرات ذهنية", True, True)
    m = make_match_with_session(db_session)
    ge.start_section(db_session, m.session, 4)

    monkeypatch.setattr(random, "choice", lambda seq: "الجوكر")
    for _ in range(3):
        ge.spin_wheel(db_session, m.session, "a")
    for _ in range(3):
        ge.spin_wheel(db_session, m.session, "b")

    st = ge.load_state(m.session)
    assert st["wheel"]["spins_a"] == 0
    assert st["wheel"]["spins_b"] == 0
    assert st["last_spin"]["result"] == "الجوكر"


def test_tournament_category_scope(db_session):
    import json

    make_category(db_session, "عام")
    grade = make_category(db_session, "أيام الخليقة")
    scoped = models.Tournament(name="عباقرة خامسه", settings_json=json.dumps({"category_ids": [grade.id]}))
    db_session.add(scoped)
    db_session.commit()

    m = make_match_with_session(db_session)
    names = [c["name"] for c in ge.regular_categories(db_session, m.session)]
    assert "عام" in names and "أيام الخليقة" not in names

    m.tournament_id = scoped.id
    db_session.commit()
    db_session.refresh(m)
    assert [c["name"] for c in ge.regular_categories(db_session, m.session)] == ["أيام الخليقة"]
    assert [c["name"] for c in ge.remaining_by_category(db_session, m.session.id)] == ["أيام الخليقة"]


def test_admin_assigns_category_to_tournaments(admin_client, db_session):
    from app import game as ge

    cat = make_category(db_session, "السقوط")
    t1 = models.Tournament(name="خامسه")
    t2 = models.Tournament(name="سادسه")
    db_session.add_all([t1, t2])
    db_session.commit()

    page = admin_client.get("/categories")
    assert page.status_code == 200 and "خامسه" in page.text

    admin_client.post(f"/categories/{cat.id}/tournaments", data={"tournament_ids": [t1.id, t2.id]})
    db_session.expire_all()
    assert cat.id in ge.tournament_category_ids(db_session.get(models.Tournament, t1.id))
    assert cat.id in ge.tournament_category_ids(db_session.get(models.Tournament, t2.id))

    admin_client.post(f"/categories/{cat.id}/tournaments", data={"tournament_ids": [t2.id]})
    db_session.expire_all()
    assert cat.id not in ge.tournament_category_ids(db_session.get(models.Tournament, t1.id))
    assert cat.id in ge.tournament_category_ids(db_session.get(models.Tournament, t2.id))

    admin_client.post("/categories/bulk-create", data={"names": ["جديدة"], "tournament_ids": [t1.id]})
    db_session.expire_all()
    new_cat = db_session.query(models.Category).filter_by(name="جديدة").one()
    assert ge.tournament_category_ids(db_session.get(models.Tournament, t1.id)) == [new_cat.id]
