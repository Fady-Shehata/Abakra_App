"""HTML page routes."""
from __future__ import annotations

import datetime as dt
import json

from fastapi import APIRouter, Depends, Form, Request, UploadFile, File
from fastapi.responses import RedirectResponse, HTMLResponse
from sqlalchemy.orm import Session

from . import config, models, security, i18n, standings as standings_mod, game as game_engine, scoring, match_service, scope
from .database import get_db
from .deps import render
from .security import get_current_user, require_login, require_admin

router = APIRouter()


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #
@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(get_db)):
    if get_current_user(request, db):
        return RedirectResponse("/", 302)
    return render(request, db, "login.html", error=None)


@router.post("/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...),
                 db: Session = Depends(get_db)):
    user = db.query(models.User).filter_by(username=username.strip()).first()
    lang = i18n.resolve_language(request, db)
    tr = i18n.Translator(lang)
    if not user or not user.is_active:
        return render(request, db, "login.html", error=tr.t("invalid_credentials"))
    if security.is_locked(user):
        return render(request, db, "login.html", error=tr.t("account_locked"))
    if not security.verify_password(user.password_hash, password):
        security.register_failed_attempt(db, user)
        return render(request, db, "login.html", error=tr.t("invalid_credentials"))
    security.reset_attempts(db, user)
    request.session["user_id"] = user.id
    security.audit(db, user.id, "login", user.username)
    return RedirectResponse("/", 302)


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", 302)


@router.post("/lang")
def set_lang(request: Request, lang: str = Form(...)):
    if lang in config.SUPPORTED_LANGUAGES:
        request.session["lang"] = lang
    ref = request.headers.get("referer", "/")
    return RedirectResponse(ref, 302)


@router.post("/scope")
def set_scope(request: Request, tournament_id: str = Form(""), db: Session = Depends(get_db),
              user: models.User = Depends(require_login)):
    from urllib.parse import urlparse
    tid = int(tournament_id) if tournament_id.isdigit() and db.get(models.Tournament, int(tournament_id)) else None
    scope.set_current_tournament(request, tid)
    path = urlparse(request.headers.get("referer", "/")).path or "/"
    if not path.startswith("/") or path.startswith("//"):
        path = "/"
    if path.startswith("/tournaments/"):  # a tournament's own page follows the switch
        path = f"/tournaments/{tid}" if tid else "/tournaments"
    return RedirectResponse(path, 302)


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #
@router.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if not user:
        return RedirectResponse("/login", 302)
    if user.role_name == config.ROLE_HOST:
        return RedirectResponse("/my-matches", 302)
    return dashboard(request, db, user)


def dashboard(request: Request, db: Session, user: models.User):
    tour = scope.current_tournament(request, db)
    matches_q = db.query(models.Match)
    if tour is not None:
        matches_q = matches_q.filter(models.Match.tournament_id == tour.id)
        total_teams = len(tour.teams)
        active_tournaments = 1 if tour.status == "active" else 0
    else:
        total_teams = db.query(models.Team).count()
        active_tournaments = db.query(models.Tournament).filter_by(status="active").count()
    completed = matches_q.filter(models.Match.status == "completed").count()
    scheduled = matches_q.filter(models.Match.status.in_(["scheduled", "ready"])).count()
    remaining = matches_q.filter(models.Match.status != "completed").count()
    hosts = db.query(models.User).join(models.Role).filter(models.Role.name == config.ROLE_HOST,
                                                           models.User.is_active == True).count()  # noqa: E712
    # stats
    top_match = matches_q.filter(models.Match.status == "completed").order_by(
        (models.Match.score_a + models.Match.score_b).desc()).first()
    cat_counts = []
    for c in scope.visible_categories(db, tour):
        if not c.is_regular:
            continue
        cnt = db.query(models.Question).filter_by(category_id=c.id, is_active=True).count()
        cat_counts.append({"name": c.name, "count": cnt})
    warnings = [c for c in cat_counts if c["count"] < 10]
    stats = {
        "total_teams": total_teams,
        "active_tournaments": active_tournaments,
        "completed_matches": completed,
        "scheduled_matches": scheduled,
        "remaining_matches": remaining,
        "active_hosts": hosts,
        "cat_counts": cat_counts,
        "warnings": warnings,
        "top_match": top_match,
    }
    tournaments = ([tour] if tour is not None else
                   db.query(models.Tournament).order_by(models.Tournament.created_at.desc()).all())
    group_results = []
    for tr in tournaments:
        groups = []
        for g in tr.groups:
            rows = standings_mod.compute_group_standings(db, tr, g)
            completed_matches = db.query(models.Match).filter_by(
                tournament_id=tr.id,
                group_id=g.id,
                status="completed",
            ).count()
            groups.append({"group": g, "rows": rows, "completed_matches": completed_matches})
        if groups:
            group_results.append({"tournament": tr, "groups": groups})
    return render(request, db, "dashboard.html", user=user, stats=stats,
                  tournaments=tournaments, group_results=group_results)


# --------------------------------------------------------------------------- #
# Teams
# --------------------------------------------------------------------------- #
def _render_teams(request: Request, db: Session, user: models.User,
                  tournament_filter: int | None = None, summary: dict | None = None):
    tournaments = db.query(models.Tournament).order_by(models.Tournament.id).all()
    membership: dict[int, set[int]] = {}
    for tt in db.query(models.TournamentTeam).all():
        membership.setdefault(tt.team_id, set()).add(tt.tournament_id)
    teams = db.query(models.Team).order_by(models.Team.name).all()
    if tournament_filter is None:
        current = scope.current_tournament(request, db)
        tournament_filter = current.id if current else None
    if tournament_filter:
        teams = [tm for tm in teams if tournament_filter in membership.get(tm.id, set())]
    return render(request, db, "teams.html", user=user, teams=teams, summary=summary,
                  tournaments=tournaments, membership=membership,
                  tournament_filter=tournament_filter)


def _team_has_matches(db: Session, tournament_id: int, team_id: int) -> bool:
    return db.query(models.Match).filter(
        models.Match.tournament_id == tournament_id,
        (models.Match.team_a_id == team_id) | (models.Match.team_b_id == team_id),
    ).first() is not None


def _assign_team_tournaments(db: Session, team_id: int, tournament_ids: list[int],
                             remove_others: bool = True) -> list[int]:
    """Put a team in the given tournaments. With ``remove_others`` it is also
    taken out of the rest, except tournaments where it already has matches.
    Returns ids of tournaments it was kept in because of matches."""
    wanted = set(tournament_ids)
    valid = {tid for (tid,) in db.query(models.Tournament.id).all()}
    current = {tt.tournament_id: tt for tt in db.query(models.TournamentTeam).filter_by(team_id=team_id)}
    kept: list[int] = []
    team = db.get(models.Team, team_id)
    for tid in wanted & valid - set(current):
        if team and scope.team_name_taken(db, tid, team.name, exclude_team_id=team_id):
            continue  # that tournament already has a team with this name
        db.add(models.TournamentTeam(tournament_id=tid, team_id=team_id))
    if remove_others:
        for tid, row in current.items():
            if tid in wanted:
                continue
            if _team_has_matches(db, tid, team_id):
                kept.append(tid)
                continue
            db.delete(row)
    return kept


@router.get("/teams", response_class=HTMLResponse)
def teams_page(request: Request, tournament: str = "", db: Session = Depends(get_db),
               user: models.User = Depends(require_admin)):
    tid = int(tournament) if tournament.isdigit() else None
    return _render_teams(request, db, user, tournament_filter=tid)


@router.post("/teams/{team_id}/tournaments")
def team_set_tournaments(team_id: int, tournament_ids: list[int] = Form(default=[]),
                         back: str = Form("/teams"),
                         db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    if db.get(models.Team, team_id):
        _assign_team_tournaments(db, team_id, tournament_ids)
        db.commit()
        security.audit(db, user.id, "assign_team_tournaments",
                       f"team={team_id} tournaments={sorted(tournament_ids)}")
    return RedirectResponse(back if back.startswith("/teams") else "/teams", 302)


@router.post("/teams/create")
def team_create(request: Request, name: str = Form(...), level: str = Form(""),
                member_count: int = Form(0),
                members: str = Form(""), member_names: list[str] = Form(default=[]), status: str = Form("active"),
                tournament_ids: list[int] = Form(default=[]),
                db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    names = [m.strip() for m in member_names if m and m.strip()]
    if not names and members.strip():
        names = [m.strip() for m in members.replace("\r", "").split("\n") if m.strip()]
    # keep manual entry clean and prevent accidental duplicates
    unique_names: list[str] = []
    seen = set()
    for n in names:
        key = n.casefold()
        if key in seen:
            continue
        seen.add(key)
        unique_names.append(n)
    team_name = name.strip()
    # Each selected tournament gets its own team; names are unique per tournament.
    targets: list[int | None] = sorted(set(tournament_ids)) or [None]
    created = 0
    for tid in targets:
        if tid is not None and not db.get(models.Tournament, tid):
            continue
        if not team_name or scope.team_name_taken(db, tid, team_name):
            continue
        team = models.Team(name=team_name, level=(level.strip() or None),
                           is_active=(status == "active"))
        for n in unique_names:
            team.members.append(models.TeamMember(name=n))
        team.member_count = len(unique_names) if unique_names else member_count
        db.add(team)
        db.flush()
        if tid is not None:
            db.add(models.TournamentTeam(tournament_id=tid, team_id=team.id))
        created += 1
    if created:
        db.commit()
        security.audit(db, user.id, "create_team", f"{team_name} x{created}")
    return RedirectResponse("/teams", 302)


@router.post("/teams/{team_id}/update")
def team_update(team_id: int, name: str = Form(...), level: str = Form(""),
                status: str = Form("active"),
                db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    team = db.get(models.Team, team_id)
    if not team:
        return RedirectResponse("/teams", 302)
    new_name = (name or "").strip()
    if new_name and new_name != team.name:
        # names are unique within each tournament the team plays in
        tids = [tt.tournament_id for tt in db.query(models.TournamentTeam).filter_by(team_id=team.id)] or [None]
        clash = any(scope.team_name_taken(db, tid, new_name, exclude_team_id=team.id) for tid in tids)
        if not clash:
            team.name = new_name
    team.level = (level or "").strip() or None
    team.is_active = (status == "active")
    db.commit()
    security.audit(db, user.id, "update_team", f"team={team_id}")
    return RedirectResponse("/teams", 302)


@router.post("/teams/{team_id}/members")
def team_members_update(team_id: int, member_names: list[str] = Form(default=[]),
                        db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    team = db.get(models.Team, team_id)
    if not team:
        return RedirectResponse("/teams", 302)

    cleaned: list[str] = []
    seen = set()
    for raw in member_names:
        n = (raw or "").strip()
        if not n:
            continue
        key = n.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(n)

    team.members.clear()
    for n in cleaned:
        team.members.append(models.TeamMember(name=n))
    team.member_count = len(cleaned)
    db.commit()
    security.audit(db, user.id, "update_team_members", f"team={team_id} count={len(cleaned)}")
    return RedirectResponse("/teams", 302)


@router.post("/teams/{team_id}/delete")
def team_delete(team_id: int, db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    team = db.get(models.Team, team_id)
    if team:
        db.delete(team)
        db.commit()
        security.audit(db, user.id, "delete_team", str(team_id))
    return RedirectResponse("/teams", 302)


@router.post("/teams/import")
async def teams_import(request: Request, file: UploadFile = File(...),
                       tournament_ids: list[int] = Form(default=[]),
                       db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    from . import excel_import
    valid = [tid for tid in sorted(set(tournament_ids)) if db.get(models.Tournament, tid)]
    summary = await _save_and_run(
        file, lambda p, n: excel_import.import_teams_workbook(db, p, n, tournament_ids=valid))
    return _render_teams(request, db, user, summary=summary)


# --------------------------------------------------------------------------- #
# Categories
# --------------------------------------------------------------------------- #
@router.get("/categories", response_class=HTMLResponse)
def categories_page(request: Request, db: Session = Depends(get_db),
                    user: models.User = Depends(require_admin)):
    current = scope.current_tournament(request, db)
    cats = scope.visible_categories(db, current)
    counts = {c.id: db.query(models.Question).filter_by(category_id=c.id, is_active=True).count()
              for c in cats}
    tournaments = db.query(models.Tournament).order_by(models.Tournament.id).all()
    assigned = {t.id: set(game_engine.tournament_category_ids(t)) for t in tournaments}
    return render(request, db, "categories.html", user=user, categories=cats, counts=counts,
                  tournaments=tournaments, assigned=assigned)


def _assign_category_tournaments(db: Session, cid: int, tournament_ids: list[int]) -> None:
    """Make ``cid`` belong to exactly the given tournaments."""
    wanted = set(tournament_ids)
    for t in db.query(models.Tournament).all():
        ids = game_engine.tournament_category_ids(t)
        if t.id in wanted and cid not in ids:
            game_engine.set_tournament_category_ids(t, ids + [cid])
        elif t.id not in wanted and cid in ids:
            game_engine.set_tournament_category_ids(t, [i for i in ids if i != cid])


@router.post("/categories/{cid}/tournaments")
def category_set_tournaments(cid: int, tournament_ids: list[int] = Form(default=[]),
                             db: Session = Depends(get_db),
                             user: models.User = Depends(require_admin)):
    cat = db.get(models.Category, cid)
    if cat:
        _assign_category_tournaments(db, cid, tournament_ids)
        db.commit()
        security.audit(db, user.id, "assign_category_tournaments",
                       f"id={cid} tournaments={sorted(tournament_ids)}")
    return RedirectResponse("/categories", 302)


@router.post("/categories/create")
def category_create(name: str = Form(...), is_regular: str = Form("on"),
                    on_wheel: str = Form("on"), db: Session = Depends(get_db),
                    user: models.User = Depends(require_admin)):
    if not db.query(models.Category).filter_by(name=name.strip()).first():
        db.add(models.Category(name=name.strip(), is_regular=(is_regular == "on"),
                               on_wheel=(on_wheel == "on")))
        db.commit()
        security.audit(db, user.id, "create_category", name)
    return RedirectResponse("/categories", 302)


@router.post("/categories/bulk-create")
def category_bulk_create(names: list[str] = Form(default=[]),
                         is_regular: str = Form("on"), on_wheel: str = Form("on"),
                         tournament_ids: list[int] = Form(default=[]),
                         db: Session = Depends(get_db),
                         user: models.User = Depends(require_admin)):
    seen: set[str] = set()
    created = 0
    for raw in names:
        name = (raw or "").strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        if db.query(models.Category).filter_by(name=name).first():
            continue
        cat = models.Category(name=name,
                              is_regular=(is_regular == "on"),
                              on_wheel=(on_wheel == "on"))
        db.add(cat)
        db.flush()
        if tournament_ids:
            _assign_category_tournaments(db, cat.id, tournament_ids)
        created += 1
    if created:
        db.commit()
        security.audit(db, user.id, "bulk_create_categories", f"n={created}")
    return RedirectResponse("/categories", 302)


@router.post("/categories/{cid}/toggle-regular")
def category_toggle_regular(cid: int, db: Session = Depends(get_db),
                            user: models.User = Depends(require_admin)):
    cat = db.get(models.Category, cid)
    if cat:
        cat.is_regular = not cat.is_regular
        db.commit()
    return RedirectResponse("/categories", 302)


@router.post("/categories/{cid}/toggle-wheel")
def category_toggle_wheel(cid: int, db: Session = Depends(get_db),
                          user: models.User = Depends(require_admin)):
    cat = db.get(models.Category, cid)
    if cat:
        cat.on_wheel = not cat.on_wheel
        db.commit()
    return RedirectResponse("/categories", 302)


@router.post("/categories/{cid}/rename")
def category_rename(cid: int, name: str = Form(...),
                    db: Session = Depends(get_db),
                    user: models.User = Depends(require_admin)):
    cat = db.get(models.Category, cid)
    new_name = (name or "").strip()
    if cat and new_name:
        existing = db.query(models.Category).filter(
            models.Category.name == new_name,
            models.Category.id != cid,
        ).first()
        if not existing:
            cat.name = new_name
            db.commit()
            security.audit(db, user.id, "rename_category", f"id={cid} name={new_name}")
    return RedirectResponse("/categories", 302)


@router.post("/categories/{cid}/delete")
def category_delete(cid: int, db: Session = Depends(get_db),
                    user: models.User = Depends(require_admin)):
    cat = db.get(models.Category, cid)
    if cat:
        name = cat.name
        question_ids = [
            row[0] for row in db.query(models.Question.id)
            .filter_by(category_id=cid)
            .all()
        ]
        if question_ids:
            db.query(models.ScoreEvent).filter(
                models.ScoreEvent.question_id.in_(question_ids)
            ).update({"question_id": None}, synchronize_session=False)
            db.query(models.QuestionUsage).filter(
                models.QuestionUsage.question_id.in_(question_ids)
            ).delete(synchronize_session=False)
            db.query(models.Question).filter(
                models.Question.id.in_(question_ids)
            ).delete(synchronize_session=False)
        for session in db.query(models.GameSession).filter(models.GameSession.state_json.isnot(None)).all():
            state = game_engine.load_state(session)
            changed = False
            current = state.get("current")
            if current and current.get("category_id") == cid:
                state["current"] = None
                state["buzzer"] = {"locked": False, "team": None}
                changed = True
            for section_state in state.get("sections", {}).values():
                plan = section_state.get("plan")
                if not isinstance(plan, list):
                    continue
                next_plan = [slot for slot in plan if slot.get("category_id") != cid]
                if len(next_plan) != len(plan):
                    section_state["plan"] = next_plan
                    section_state["index"] = min(section_state.get("index", 0), len(next_plan))
                    changed = True
            if changed:
                session.state_json = json.dumps(state, ensure_ascii=False)
        db.query(models.QuestionImport).filter_by(category_id=cid).delete(synchronize_session=False)
        _assign_category_tournaments(db, cid, [])
        db.delete(cat)
        db.commit()
        security.audit(db, user.id, "delete_category", f"id={cid} name={name} questions={len(question_ids)}")
    return RedirectResponse("/categories", 302)


# --------------------------------------------------------------------------- #
# Sections
# --------------------------------------------------------------------------- #
@router.get("/sections", response_class=HTMLResponse)
def sections_page(request: Request, db: Session = Depends(get_db),
                  user: models.User = Depends(require_admin)):
    tour = scope.current_tournament(request, db)
    return render(
        request, db, "sections.html",
        user=user,
        sections=scoring.load_section_config(db, tournament=tour),
        section_templates=list(scoring.SECTION_TEMPLATES.values()),
        own_sections=scoring.tournament_has_own_sections(tour),
    )


@router.post("/sections/reset")
def sections_reset(request: Request, db: Session = Depends(get_db),
                   user: models.User = Depends(require_admin)):
    tour = scope.current_tournament(request, db)
    if tour is not None:
        scoring.save_section_config(db, None, tournament=tour)
        security.audit(db, user.id, "reset_sections", f"t={tour.id}")
    return RedirectResponse("/sections", 302)


@router.post("/sections/create")
def section_create(request: Request, name: str = Form(""), template_id: int = Form(2), order: int = Form(99),
                   db: Session = Depends(get_db),
                   user: models.User = Depends(require_admin)):
    tour = scope.current_tournament(request, db)
    rows = scoring.load_section_config(db, tournament=tour)
    template_id = template_id if template_id in scoring.SECTION_TEMPLATES else 2
    new_id = max([row["id"] for row in rows] + [5]) + 1
    section_name = (name or "").strip() or scoring.SECTION_TEMPLATES[template_id]["name"]
    rows.append({
        "id": new_id,
        "name": section_name,
        "order": order,
        "template_id": template_id,
        "enabled": True,
        "built_in": False,
    })
    scoring.save_section_config(db, rows, tournament=tour)
    security.audit(db, user.id, "create_section", f"id={new_id} template={template_id}")
    return RedirectResponse("/sections", 302)


@router.post("/sections/{sid}/update")
def section_update(request: Request, sid: int, name: str = Form(""), template_id: int = Form(2),
                   order: int = Form(99), enabled: str = Form(""),
                   db: Session = Depends(get_db),
                   user: models.User = Depends(require_admin)):
    tour = scope.current_tournament(request, db)
    rows = scoring.load_section_config(db, tournament=tour)
    template_id = template_id if template_id in scoring.SECTION_TEMPLATES else 2
    for row in rows:
        if row["id"] == sid:
            row["name"] = (name or "").strip() or row["name"]
            row["template_id"] = template_id
            row["order"] = order
            row["enabled"] = enabled == "on"
            break
    scoring.save_section_config(db, rows, tournament=tour)
    security.audit(db, user.id, "update_section", f"id={sid} template={template_id}")
    return RedirectResponse("/sections", 302)


@router.post("/sections/{sid}/delete")
def section_delete(request: Request, sid: int, db: Session = Depends(get_db),
                   user: models.User = Depends(require_admin)):
    tour = scope.current_tournament(request, db)
    rows = scoring.load_section_config(db, tournament=tour)
    changed = False
    next_rows = []
    for row in rows:
        if row["id"] != sid:
            next_rows.append(row)
            continue
        changed = True
        if row.get("built_in"):
            row["enabled"] = False
            next_rows.append(row)
    if changed:
        scoring.save_section_config(db, next_rows, tournament=tour)
        security.audit(db, user.id, "delete_section", f"id={sid}")
    return RedirectResponse("/sections", 302)


# --------------------------------------------------------------------------- #
# Questions
# --------------------------------------------------------------------------- #
def _render_questions(request: Request, db: Session, user: models.User, summary: dict | None = None):
    from . import question_store as qs
    current = scope.current_tournament(request, db)
    cats = scope.visible_categories(db, current)
    cat_ids = [c.id for c in cats]
    counts = {c.id: db.query(models.Question).filter_by(category_id=c.id, is_active=True).count()
              for c in cats}
    imports_q = db.query(models.QuestionImport)
    questions_q = db.query(models.Question)
    if current is not None:
        imports_q = imports_q.filter(models.QuestionImport.category_id.in_(cat_ids))
        questions_q = questions_q.filter(models.Question.category_id.in_(cat_ids))
    imports = imports_q.order_by(models.QuestionImport.created_at.desc()).limit(10).all()
    questions = (
        questions_q
        .order_by(models.Question.category_id, models.Question.id.desc())
        .limit(500)
        .all()
    )
    q_rows = []
    for q in questions:
        content = qs.render_question(db, q, include_answer=True) or {}
        src = q.source
        q_rows.append({
            "id": q.id,
            "category_id": q.category_id,
            "code": q.question_code,
            "qtype": q.qtype,
            "text": (content.get("text") or "").strip(),
            "answer": (content.get("answer") or "").strip(),
            "choices": content.get("choices") or [],
            "explanation": (content.get("explanation") or "").strip(),
            "difficulty": q.difficulty or "",
            "is_active": q.is_active,
            "source_kind": src.kind if src else "import",
        })
    return render(request, db, "questions.html", user=user, categories=cats, counts=counts,
                  imports=imports, summary=summary, questions=q_rows)


@router.get("/questions", response_class=HTMLResponse)
def questions_page(request: Request, db: Session = Depends(get_db),
                   user: models.User = Depends(require_admin)):
    return _render_questions(request, db, user)


@router.post("/questions/manual")
def question_manual(request: Request, category_id: int = Form(...), text: str = Form(...),
                    qtype: str = Form("mc"), a: str = Form(""), b: str = Form(""),
                    c: str = Form(""), d: str = Form(""), answer: str = Form(...),
                    explanation: str = Form(""), difficulty: str = Form(""),
                    db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    from . import manual_questions
    cat = db.get(models.Category, category_id)
    if cat:
        manual_questions.add_manual_question(db, cat, text.strip(), qtype,
                                             [a, b, c, d], answer.strip(), explanation, difficulty)
        security.audit(db, user.id, "manual_question", cat.name)
    return RedirectResponse("/questions", 302)


@router.post("/questions/import")
async def questions_import(request: Request, category_id: int = Form(...),
                           file: UploadFile = File(...), db: Session = Depends(get_db),
                           user: models.User = Depends(require_admin)):
    from . import excel_import
    cat = db.get(models.Category, category_id)
    summary = await _save_and_run(
        file, lambda p, n: excel_import.import_questions_workbook(db, p, n, cat, user.id))
    # Re-render the full questions page (with the manage table) instead of a
    # thin summary-only shell so the admin can immediately review results.
    return _render_questions(request, db, user, summary=summary)


@router.post("/questions/{qid}/toggle-active")
def question_toggle_active(qid: int, db: Session = Depends(get_db),
                           user: models.User = Depends(require_admin)):
    q = db.get(models.Question, qid)
    if q:
        q.is_active = not q.is_active
        db.commit()
        security.audit(db, user.id, "toggle_question_active", f"q={qid} active={q.is_active}")
    return RedirectResponse("/questions", 302)


@router.post("/questions/{qid}/move")
def question_move(qid: int, category_id: int = Form(...),
                  db: Session = Depends(get_db),
                  user: models.User = Depends(require_admin)):
    q = db.get(models.Question, qid)
    cat = db.get(models.Category, category_id)
    if q and cat:
        q.category_id = cat.id
        db.commit()
        security.audit(db, user.id, "move_question", f"q={qid} to={cat.name}")
    return RedirectResponse("/questions", 302)


@router.post("/questions/{qid}/delete")
def question_delete(qid: int, db: Session = Depends(get_db),
                    user: models.User = Depends(require_admin)):
    q = db.get(models.Question, qid)
    if q:
        code = q.question_code
        # Referenced by QuestionUsage rows — soft delete (deactivate) if the
        # question has ever been used so historical reports remain intact.
        used = db.query(models.QuestionUsage).filter_by(question_id=qid).first()
        if used:
            q.is_active = False
        else:
            db.delete(q)
        db.commit()
        security.audit(db, user.id, "delete_question", f"q={qid} code={code} soft={bool(used)}")
    return RedirectResponse("/questions", 302)


@router.post("/questions/{qid}/edit")
def question_edit(qid: int, text: str = Form(...), qtype: str = Form("mc"),
                  a: str = Form(""), b: str = Form(""),
                  c: str = Form(""), d: str = Form(""),
                  answer: str = Form(...), explanation: str = Form(""),
                  difficulty: str = Form(""),
                  db: Session = Depends(get_db),
                  user: models.User = Depends(require_admin)):
    from . import manual_questions
    q = db.get(models.Question, qid)
    if not q:
        return RedirectResponse("/questions", 302)
    src = q.source
    if not src or src.kind != "manual":
        # Imported workbooks are immutable — refuse to rewrite them.
        return RedirectResponse("/questions", 302)
    manual_questions.edit_manual_question(
        db, q, text.strip(), qtype, [a, b, c, d], answer.strip(), explanation, difficulty,
    )
    security.audit(db, user.id, "edit_question", f"q={qid} code={q.question_code}")
    return RedirectResponse("/questions", 302)


# --------------------------------------------------------------------------- #
# Tournaments
# --------------------------------------------------------------------------- #
@router.get("/tournaments", response_class=HTMLResponse)
def tournaments_page(request: Request, db: Session = Depends(get_db),
                     user: models.User = Depends(require_admin)):
    tournaments = db.query(models.Tournament).order_by(models.Tournament.created_at.desc()).all()
    return render(request, db, "tournaments.html", user=user, tournaments=tournaments)


@router.post("/tournaments/create")
def tournament_create(name: str = Form(...), description: str = Form(""),
                      start_date: str = Form(""), end_date: str = Form(""),
                      db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    def parse(d):
        try:
            return dt.datetime.strptime(d, "%Y-%m-%d")
        except Exception:
            return None
    t = models.Tournament(name=name.strip(), description=description,
                          start_date=parse(start_date), end_date=parse(end_date), status="draft")
    db.add(t)
    db.commit()
    security.audit(db, user.id, "create_tournament", t.name)
    return RedirectResponse(f"/tournaments/{t.id}", 302)


@router.get("/tournaments/{tid}", response_class=HTMLResponse)
def tournament_detail(tid: int, request: Request, db: Session = Depends(get_db),
                      user: models.User = Depends(require_admin)):
    t = db.get(models.Tournament, tid)
    if not t:
        return RedirectResponse("/tournaments", 302)
    scope.set_current_tournament(request, t.id)  # opening a tournament switches to it
    part_ids = {tt.team_id for tt in t.teams}
    taken = {scope.team_name_key(tt.team.name) for tt in t.teams if tt.team}
    all_teams = [tm for tm in db.query(models.Team).filter_by(is_active=True).order_by(models.Team.name).all()
                 if tm.id in part_ids or scope.team_name_key(tm.name) not in taken]
    group_tables = []
    for g in t.groups:
        group_tables.append({"group": g, "rows": standings_mod.compute_group_standings(db, t, g)})
    # team_id -> 0-based group index (for the manual assignment form)
    group_index_by_team: dict[int, int] = {}
    for i, g in enumerate(t.groups):
        for gm in g.members:
            group_index_by_team[gm.team_id] = i
    hosts = db.query(models.User).join(models.Role).filter(models.Role.name == config.ROLE_HOST).all()
    bracket = _bracket_view(db, t)
    return render(request, db, "tournament_detail.html", user=user, tour=t, all_teams=all_teams,
                  part_ids=part_ids, group_tables=group_tables, hosts=hosts, bracket=bracket,
                  matches=t.matches, group_index_by_team=group_index_by_team)


def _bracket_view(db: Session, t: models.Tournament):
    rounds = db.query(models.BracketRound).filter_by(tournament_id=t.id).order_by(
        models.BracketRound.order_index).all()
    view = []
    for r in rounds:
        slots = db.query(models.BracketSlot).filter_by(round_id=r.id).order_by(
            models.BracketSlot.position).all()
        srows = []
        for s in slots:
            ta = db.get(models.Team, s.team_a_id) if s.team_a_id else None
            tb = db.get(models.Team, s.team_b_id) if s.team_b_id else None
            match = db.get(models.Match, s.match_id) if s.match_id else None
            srows.append({"slot": s, "team_a": ta, "team_b": tb, "match": match})
        view.append({"round": r, "slots": srows})
    return view


@router.post("/tournaments/{tid}/add-team")
def tournament_add_team(tid: int, team_id: int = Form(...), db: Session = Depends(get_db),
                        user: models.User = Depends(require_admin)):
    team = db.get(models.Team, team_id)
    if team and db.get(models.Tournament, tid) and \
            not db.query(models.TournamentTeam).filter_by(tournament_id=tid, team_id=team_id).first() and \
            not scope.team_name_taken(db, tid, team.name):
        db.add(models.TournamentTeam(tournament_id=tid, team_id=team_id))
        db.commit()
    return RedirectResponse(f"/tournaments/{tid}", 302)


@router.post("/tournaments/{tid}/add-teams")
def tournament_add_teams(tid: int, team_ids: list[int] = Form(default=[]),
                         db: Session = Depends(get_db),
                         user: models.User = Depends(require_admin)):
    added = 0
    for team_id in team_ids:
        if not team_id:
            continue
        exists = db.query(models.TournamentTeam).filter_by(
            tournament_id=tid, team_id=team_id).first()
        team = db.get(models.Team, team_id)
        if exists or not team or scope.team_name_taken(db, tid, team.name):
            continue
        db.add(models.TournamentTeam(tournament_id=tid, team_id=team_id))
        db.flush()
        added += 1
    if added:
        db.commit()
        security.audit(db, user.id, "bulk_add_teams", f"t={tid} n={added}")
    return RedirectResponse(f"/tournaments/{tid}", 302)


@router.post("/tournaments/{tid}/remove-team/{team_id}")
def tournament_remove_team(tid: int, team_id: int,
                           db: Session = Depends(get_db),
                           user: models.User = Depends(require_admin)):
    row = db.query(models.TournamentTeam).filter_by(
        tournament_id=tid, team_id=team_id).first()
    if row:
        db.delete(row)
        db.commit()
        security.audit(db, user.id, "remove_team", f"t={tid} team={team_id}")
    return RedirectResponse(f"/tournaments/{tid}", 302)


@router.post("/tournaments/{tid}/activate")
def tournament_activate(tid: int, db: Session = Depends(get_db),
                        user: models.User = Depends(require_admin)):
    t = db.get(models.Tournament, tid)
    if t:
        t.status = "active"
        db.commit()
    return RedirectResponse(f"/tournaments/{tid}", 302)


@router.post("/tournaments/{tid}/generate-groups")
def tournament_generate_groups(tid: int, num_groups: int = Form(1),
                               db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    from .services import generate_groups
    generate_groups(db, tid, num_groups)
    security.audit(db, user.id, "generate_groups", f"t={tid} n={num_groups}")
    return RedirectResponse(f"/tournaments/{tid}", 302)


@router.post("/tournaments/{tid}/generate-groups-sequential")
def tournament_generate_groups_sequential(
        tid: int, teams_per_group: int = Form(4),
        also_matches: str = Form(""),
        redirect_to: str = Form(""),
        db: Session = Depends(get_db),
        user: models.User = Depends(require_admin)):
    """Sequential fill: first N teams -> group A, next N -> group B, etc."""
    from .services import generate_groups_sequential, generate_group_matches
    generate_groups_sequential(db, tid, teams_per_group)
    if also_matches:
        generate_group_matches(db, tid)
    security.audit(db, user.id, "generate_groups_seq",
                   f"t={tid} per={teams_per_group} matches={bool(also_matches)}")
    return RedirectResponse(redirect_to or f"/tournaments/{tid}", 302)


@router.post("/tournaments/{tid}/generate-group-matches")
def tournament_group_matches(tid: int, db: Session = Depends(get_db),
                             user: models.User = Depends(require_admin),
                             redirect_to: str = Form("")):
    from .services import generate_group_matches
    generate_group_matches(db, tid)
    return RedirectResponse(redirect_to or f"/tournaments/{tid}", 302)


@router.post("/tournaments/{tid}/generate-bracket")
def tournament_generate_bracket(tid: int, qualifiers: int = Form(2),
                                redirect_to: str = Form(""),
                                db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    from .services import generate_knockout
    generate_knockout(db, tid, qualifiers)
    security.audit(db, user.id, "generate_knockout", f"t={tid} q={qualifiers}")
    return RedirectResponse(redirect_to or f"/tournaments/{tid}", 302)


@router.post("/tournaments/{tid}/auto-build")
def tournament_auto_build(tid: int, num_groups: int = Form(1), qualifiers: int = Form(2),
                          include_bracket: str = Form(""),
                          redirect_to: str = Form("/matches"),
                          db: Session = Depends(get_db),
                          user: models.User = Depends(require_admin)):
    """One-shot random build: groups + all pair matches + optional bracket."""
    from .services import generate_groups, generate_group_matches, generate_knockout
    generate_groups(db, tid, max(1, num_groups))
    generate_group_matches(db, tid)
    if include_bracket:
        generate_knockout(db, tid, max(1, qualifiers))
    security.audit(db, user.id, "auto_build",
                   f"t={tid} groups={num_groups} q={qualifiers} bracket={bool(include_bracket)}")
    return RedirectResponse(redirect_to, 302)


@router.post("/tournaments/{tid}/groups/assign")
async def tournament_groups_assign(tid: int, request: Request,
                                   db: Session = Depends(get_db),
                                   user: models.User = Depends(require_admin)):
    """Assign teams to specific groups. Form fields: team_group_<team_id> = <0-based idx>."""
    form = await request.form()
    assignments: dict[int, int] = {}
    for key, value in form.multi_items():
        if not key.startswith("team_group_"):
            continue
        try:
            team_id = int(key.split("_")[-1])
            idx = int(value)
        except (ValueError, TypeError):
            continue
        if idx < 0:
            continue
        assignments[team_id] = idx
    from .services import assign_teams_to_groups
    assign_teams_to_groups(db, tid, assignments)
    security.audit(db, user.id, "manual_groups",
                   f"t={tid} teams={len(assignments)}")
    redirect_to = str(form.get("redirect_to") or "/matches")
    return RedirectResponse(redirect_to, 302)


@router.post("/matches/create")
def match_manual_create(request: Request,
                        tournament_id: int = Form(...),
                        team_a_id: int = Form(...),
                        team_b_id: int = Form(...),
                        stage: str = Form("group"),
                        group_id: int = Form(0),
                        round_name: str = Form(""),
                        scheduled_at: str = Form(""),
                        host_id: int = Form(0),
                        db: Session = Depends(get_db),
                        user: models.User = Depends(require_admin)):
    if team_a_id == team_b_id:
        return RedirectResponse("/matches?err=same_team", 302)
    m = models.Match(
        tournament_id=tournament_id,
        stage=stage or "group",
        group_id=group_id or None,
        round_name=round_name or None,
        team_a_id=team_a_id,
        team_b_id=team_b_id,
        host_id=host_id or None,
        status="scheduled",
    )
    if scheduled_at:
        try:
            m.scheduled_at = dt.datetime.strptime(scheduled_at, "%Y-%m-%dT%H:%M")
        except Exception:
            pass
    if m.host_id and m.team_a_id and m.team_b_id:
        m.status = "ready"
    db.add(m)
    db.commit()
    security.audit(db, user.id, "manual_match",
                   f"t={tournament_id} a={team_a_id} b={team_b_id}")
    return RedirectResponse("/matches", 302)


@router.post("/matches/{mid}/delete")
def match_delete(mid: int, db: Session = Depends(get_db),
                 user: models.User = Depends(require_admin)):
    m = db.get(models.Match, mid)
    if m and m.status in ("scheduled", "ready"):
        db.delete(m)
        db.commit()
        security.audit(db, user.id, "delete_match", f"m={mid}")
    return RedirectResponse("/matches", 302)


@router.post("/matches/{mid}/restart-ready")
def match_restart_ready(mid: int, db: Session = Depends(get_db),
                        user: models.User = Depends(require_admin)):
    m = db.get(models.Match, mid)
    if not m:
        return RedirectResponse("/matches", 302)

    if m.session:
        db.query(models.QuestionUsage).filter_by(session_id=m.session.id).delete(synchronize_session=False)
        m.session.current_section = 0
        m.session.state_json = None
        m.session.status = "ready"
    else:
        m.session = models.GameSession(status="ready")

    db.query(models.ScoreEvent).filter_by(match_id=m.id).delete(synchronize_session=False)
    db.query(models.MatchResult).filter_by(match_id=m.id).delete(synchronize_session=False)

    m.status = "ready"
    m.score_a = 0
    m.score_b = 0
    m.winner_team_id = None
    m.is_draw = False
    m.points_a = 0
    m.points_b = 0
    m.started_at = None
    m.completed_at = None
    db.add(m)
    db.commit()
    security.audit(db, user.id, "restart_match_ready", f"m={mid}")
    return RedirectResponse("/matches", 302)


@router.post("/matches/{mid}/edit")
def match_edit(mid: int,
               team_a_id: int = Form(...),
               team_b_id: int = Form(...),
               stage: str = Form("group"),
               group_id: int = Form(0),
               round_name: str = Form(""),
               scheduled_at: str = Form(""),
               host_id: int = Form(0),
               db: Session = Depends(get_db),
               user: models.User = Depends(require_admin)):
    m = db.get(models.Match, mid)
    if not m:
        return RedirectResponse("/matches", 302)
    if m.status not in ("scheduled", "ready"):
        return RedirectResponse("/matches?err=locked", 302)
    if team_a_id == team_b_id:
        return RedirectResponse("/matches?err=same_team", 302)
    m.team_a_id = team_a_id
    m.team_b_id = team_b_id
    m.stage = stage or "group"
    m.group_id = group_id or None
    m.round_name = round_name or None
    m.host_id = host_id or None
    if scheduled_at:
        try:
            m.scheduled_at = dt.datetime.strptime(scheduled_at, "%Y-%m-%dT%H:%M")
        except Exception:
            pass
    else:
        m.scheduled_at = None
    m.status = "ready" if (m.host_id and m.team_a_id and m.team_b_id) else "scheduled"
    db.commit()
    security.audit(db, user.id, "edit_match", f"m={mid}")
    return RedirectResponse("/matches", 302)


@router.post("/matches/{mid}/result")
def match_result_edit(mid: int,
                      score_a: int = Form(...),
                      score_b: int = Form(...),
                      winner_side: str = Form(""),
                      redirect_to: str = Form("/matches"),
                      db: Session = Depends(get_db),
                      user: models.User = Depends(require_admin)):
    m = db.get(models.Match, mid)
    if not m:
        return RedirectResponse("/matches", 302)
    if m.status != "completed":
        return RedirectResponse("/matches?err=result_locked", 302)
    forced = winner_side if winner_side in ("a", "b") else None
    try:
        match_service.update_match_result(db, m, score_a, score_b, user.id, forced_winner_side=forced)
    except game_engine.GameError as e:
        target = redirect_to or "/matches"
        sep = "&" if "?" in target else "?"
        return RedirectResponse(f"{target}{sep}err={e.key}", 302)
    return RedirectResponse(redirect_to or "/matches", 302)


@router.post("/groups/{gid}/rename")
def group_rename(gid: int, name: str = Form(...),
                 db: Session = Depends(get_db),
                 user: models.User = Depends(require_admin)):
    g = db.get(models.Group, gid)
    if g and name.strip():
        old = g.name
        g.name = name.strip()
        # also update round_name on group matches that referenced the old name
        db.query(models.Match).filter_by(group_id=g.id, round_name=old).update(
            {"round_name": g.name}, synchronize_session=False)
        db.commit()
        security.audit(db, user.id, "rename_group", f"g={gid}")
    tid = g.tournament_id if g else 0
    return RedirectResponse(f"/tournaments/{tid}", 302)


@router.post("/groups/{gid}/delete")
def group_delete(gid: int, db: Session = Depends(get_db),
                 user: models.User = Depends(require_admin)):
    g = db.get(models.Group, gid)
    if not g:
        return RedirectResponse("/tournaments", 302)
    tid = g.tournament_id
    # Cascade: delete matches referencing this group, then the group (GroupTeam
    # rows cascade via the FK definition).
    db.query(models.Match).filter_by(group_id=g.id).delete(synchronize_session=False)
    db.delete(g)
    db.commit()
    security.audit(db, user.id, "delete_group", f"g={gid}")
    return RedirectResponse(f"/tournaments/{tid}", 302)


# --------------------------------------------------------------------------- #
# Matches
# --------------------------------------------------------------------------- #
@router.get("/matches", response_class=HTMLResponse)
def matches_page(request: Request, db: Session = Depends(get_db),
                 user: models.User = Depends(require_admin)):
    # Order matches by their scheduled time (nulls last), then by creation
    # time as a stable tiebreaker so unscheduled matches stay grouped.
    current = scope.current_tournament(request, db)
    matches_q = db.query(models.Match)
    if current is not None:
        matches_q = matches_q.filter(models.Match.tournament_id == current.id)
    matches = matches_q.order_by(
        models.Match.scheduled_at.is_(None),
        models.Match.scheduled_at.asc(),
        models.Match.created_at.asc(),
    ).all()
    hosts = db.query(models.User).join(models.Role).filter(models.Role.name == config.ROLE_HOST).all()
    tournaments = ([current] if current is not None else
                   db.query(models.Tournament).order_by(models.Tournament.created_at.desc()).all())
    tour_data: dict[int, dict] = {}
    for t in tournaments:
        teams = [
            {"id": tt.team.id, "name": tt.team.name, "level": tt.team.level or ""}
            for tt in t.teams if tt.team
        ]
        groups = [{"id": g.id, "name": g.name,
                   "team_ids": [gm.team_id for gm in g.members]} for g in t.groups]
        tour_data[t.id] = {
            "id": t.id, "name": t.name, "teams": teams, "groups": groups,
        }
    return render(request, db, "matches.html", user=user, matches=matches,
                  hosts=hosts, tournaments=tournaments,
                  tour_data_json=json.dumps(tour_data, ensure_ascii=False))


@router.post("/matches/{mid}/assign")
def match_assign(mid: int, host_id: int = Form(...), scheduled_at: str = Form(""),
                 db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    m = db.get(models.Match, mid)
    if m:
        m.host_id = host_id or None
        try:
            m.scheduled_at = dt.datetime.strptime(scheduled_at, "%Y-%m-%dT%H:%M") if scheduled_at else None
        except Exception:
            pass
        if m.status == "scheduled" and m.host_id and m.team_a_id and m.team_b_id:
            m.status = "ready"
        db.commit()
        security.audit(db, user.id, "assign_match", f"m={mid} host={host_id}")
    return RedirectResponse("/matches", 302)


@router.get("/my-matches", response_class=HTMLResponse)
def my_matches(request: Request, db: Session = Depends(get_db),
               user: models.User = Depends(require_login)):
    current = scope.current_tournament(request, db)
    matches_q = db.query(models.Match).filter(models.Match.host_id == user.id)
    if current is not None:
        matches_q = matches_q.filter(models.Match.tournament_id == current.id)
    matches = matches_q.order_by(models.Match.scheduled_at.is_(None), models.Match.scheduled_at).all()
    return render(request, db, "my_matches.html", user=user, matches=matches)


@router.get("/matches/{mid}/score", response_class=HTMLResponse)
def match_score_page(mid: int, request: Request, db: Session = Depends(get_db),
                     user: models.User = Depends(require_login)):
    m = db.get(models.Match, mid)
    if not m:
        return RedirectResponse("/", 302)
    if not security.can_access_match(user, m):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    if m.status != "completed":
        return RedirectResponse(f"/game/{m.id}", 302)

    events = (
        db.query(models.ScoreEvent)
        .filter(models.ScoreEvent.match_id == m.id)
        .order_by(models.ScoreEvent.created_at.asc(), models.ScoreEvent.id.asc())
        .all()
    )
    section_order = scoring.section_order(db, include_disabled=True, tournament=m.tournament)
    section_names = scoring.section_names(db, include_disabled=True, tournament=m.tournament)
    section_totals: dict[int, dict] = {}
    team_breakdowns = {
        "a": {
            "name": m.team_a.name if m.team_a else "—",
            "level": m.team_a.level if m.team_a and m.team_a.level else "",
            "score": m.score_a,
            "sections": {
                sec: {"section": sec, "name": section_names.get(sec, str(sec)), "total": 0, "events": []}
                for sec in section_order
            },
        },
        "b": {
            "name": m.team_b.name if m.team_b else "—",
            "level": m.team_b.level if m.team_b and m.team_b.level else "",
            "score": m.score_b,
            "sections": {
                sec: {"section": sec, "name": section_names.get(sec, str(sec)), "total": 0, "events": []}
                for sec in section_order
            },
        },
    }
    rows = []
    for e in events:
        q = db.get(models.Question, e.question_id) if e.question_id else None
        cat = db.get(models.Category, q.category_id) if q else None
        team_side = "a" if e.team_id == m.team_a_id else "b" if e.team_id == m.team_b_id else ""
        team_name = m.team_a.name if team_side == "a" and m.team_a else (
            m.team_b.name if team_side == "b" and m.team_b else "—"
        )
        team_level = m.team_a.level if team_side == "a" and m.team_a else (
            m.team_b.level if team_side == "b" and m.team_b else ""
        )
        sec = e.section or 0
        if sec not in section_totals:
            section_totals[sec] = {
                "section": sec,
                "name": section_names.get(sec, "—"),
                "a": 0,
                "b": 0,
        }
        if sec not in section_order:
            section_order.append(sec)
            for tb in team_breakdowns.values():
                tb["sections"][sec] = {
                    "section": sec,
                    "name": section_names.get(sec, str(sec)),
                    "total": 0,
                    "events": [],
                }
        if team_side in ("a", "b"):
            section_totals[sec][team_side] += e.delta
        row = {
            "event": e,
            "team_side": team_side,
            "team_name": team_name,
            "team_level": team_level or "",
            "question_code": q.question_code if q else "—",
            "category": cat.name if cat else "—",
            "section_name": section_names.get(sec, "—"),
        }
        rows.append(row)
        if team_side in ("a", "b") and sec in team_breakdowns[team_side]["sections"]:
            team_breakdowns[team_side]["sections"][sec]["total"] += e.delta
            team_breakdowns[team_side]["sections"][sec]["events"].append(row)

    winner_name = ""
    winner_level = ""
    if m.winner_team_id == m.team_a_id and m.team_a:
        winner_name = m.team_a.name
        winner_level = m.team_a.level or ""
    elif m.winner_team_id == m.team_b_id and m.team_b:
        winner_name = m.team_b.name
        winner_level = m.team_b.level or ""

    return render(
        request, db, "match_score.html",
        user=user, match=m, rows=rows,
        section_totals=sorted(section_totals.values(), key=lambda x: x["section"]),
        team_breakdowns=team_breakdowns,
        section_order=section_order,
        winner_name=winner_name,
        winner_level=winner_level,
    )


@router.get("/game/{mid}", response_class=HTMLResponse)
def game_screen(mid: int, request: Request, db: Session = Depends(get_db),
                user: models.User = Depends(require_login)):
    m = db.get(models.Match, mid)
    if not m:
        return RedirectResponse("/", 302)
    if not security.can_access_match(user, m):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    # Ensure a game session exists but do NOT auto-start the match here — the
    # host must click the explicit "Start Match" button so opening the page
    # is non-destructive and can be reversed to ready state.
    if not m.session:
        m.session = models.GameSession(status="ready")
        db.commit()
    return render(request, db, "game.html", user=user, match=m)


# --------------------------------------------------------------------------- #
# Users / settings / reports
# --------------------------------------------------------------------------- #
@router.get("/users", response_class=HTMLResponse)
def users_page(request: Request, db: Session = Depends(get_db),
               user: models.User = Depends(require_admin)):
    users = db.query(models.User).order_by(models.User.id).all()
    roles = db.query(models.Role).all()
    return render(request, db, "users.html", user=user, users=users, roles=roles)


@router.post("/users/create")
def user_create(username: str = Form(...), display_name: str = Form(...),
                password: str = Form(...), role_id: int = Form(...),
                db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    if not db.query(models.User).filter_by(username=username.strip()).first():
        db.add(models.User(username=username.strip(), display_name=display_name.strip(),
                           password_hash=security.hash_password(password), role_id=role_id))
        db.commit()
        security.audit(db, user.id, "create_user", username)
    return RedirectResponse("/users", 302)


@router.post("/users/{uid}/toggle")
def user_toggle(uid: int, db: Session = Depends(get_db), user: models.User = Depends(require_admin)):
    u = db.get(models.User, uid)
    if u and u.id != user.id:
        u.is_active = not u.is_active
        db.commit()
    return RedirectResponse("/users", 302)


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, db: Session = Depends(get_db),
                  user: models.User = Depends(require_admin)):
    default_lang = i18n.get_default_language(db)
    return render(request, db, "settings.html", user=user, default_lang=default_lang)


@router.post("/settings/language")
def settings_language(lang: str = Form(...), db: Session = Depends(get_db),
                      user: models.User = Depends(require_admin)):
    try:
        i18n.set_default_language(db, lang)
        security.audit(db, user.id, "set_default_language", lang)
    except ValueError:
        pass
    return RedirectResponse("/settings", 302)


@router.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, db: Session = Depends(get_db),
                 user: models.User = Depends(require_admin)):
    current = scope.current_tournament(request, db)
    tournaments = [current] if current is not None else db.query(models.Tournament).all()
    score_q = db.query(models.Match).filter(models.Match.status == "completed")
    if current is not None:
        score_q = score_q.filter(models.Match.tournament_id == current.id)
    score_matches = score_q.order_by(
        models.Match.completed_at.is_(None),
        models.Match.completed_at.desc(),
        models.Match.created_at.desc(),
    ).all()
    return render(request, db, "reports.html", user=user, tournaments=tournaments,
                  score_matches=score_matches)


# --------------------------------------------------------------------------- #
# Upload helper
# --------------------------------------------------------------------------- #
async def _save_and_run(file: UploadFile, fn):
    import uuid
    from pathlib import Path
    ext = Path(file.filename or "").suffix.lower()
    tmp = config.UPLOAD_TMP / f"{uuid.uuid4().hex}{ext}"
    data = await file.read()
    if len(data) > config.MAX_UPLOAD_BYTES:
        return {"errors": ["file_too_large"]}
    with open(tmp, "wb") as fh:
        fh.write(data)
    try:
        return fn(tmp, file.filename or "upload.xlsx")
    finally:
        try:
            tmp.unlink()
        except Exception:
            pass
