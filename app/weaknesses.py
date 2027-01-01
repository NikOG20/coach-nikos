"""Turn flagged moves into recurring weakness categories and summaries."""
from __future__ import annotations

from .db import db_session

FLAGGED = {"Inaccuracy", "Mistake", "Blunder"}

CATEGORY_ORDER = [
    "tactical_blunders",
    "opening_prep",
    "endgame_conversion",
    "endgame_defense",
    "king_safety",
    "pawn_structure",
    "piece_development",
    "calculation",
]

CATEGORIES: dict[str, dict[str, str]] = {
    "tactical_blunders": {
        "label": "Tactical blunders",
        "description": "Missed forks, pins, loose pieces, checks or mating threats.",
        "tip": "Before every move, scan checks, captures and threats for both sides. Ask what your opponent's best reply would be.",
    },
    "opening_prep": {
        "label": "Opening preparation",
        "description": "Early moves that leave known theory and hand the engine a better plan.",
        "tip": "Pick one opening for White and one for Black. Review the main ideas and the first 8-10 moves before your next game.",
    },
    "endgame_conversion": {
        "label": "Endgame conversion",
        "description": "Promising endgames where winning chances slipped away.",
        "tip": "When you are ahead in the endgame, trade pieces, activate your king and push passed pawns before you look for a quick win.",
    },
    "endgame_defense": {
        "label": "Endgame defense",
        "description": "Difficult endgames where a draw or a hold was available.",
        "tip": "In worse endgames, look for the most stubborn defense: activate the king, keep pawns defended and aim for a fortress or a draw.",
    },
    "king_safety": {
        "label": "King safety",
        "description": "Moves that left your king exposed or delayed castling.",
        "tip": "Castle early and avoid moving the pawns in front of your king unless the position really demands it.",
    },
    "pawn_structure": {
        "label": "Pawn structure",
        "description": "Pawn moves that created weaknesses or slowed your development.",
        "tip": "Ask what each pawn move gives up. Every pawn push leaves a square behind that can never be defended by a pawn again.",
    },
    "piece_development": {
        "label": "Piece development",
        "description": "Opening moves that left pieces passive or blocked.",
        "tip": "In the opening, develop a new piece with every move, fight for the centre and castle before you start attacking.",
    },
    "calculation": {
        "label": "Calculation",
        "description": "Positions where a short look at the opponent's reply would have helped.",
        "tip": "Do a quick blunder check before you move: opponent checks, captures and threats. Then compare two candidate moves.",
    },
}

TACTICAL_PUNISH_TAGS = {"fork", "pin", "hanging_piece", "checkmate", "promotion"}
TACTICAL_MISSED_TAGS = {"fork", "hanging_piece", "checkmate", "promotion"}


def choose_weakness(
    *,
    classification: str,
    phase: str,
    win_before: float,
    refutation_tags: list[str] | None = None,
    best_tags: list[str] | None = None,
    played_tags: list[str] | None = None,
) -> str | None:
    """Pick one primary weakness category for a flagged move.

    Returns None for Best and Book moves. Tactics take priority, then the
    game phase, then positional themes.
    """
    if classification not in FLAGGED:
        return None
    ref_tags = set(refutation_tags or [])
    best_set = set(best_tags or [])
    played_set = set(played_tags or [])
    combined = ref_tags | best_set | played_set

    if (
        ref_tags & TACTICAL_PUNISH_TAGS
        or ("capture" in ref_tags and "check" in ref_tags)
        or best_set & TACTICAL_MISSED_TAGS
    ):
        return "tactical_blunders"
    if phase == "opening":
        return "opening_prep"
    if phase == "endgame":
        return "endgame_conversion" if win_before >= 50.0 else "endgame_defense"
    if "king_safety" in combined or "castle" in combined:
        return "king_safety"
    if "pawn_structure" in combined:
        return "pawn_structure"
    if "development" in combined:
        return "piece_development"
    return "calculation"


def weakness_label(key: str | None) -> str:
    if not key:
        return ""
    return CATEGORIES.get(key, {}).get("label", key.replace("_", " ").title())


def get_weakness_summary() -> dict:
    """Aggregate weakness events across all games for the Patterns view."""
    with db_session() as conn:
        games_analyzed = conn.execute(
            "SELECT COUNT(*) AS n FROM games WHERE status = 'done'"
        ).fetchone()["n"]
        flagged_total = conn.execute("SELECT COUNT(*) AS n FROM moves").fetchone()["n"]
        rows = conn.execute(
            """
            SELECT category, COUNT(*) AS count, COUNT(DISTINCT game_id) AS games,
                   AVG(severity) AS avg_loss, MAX(severity) AS max_loss
            FROM weaknesses GROUP BY category
            """
        ).fetchall()
        recent_rows = conn.execute(
            """
            SELECT m.game_id, m.ply, m.move_number, m.san, m.classification,
                   m.loss_win_pct, m.weakness_primary, m.phase, m.color,
                   g.white, g.black, g.user_color, g.date, g.event, g.source
            FROM moves m JOIN games g ON g.id = m.game_id
            WHERE m.weakness_primary IS NOT NULL
            ORDER BY m.loss_win_pct DESC, m.id DESC LIMIT 15
            """
        ).fetchall()
        total_row = conn.execute(
            """
            SELECT COUNT(*) AS n
            FROM moves m JOIN games g ON g.id = m.game_id
            WHERE m.color = g.user_color AND m.classification IN ('Inaccuracy','Mistake','Blunder')
            """
        ).fetchone()
    total_flagged = int(total_row["n"])
    max_count = max((int(r["count"]) for r in rows), default=0)
    categories = []
    for r in rows:
        key = r["category"]
        info = CATEGORIES.get(key, {"label": key, "description": "", "tip": ""})
        count = int(r["count"])
        categories.append(
            {
                "key": key,
                "label": info["label"],
                "description": info["description"],
                "tip": info["tip"],
                "count": count,
                "games": int(r["games"]),
                "avg_loss": round(float(r["avg_loss"] or 0), 1),
                "max_loss": round(float(r["max_loss"] or 0), 1),
                "share": round(100.0 * count / total_flagged, 1) if total_flagged else 0.0,
                "relative": round(100.0 * count / max_count, 1) if max_count else 0.0,
            }
        )
    categories.sort(key=lambda c: (-c["count"], -c["avg_loss"], CATEGORY_ORDER.index(c["key"]) if c["key"] in CATEGORY_ORDER else 99))

    recent = []
    for r in recent_rows:
        recent.append(
            {
                "game_id": r["game_id"],
                "ply": r["ply"],
                "move_number": r["move_number"],
                "san": r["san"],
                "classification": r["classification"],
                "loss_win_pct": round(float(r["loss_win_pct"] or 0), 1),
                "category": r["weakness_primary"],
                "category_label": weakness_label(r["weakness_primary"]),
                "phase": r["phase"],
                "white": r["white"],
                "black": r["black"],
                "user_color": r["user_color"],
                "date": r["date"],
                "event": r["event"],
                "source": r["source"],
            }
        )

    return {
        "games_analyzed": int(games_analyzed),
        "flagged_total": total_flagged,
        "categories": categories,
        "recent": recent,
    }
