"""The tournament the current user is looking at ("current tournament").

Stored in the signed session cookie. ``None`` means "all tournaments".
Every list page filters by it; a running game always follows its own match.
"""
from __future__ import annotations

from typing import Optional

from fastapi import Request
from sqlalchemy.orm import Session

from . import models

SESSION_KEY = "tournament_id"


def current_tournament(request: Request, db: Session) -> Optional[models.Tournament]:
    try:
        tid = request.session.get(SESSION_KEY)
    except AssertionError:  # no SessionMiddleware (shouldn't happen)
        return None
    if not tid:
        return None
    t = db.get(models.Tournament, int(tid))
    if t is None:
        request.session.pop(SESSION_KEY, None)
    return t


def set_current_tournament(request: Request, tournament_id: Optional[int]) -> None:
    if tournament_id:
        request.session[SESSION_KEY] = int(tournament_id)
    else:
        request.session.pop(SESSION_KEY, None)


def tournament_category_ids(db: Session, tournament: Optional[models.Tournament]) -> Optional[set[int]]:
    """Regular categories a tournament plays, or None for "all tournaments"."""
    if tournament is None:
        return None
    from . import game
    explicit = game.tournament_category_ids(tournament)
    if explicit:
        return set(explicit)
    claimed: set[int] = set()
    for t in db.query(models.Tournament).filter(models.Tournament.settings_json.isnot(None)).all():
        claimed.update(game.tournament_category_ids(t))
    return {cid for (cid,) in db.query(models.Category.id).filter_by(is_regular=True) if cid not in claimed}


def visible_categories(db: Session, tournament: Optional[models.Tournament]) -> list[models.Category]:
    """Categories to show for a tournament: its regular categories plus the
    special (non-regular) ones, which are shared by every tournament."""
    cats = db.query(models.Category).order_by(models.Category.id).all()
    ids = tournament_category_ids(db, tournament)
    if ids is None:
        return cats
    return [c for c in cats if c.id in ids or not c.is_regular]


def team_ids(db: Session, tournament: Optional[models.Tournament]) -> Optional[set[int]]:
    if tournament is None:
        return None
    return {tt.team_id for tt in tournament.teams}


def team_name_key(name: str) -> str:
    from . import question_store as qs
    return qs.normalize(name).lower()


def team_name_taken(db: Session, tournament_id: Optional[int], name: str,
                    exclude_team_id: Optional[int] = None) -> bool:
    """Team names are unique within a tournament. ``tournament_id=None``
    checks the pool of teams that are not in any tournament."""
    key = team_name_key(name)
    if tournament_id is None:
        in_any = {tid for (tid,) in db.query(models.TournamentTeam.team_id)}
        candidates = [t for t in db.query(models.Team).all() if t.id not in in_any]
    else:
        candidates = [tt.team for tt in db.query(models.TournamentTeam).filter_by(tournament_id=tournament_id)
                      if tt.team]
    return any(t.id != exclude_team_id and team_name_key(t.name) == key for t in candidates)
