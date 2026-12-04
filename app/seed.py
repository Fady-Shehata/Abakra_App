"""First-run seeding: roles, default admin, categories, default language."""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import config, models, security
from .database import SessionLocal

REGULAR_CATEGORIES = [
    "كتاب لاهوت",
    "رسالة العبرانيين",
    "كتاب المجامع",
    "طقس",
    "قدرات ذهنية",
    "معلومات عامة",
]
SPECIAL_CATEGORY = "أبونا بيسأل"
EHED_CLEANUP_KEY = "data_cleanup_ehbed_sah_v1"
CATEGORY_SCOPE_KEY = "tournament_category_scope_v1"
GRADE_TEAMS_KEY = "grade_tournament_teams_v1"
GRADE_TEAMS = ["Team A", "Team B", "Team C", "Team D"]

# Category name -> initial workbook (best-effort auto-import on first run)
INITIAL_WORKBOOKS = {
    "كتاب لاهوت": "output/final/Divinity_of_Christ_300_Questions.xlsx",
    "رسالة العبرانيين": "output/final/رسالة_العبرانين1_اختر_الاجابة_الصحيحة.xlsx",
    "كتاب المجامع": "output/final/بنك_الأسئلة_المجامع_الكنسية.xlsx",
    "قدرات ذهنية": "output/final/قدرات_ذهنية.xlsx",
    "معلومات عامة": "output/final/معلومات_عامة.xlsx",
}

# Grade tournaments: tournament name -> [(category name, workbook)], built by
# scripts/build_grade_workbooks.py. Each tournament plays only its own categories.
GRADE_TOURNAMENTS = {
    "عباقرة خامسه": [
        ("أيام الخليقة", "output/final/عباقرة_خامسه/أيام_الخليقة.xlsx"),
        ("السقوط", "output/final/عباقرة_خامسه/السقوط.xlsx"),
        ("ابناء ادم (قايين وهابيل)", "output/final/عباقرة_خامسه/ابناء_ادم_قايين_وهابيل.xlsx"),
        ("نوح وبرج بابل", "output/final/عباقرة_خامسه/نوح_وبرج_بابل.xlsx"),
        ("ابراهيم", "output/final/عباقرة_خامسه/ابراهيم.xlsx"),
    ],
    "عباقرة سادسه": [
        ("أبونا إسحق", "output/final/عباقرة_سادسه/أبونا_إسحق.xlsx"),
        ("أبونا يعقوب", "output/final/عباقرة_سادسه/أبونا_يعقوب.xlsx"),
        ("يوسف الصديق", "output/final/عباقرة_سادسه/يوسف_الصديق.xlsx"),
        ("موسى النبي", "output/final/عباقرة_سادسه/موسى_النبي.xlsx"),
        ("يشوع بن نون", "output/final/عباقرة_سادسه/يشوع_بن_نون.xlsx"),
        ("عصر القضاة", "output/final/عباقرة_سادسه/عصر_القضاة.xlsx"),
    ],
}


def seed_initial_data() -> None:
    db = SessionLocal()
    try:
        # Roles
        for rname, desc in [(config.ROLE_ADMIN, "Administrator"), (config.ROLE_HOST, "Game Host")]:
            if not db.query(models.Role).filter_by(name=rname).first():
                db.add(models.Role(name=rname, description=desc))
        db.commit()

        admin_role = db.query(models.Role).filter_by(name=config.ROLE_ADMIN).first()
        host_role = db.query(models.Role).filter_by(name=config.ROLE_HOST).first()

        # Default admin (password from env or default; must be changed)
        if not db.query(models.User).filter_by(username="admin").first():
            pwd = os.environ.get("ABAKRA_ADMIN_PASSWORD", "admin123")
            db.add(models.User(
                username="admin", display_name="المسؤول",
                password_hash=security.hash_password(pwd), role_id=admin_role.id,
            ))
        # Sample host
        if not db.query(models.User).filter_by(username="host").first():
            pwd = os.environ.get("ABAKRA_HOST_PASSWORD", "host123")
            db.add(models.User(
                username="host", display_name="خادم",
                password_hash=security.hash_password(pwd), role_id=host_role.id,
            ))
        db.commit()

        # Default language setting
        if not db.get(models.ApplicationSetting, "default_language"):
            db.add(models.ApplicationSetting(key="default_language", value=config.DEFAULT_LANGUAGE))
            db.commit()

        # Categories
        for name in REGULAR_CATEGORIES:
            if not db.query(models.Category).filter_by(name=name).first():
                db.add(models.Category(name=name, is_regular=True, on_wheel=True))
        if not db.query(models.Category).filter_by(name=SPECIAL_CATEGORY).first():
            db.add(models.Category(name=SPECIAL_CATEGORY, is_regular=False, on_wheel=False))
        db.commit()

        _remove_ehbed_questions(db)
        _auto_import_initial_workbooks(db)
        _seed_grade_tournaments(db)
        _assign_unscoped_tournament_categories(db)
        _seed_grade_teams(db)
        _sync_updated_theology_workbook(db)
        _verify_deployment_question_data(db)
    finally:
        db.close()


def _auto_import_initial_workbooks(db) -> None:
    """Import bundled workbooks once, if their category has no questions yet."""
    if os.environ.get("ABAKRA_SKIP_AUTOIMPORT"):
        return
    from . import excel_import
    for cat_name, rel in INITIAL_WORKBOOKS.items():
        cat = db.query(models.Category).filter_by(name=cat_name).first()
        if not cat:
            continue
        has_q = db.query(models.Question).filter_by(category_id=cat.id).first()
        if has_q:
            continue
        path = config.BASE_DIR / rel
        if not path.exists():
            continue
        try:
            excel_import.import_questions_workbook(db, path, path.name, cat, user_id=None)
        except Exception:
            # never break startup on import issues
            db.rollback()


def _seed_grade_tournaments(db) -> None:
    """Create the grade tournaments with their own categories and question banks.

    Idempotent: existing tournaments/categories are reused, and a category's
    workbook is imported only while that category has no questions.
    """
    if os.environ.get("ABAKRA_SKIP_AUTOIMPORT"):
        return
    from . import excel_import, game
    for t_name, categories in GRADE_TOURNAMENTS.items():
        cat_ids: list[int] = []
        for cat_name, rel in categories:
            cat = db.query(models.Category).filter_by(name=cat_name).first()
            if not cat:
                cat = models.Category(name=cat_name, is_regular=True, on_wheel=True)
                db.add(cat)
                db.commit()
            cat_ids.append(cat.id)
            path = config.BASE_DIR / rel
            if path.exists() and not db.query(models.Question).filter_by(category_id=cat.id).first():
                try:
                    excel_import.import_questions_workbook(db, path, path.name, cat, user_id=None)
                except Exception:
                    db.rollback()

        # Only assign categories when the tournament is first created; after
        # that the admin manages the assignment from the categories page.
        if not db.query(models.Tournament).filter_by(name=t_name).first():
            tournament = models.Tournament(name=t_name, status="draft")
            game.set_tournament_category_ids(tournament, cat_ids)
            db.add(tournament)
            db.commit()


def _assign_unscoped_tournament_categories(db) -> None:
    """One-time: give tournaments without an explicit category list the
    categories they were implicitly playing (every unclaimed regular one)."""
    if db.get(models.ApplicationSetting, CATEGORY_SCOPE_KEY):
        return
    from . import game
    tournaments = db.query(models.Tournament).all()
    unscoped = [t for t in tournaments if not game.tournament_category_ids(t)]
    if unscoped:
        claimed = {cid for t in tournaments for cid in game.tournament_category_ids(t)}
        ids = [c.id for c in db.query(models.Category).filter_by(is_regular=True)
               .order_by(models.Category.id) if c.id not in claimed]
        for t in unscoped:
            game.set_tournament_category_ids(t, ids)
    db.add(models.ApplicationSetting(key=CATEGORY_SCOPE_KEY, value=str(len(unscoped))))
    db.commit()


def _seed_grade_teams(db) -> None:
    """One-time: add the starter teams to both grade tournaments. Runs once
    (guarded by a setting) so later deletes/renames are respected."""
    if os.environ.get("ABAKRA_SKIP_AUTOIMPORT") or db.get(models.ApplicationSetting, GRADE_TEAMS_KEY):
        return
    tournaments = [t for t in (db.query(models.Tournament).filter_by(name=n).first()
                               for n in GRADE_TOURNAMENTS) if t]
    for name in GRADE_TEAMS:
        team = db.query(models.Team).filter_by(name=name).first()
        if not team:
            team = models.Team(name=name, member_count=0, is_active=True)
            db.add(team)
            db.flush()
        for t in tournaments:
            if not db.query(models.TournamentTeam).filter_by(tournament_id=t.id, team_id=team.id).first():
                db.add(models.TournamentTeam(tournament_id=t.id, team_id=team.id))
    db.add(models.ApplicationSetting(key=GRADE_TEAMS_KEY, value=",".join(GRADE_TEAMS)))
    db.commit()


def _remove_ehbed_questions(db) -> int:
    """One-time cleanup for estimate questions imported by the retired section."""
    if os.environ.get("ABAKRA_SKIP_AUTOIMPORT") or db.get(models.ApplicationSetting, EHED_CLEANUP_KEY):
        return 0
    questions = db.query(models.Question).filter_by(qtype="estimate").all()
    question_ids = [q.id for q in questions]
    source_ids = {q.source_id for q in questions}
    stored_paths: list[Path] = []

    if question_ids:
        db.query(models.ScoreEvent).filter(
            models.ScoreEvent.question_id.in_(question_ids)
        ).update({"question_id": None}, synchronize_session=False)
        db.query(models.QuestionUsage).filter(
            models.QuestionUsage.question_id.in_(question_ids)
        ).delete(synchronize_session=False)
        for session in db.query(models.GameSession).filter(models.GameSession.state_json.isnot(None)).all():
            try:
                state = json.loads(session.state_json)
            except (TypeError, json.JSONDecodeError):
                continue
            changed = False
            if state.get("current_section") == 6:
                state["current_section"] = 0
                session.current_section = 0
                changed = True
            if (state.get("current") or {}).get("question_id") in question_ids:
                state["current"] = None
                state["buzzer"] = {"locked": False, "team": None}
                changed = True
            if state.get("sections", {}).pop("6", None) is not None:
                changed = True
            if changed:
                session.state_json = json.dumps(state, ensure_ascii=False)
        db.query(models.Question).filter(models.Question.id.in_(question_ids)).delete(synchronize_session=False)

    for source_id in source_ids:
        if db.query(models.Question).filter_by(source_id=source_id).first():
            continue
        source = db.get(models.QuestionSource, source_id)
        if source:
            stored_paths.append(config.WORKBOOK_STORE / source.stored_filename)
        db.query(models.QuestionImport).filter_by(source_id=source_id).delete(synchronize_session=False)
        if source:
            db.delete(source)

    db.add(models.ApplicationSetting(key=EHED_CLEANUP_KEY, value=str(len(question_ids))))
    db.commit()
    for path in stored_paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    return len(question_ids)


def _sync_updated_theology_workbook(db) -> dict | None:
    """Import only workbook rows not already in the production question bank."""
    if os.environ.get("ABAKRA_SKIP_AUTOIMPORT"):
        return None
    from . import excel_import, question_store as qs
    path = config.BASE_DIR / INITIAL_WORKBOOKS["كتاب لاهوت"]
    category = db.query(models.Category).filter_by(name="كتاب لاهوت").first()
    if not category or not path.exists():
        return None
    current_hash = qs.file_hash(path)
    already_synced = db.query(models.QuestionSource).filter_by(
        original_name=path.name, file_hash=current_hash
    ).first()
    if already_synced:
        return None
    try:
        return excel_import.import_questions_workbook(db, path, path.name, category, user_id=None)
    except Exception:
        db.rollback()
        return None


def _verify_deployment_question_data(db) -> None:
    """Fail startup if the requested production question state was not reached."""
    if os.environ.get("ABAKRA_SKIP_AUTOIMPORT"):
        return
    from . import question_store as qs
    estimate_count = db.query(models.Question).filter_by(qtype="estimate").count()
    category = db.query(models.Category).filter_by(name="كتاب لاهوت").first()
    theology_count = (
        db.query(models.Question).filter_by(category_id=category.id).count() if category else 0
    )
    path = config.BASE_DIR / INITIAL_WORKBOOKS["كتاب لاهوت"]
    current_source = None
    if path.exists():
        current_source = db.query(models.QuestionSource).filter_by(
            original_name=path.name, file_hash=qs.file_hash(path)
        ).first()
    if estimate_count or theology_count < 81 or not current_source:
        raise RuntimeError(
            f"question data verification failed: estimate={estimate_count}, theology={theology_count}, "
            f"current_theology_source={bool(current_source)}"
        )
