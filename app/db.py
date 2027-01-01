"""SQLite storage for games, analysed moves and weakness events."""
from __future__ import annotations

import io
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import chess
import chess.pgn

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "chess_coach.sqlite3"

CLASSIFICATIONS = ("Best", "Book", "Inaccuracy", "Mistake", "Blunder")

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    external_id TEXT,
    white TEXT NOT NULL,
    black TEXT NOT NULL,
    white_elo INTEGER,
    black_elo INTEGER,
    result TEXT,
    event TEXT,
    site TEXT,
    date TEXT,
    opening TEXT,
    eco TEXT,
    pgn TEXT NOT NULL,
    user_name TEXT,
    user_color TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    depth INTEGER NOT NULL DEFAULT 12,
    multi_pv INTEGER NOT NULL DEFAULT 3,
    progress_moves INTEGER NOT NULL DEFAULT 0,
    total_moves INTEGER NOT NULL DEFAULT 0,
    engine_name TEXT,
    engine_fallback INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    analyzed_at TEXT
);

CREATE TABLE IF NOT EXISTS moves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    ply INTEGER NOT NULL,
    move_number INTEGER NOT NULL,
    color TEXT NOT NULL,
    san TEXT NOT NULL,
    uci TEXT NOT NULL,
    fen_before TEXT NOT NULL,
    fen_after TEXT NOT NULL,
    phase TEXT NOT NULL,
    classification TEXT NOT NULL,
    win_before REAL NOT NULL,
    win_after REAL NOT NULL,
    loss_win_pct REAL NOT NULL,
    win_white_before REAL NOT NULL,
    win_white_after REAL NOT NULL,
    eval_before TEXT NOT NULL,
    eval_after TEXT NOT NULL,
    best_eval_cp INTEGER NOT NULL,
    after_eval_cp_white INTEGER NOT NULL,
    eval_delta_cp INTEGER NOT NULL,
    best_move_uci TEXT NOT NULL,
    best_move_san TEXT NOT NULL,
    pv TEXT NOT NULL,
    alternatives TEXT NOT NULL,
    refutation TEXT,
    is_book INTEGER NOT NULL DEFAULT 0,
    themes TEXT NOT NULL,
    tactical_tags TEXT NOT NULL,
    explanation TEXT NOT NULL,
    weakness_primary TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(game_id, ply)
);

CREATE TABLE IF NOT EXISTS weaknesses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    move_id INTEGER NOT NULL REFERENCES moves(id) ON DELETE CASCADE,
    ply INTEGER NOT NULL,
    category TEXT NOT NULL,
    severity REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(move_id, category)
);

CREATE INDEX IF NOT EXISTS idx_moves_game ON moves(game_id);
CREATE INDEX IF NOT EXISTS idx_weaknesses_game ON weaknesses(game_id);
CREATE INDEX IF NOT EXISTS idx_weaknesses_category ON weaknesses(category);
"""


class GameNotFoundError(LookupError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_db_path() -> Path:
    configured = os.environ.get("CHESS_COACH_DB")
    if configured:
        return Path(configured).expanduser()
    return DEFAULT_DB_PATH


def connect() -> sqlite3.Connection:
    path = get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


@contextmanager
def db_session() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db_session() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        # A restart kills background analysis threads. Make those games re-runnable.
        conn.execute(
            "UPDATE games SET status = 'pending', error = ? "
            "WHERE status IN ('queued', 'analyzing')",
            ("Analysis was interrupted by a server restart. Start it again.",),
        )


def _int_or_none(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def insert_game(parsed: dict) -> tuple[int, bool]:
    """Insert an imported game. Returns (game_id, created)."""
    created_at = now_iso()
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO games (
                fingerprint, source, external_id, white, black, white_elo, black_elo,
                result, event, site, date, opening, eco, pgn, user_name, user_color,
                status, depth, multi_pv, total_moves, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 12, 3, ?, ?)
            """,
            (
                parsed["fingerprint"],
                parsed.get("source", "pgn"),
                parsed.get("external_id"),
                parsed.get("white") or "?",
                parsed.get("black") or "?",
                _int_or_none(parsed.get("white_elo")),
                _int_or_none(parsed.get("black_elo")),
                parsed.get("result") or "*",
                parsed.get("event"),
                parsed.get("site"),
                parsed.get("date"),
                parsed.get("opening"),
                parsed.get("eco"),
                parsed["pgn"],
                parsed.get("user_name"),
                parsed["user_color"],
                int(parsed.get("user_moves", 0)),
                created_at,
            ),
        )
        created = cur.rowcount > 0
        row = conn.execute(
            "SELECT id FROM games WHERE fingerprint = ?", (parsed["fingerprint"],)
        ).fetchone()
        return int(row["id"]), created


def _classification_counts(conn: sqlite3.Connection, game_id: int) -> dict[str, int]:
    counts = {name: 0 for name in CLASSIFICATIONS}
    rows = conn.execute(
        """
        SELECT m.classification, COUNT(*) AS n
        FROM moves m JOIN games g ON g.id = m.game_id
        WHERE m.game_id = ? AND m.color = g.user_color
        GROUP BY m.classification
        """,
        (game_id,),
    ).fetchall()
    for row in rows:
        if row["classification"] in counts:
            counts[row["classification"]] = int(row["n"])
    return counts


def _summary(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "source": row["source"],
        "external_id": row["external_id"],
        "white": row["white"],
        "black": row["black"],
        "white_elo": row["white_elo"],
        "black_elo": row["black_elo"],
        "result": row["result"],
        "event": row["event"],
        "site": row["site"],
        "date": row["date"],
        "opening": row["opening"],
        "eco": row["eco"],
        "user_name": row["user_name"],
        "user_color": row["user_color"],
        "status": row["status"],
        "error": row["error"],
        "depth": row["depth"],
        "multi_pv": row["multi_pv"],
        "progress_moves": row["progress_moves"],
        "total_moves": row["total_moves"],
        "engine_name": row["engine_name"],
        "engine_fallback": bool(row["engine_fallback"]),
        "created_at": row["created_at"],
        "analyzed_at": row["analyzed_at"],
        "counts": _classification_counts(conn, int(row["id"])),
    }


def list_games(limit: int = 100) -> list[dict]:
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM games ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)
        ).fetchall()
        return [_summary(conn, row) for row in rows]


def get_game_summary(game_id: int) -> dict:
    with db_session() as conn:
        row = conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
        if row is None:
            raise GameNotFoundError(f"Game {game_id} was not found.")
        return _summary(conn, row)


def _decode_json(value: str | None, fallback: Any = None) -> Any:
    if value is None:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


def decode_analysis_row(row: sqlite3.Row) -> dict:
    return {
        "ply": row["ply"],
        "move_number": row["move_number"],
        "color": row["color"],
        "san": row["san"],
        "uci": row["uci"],
        "fen_before": row["fen_before"],
        "fen_after": row["fen_after"],
        "phase": row["phase"],
        "classification": row["classification"],
        "win_before": row["win_before"],
        "win_after": row["win_after"],
        "loss_win_pct": row["loss_win_pct"],
        "win_white_before": row["win_white_before"],
        "win_white_after": row["win_white_after"],
        "eval_before": _decode_json(row["eval_before"], {"type": "cp", "value": 0}),
        "eval_after": _decode_json(row["eval_after"], {"type": "cp", "value": 0}),
        "best_eval_cp": row["best_eval_cp"],
        "after_eval_cp_white": row["after_eval_cp_white"],
        "eval_delta_cp": row["eval_delta_cp"],
        "best_move": {"uci": row["best_move_uci"], "san": row["best_move_san"]},
        "pv": _decode_json(row["pv"], {}),
        "alternatives": _decode_json(row["alternatives"], []),
        "refutation": _decode_json(row["refutation"], None),
        "is_book": bool(row["is_book"]),
        "themes": _decode_json(row["themes"], []),
        "tactical_tags": _decode_json(row["tactical_tags"], []),
        "explanation": _decode_json(row["explanation"], {}),
        "weakness_primary": row["weakness_primary"],
    }


def _build_move_list(pgn: str, user_color: str, classifications: dict[int, str]) -> list[dict]:
    try:
        game = chess.pgn.read_game(io.StringIO(pgn))
    except Exception:
        return []
    if game is None:
        return []
    board = chess.Board()
    moves: list[dict] = []
    for ply, move in enumerate(game.mainline_moves(), start=1):
        color = "white" if board.turn == chess.WHITE else "black"
        san = board.san(move)
        fen_before = board.fen()
        board.push(move)
        moves.append(
            {
                "ply": ply,
                "move_number": (ply + 1) // 2,
                "color": color,
                "san": san,
                "uci": move.uci(),
                "is_user": color == user_color,
                "fen_before": fen_before,
                "fen_after": board.fen(),
                "classification": classifications.get(ply),
            }
        )
    return moves


def get_game_detail(game_id: int) -> dict:
    with db_session() as conn:
        row = conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
        if row is None:
            raise GameNotFoundError(f"Game {game_id} was not found.")
        summary = _summary(conn, row)
        move_rows = conn.execute(
            "SELECT * FROM moves WHERE game_id = ? ORDER BY ply", (game_id,)
        ).fetchall()
    analyses = [decode_analysis_row(m) for m in move_rows]
    classifications = {a["ply"]: a["classification"] for a in analyses}
    move_list = _build_move_list(row["pgn"], row["user_color"], classifications)
    return {
        "game": summary,
        "user_color": row["user_color"],
        "move_list": move_list,
        "analyses": analyses,
    }


def delete_game_analysis(conn: sqlite3.Connection, game_id: int) -> None:
    conn.execute("DELETE FROM weaknesses WHERE game_id = ?", (game_id,))
    conn.execute("DELETE FROM moves WHERE game_id = ?", (game_id,))


def decode_weakness_rows(rows: list[sqlite3.Row]) -> list[dict]:
    result = []
    for row in rows:
        item = dict(row)
        item["loss_win_pct"] = float(item.get("loss_win_pct") or 0)
        result.append(item)
    return result
