"""Engine analysis pipeline and pure move-classification math.

Pure functions at the top of this file (win%, classification, eval
normalisation, phase, line formatting) have no database or process
dependencies and are covered directly by tests. The lower half persists
analysis results and runs the background job.
"""
from __future__ import annotations

import io
import json
import logging
import math
import threading
from typing import Callable

import chess
import chess.pgn

from .coach import explain_move
from .db import (
    GameNotFoundError,
    decode_analysis_row,
    db_session,
    delete_game_analysis,
    get_game_summary,
    now_iso,
)
from .engine import MATE_CP, EngineLine, create_engine
from .opening_book import is_book_move
from .weaknesses import choose_weakness

logger = logging.getLogger(__name__)

# Win% loss thresholds (from the user's point of view). Documented in the UI/README.
BEST_MAX_LOSS = 2.0
INACCURACY_MAX_LOSS = 10.0
MISTAKE_MAX_LOSS = 20.0
BOOK_MAX_LOSS = 5.0
WIN_PCT_K = 0.00368208

CLASSIFICATIONS = ("Best", "Book", "Inaccuracy", "Mistake", "Blunder")
FLAGGED = {"Inaccuracy", "Mistake", "Blunder"}

_ANALYSIS_SLOT = threading.Lock()
_QUEUE_LOCK = threading.Lock()


class AnalysisInProgressError(RuntimeError):
    """Raised when analysis for this game is already queued or running."""


class SandboxError(ValueError):
    """Raised for an illegal or unknown sandbox try."""


# ---------------------------------------------------------------------------
# Pure evaluation and classification math
# ---------------------------------------------------------------------------
def white_pov_eval(score_type: str, value: int, turn: bool) -> dict:
    """Convert a UCI score (side-to-move POV) to a White-POV evaluation.

    Positive `value` for mate means White delivers mate in that many moves;
    negative means Black delivers mate. UCI mate 0 (side to move is mated) is
    normalised to -1 for White to move and +1 for Black to move.
    """
    value = int(value)
    if score_type == "mate":
        if value == 0:
            signed = -1 if turn == chess.WHITE else 1
        else:
            signed = value if turn == chess.WHITE else -value
        return {"type": "mate", "value": signed}
    return {"type": "cp", "value": value if turn == chess.WHITE else -value}


def eval_to_cp(evaluation: dict) -> int:
    """Map an evaluation dict to centipawns from White's point of view."""
    score_type = evaluation.get("type", "cp")
    value = int(evaluation.get("value", 0))
    if score_type == "mate":
        magnitude = MATE_CP - 10 * min(abs(value), 100)
        if value > 0:
            return magnitude
        if value < 0:
            return -magnitude
        return 0
    return value


def cp_to_win_pct(cp: float) -> float:
    """Lichess-style expected score in percent for a White-POV centipawn value."""
    cp = max(-MATE_CP, min(MATE_CP, float(cp)))
    return 50.0 + 50.0 * (2.0 / (1.0 + math.exp(-WIN_PCT_K * cp)) - 1.0)


def win_pct_for_user(win_white: float, user_color: str) -> float:
    return float(win_white) if user_color == "white" else 100.0 - float(win_white)


def classify_move(
    *,
    played_uci: str,
    best_uci: str,
    loss_win_pct: float,
    is_book: bool = False,
) -> str:
    """Classify a move from its win% loss.

    Order: Book (theory and loss < 5), Best (top move or loss < 2),
    Inaccuracy (< 10), Mistake (< 20), Blunder (>= 20).
    """
    loss = max(0.0, float(loss_win_pct))
    if is_book and loss < BOOK_MAX_LOSS:
        return "Book"
    if played_uci == best_uci or loss < BEST_MAX_LOSS:
        return "Best"
    if loss < INACCURACY_MAX_LOSS:
        return "Inaccuracy"
    if loss < MISTAKE_MAX_LOSS:
        return "Mistake"
    return "Blunder"


def classify_phase(board: chess.Board) -> str:
    """Classify a position as opening, middlegame or endgame."""
    non_pawn_material = 0
    for piece in board.piece_map().values():
        if piece.piece_type in (chess.KNIGHT, chess.BISHOP):
            non_pawn_material += 3
        elif piece.piece_type == chess.ROOK:
            non_pawn_material += 5
        elif piece.piece_type == chess.QUEEN:
            non_pawn_material += 9
    if non_pawn_material <= 32:
        return "endgame"
    if board.fullmove_number <= 10:
        return "opening"
    return "middlegame"


def _pv_details(board: chess.Board, uci_moves: list[str], max_plies: int = 8) -> dict:
    """Convert a legal UCI PV into SAN and a numbered line."""
    work = board.copy(stack=False)
    ucis: list[str] = []
    sans: list[str] = []
    parts: list[str] = []
    for uci in uci_moves[:max_plies]:
        try:
            move = work.parse_uci(uci)
        except (ValueError, chess.InvalidMoveError):
            break
        if move not in work.legal_moves:
            break
        san = work.san(move)
        number = work.fullmove_number
        if work.turn == chess.WHITE:
            parts.append(f"{number}. {san}")
        elif parts and parts[-1].startswith(f"{number}. ") and "..." not in parts[-1]:
            parts[-1] += f" {san}"
        else:
            parts.append(f"{number}... {san}")
        ucis.append(move.uci())
        sans.append(san)
        work.push(move)
    return {"uci": ucis, "san": sans, "text": " ".join(parts)}


def normalize_lines(lines: list[EngineLine], board: chess.Board, multipv: int = 3) -> list[dict]:
    """Convert raw engine lines to White-POV eval objects and readable PVs."""
    ordered = sorted((line for line in lines if line.pv), key=lambda line: line.multipv)
    result: list[dict] = []
    for rank, line in enumerate(ordered[: max(1, int(multipv))], start=1):
        evaluation = white_pov_eval(line.score_type, line.score_value, board.turn)
        cp = eval_to_cp(evaluation)
        pv = _pv_details(board, line.pv)
        if not pv["uci"]:
            continue
        result.append(
            {
                "rank": rank,
                "eval": evaluation,
                "cp": cp,
                "win_white": round(cp_to_win_pct(cp), 2),
                "pv_uci": pv["uci"],
                "pv_san": pv["san"],
                "pv_text": pv["text"],
            }
        )
    return result


def _terminal_after(board_after: chess.Board) -> str | None:
    if board_after.is_checkmate():
        return "checkmate"
    if board_after.is_stalemate():
        return "stalemate"
    if board_after.is_insufficient_material() or board_after.is_seventyfive_moves():
        return "draw"
    return None


def build_move_analysis(
    board_before: chess.Board,
    move: chess.Move,
    pre_lines: list[EngineLine],
    post_lines: list[EngineLine],
    *,
    multipv: int = 3,
    user_color: str = "white",
    is_book: bool = False,
    depth: int | None = None,
) -> dict:
    """Combine multi-PV engine output into the stored move-analysis shape."""
    if user_color not in ("white", "black"):
        raise ValueError("user_color must be 'white' or 'black'.")
    if move not in board_before.legal_moves:
        raise ValueError("Cannot analyse an illegal move.")

    before = board_before.copy(stack=False)
    played_san = before.san(move)
    fen_before = before.fen()
    ply = before.ply() + 1
    move_number = before.fullmove_number
    phase = classify_phase(before)
    mover_color = "white" if before.turn == chess.WHITE else "black"

    pre_norm = normalize_lines(pre_lines, before, multipv)
    if not pre_norm:
        raise ValueError("The engine returned no pre-move lines.")

    after = before.copy(stack=False)
    after.push(move)
    fen_after = after.fen()
    terminal = _terminal_after(after)
    post_norm: list[dict] = []
    if terminal == "checkmate":
        winner_is_white = after.turn == chess.BLACK
        eval_after = {"type": "mate", "value": 1 if winner_is_white else -1}
        win_white_after = 100.0 if winner_is_white else 0.0
    elif terminal in ("stalemate", "draw"):
        eval_after = {"type": "cp", "value": 0}
        win_white_after = 50.0
    else:
        post_norm = normalize_lines(post_lines, after, multipv)
        if not post_norm:
            raise ValueError("The engine returned no lines for the position after the move.")
        eval_after = post_norm[0]["eval"]
        win_white_after = float(post_norm[0]["win_white"])

    best_line = pre_norm[0]
    best_uci = best_line["pv_uci"][0]
    best_san = best_line["pv_san"][0]
    win_white_before = float(best_line["win_white"])

    # win_before/win_after stay on the user's point of view for display.
    win_before = round(win_pct_for_user(win_white_before, user_color), 2)
    win_after = round(win_pct_for_user(win_white_after, user_color), 2)
    # Classification always measures the player who made the move.
    mover_win_before = win_pct_for_user(win_white_before, mover_color)
    mover_win_after = win_pct_for_user(win_white_after, mover_color)
    loss_win_pct = round(max(0.0, mover_win_before - mover_win_after), 2)
    classification = classify_move(
        played_uci=move.uci(),
        best_uci=best_uci,
        loss_win_pct=loss_win_pct,
        is_book=is_book,
    )

    best_eval_cp = int(best_line["cp"])
    after_eval_cp_white = int(eval_to_cp(eval_after))
    sign = 1 if user_color == "white" else -1
    eval_delta_cp = (after_eval_cp_white - best_eval_cp) * sign

    alternatives = []
    for line in pre_norm:
        alternatives.append({**line, "win_user": round(win_pct_for_user(line["win_white"], user_color), 2)})

    refutation = None
    if post_norm:
        punishment = post_norm[0]
        refutation = {
            "uci": punishment["pv_uci"][0],
            "san": punishment["pv_san"][0],
            "text": punishment["pv_text"],
            "pv_uci": punishment["pv_uci"],
            "pv_san": punishment["pv_san"],
            "eval": punishment["eval"],
            "win_white": punishment["win_white"],
        }

    return {
        "ply": ply,
        "move_number": move_number,
        "color": mover_color,
        "san": played_san,
        "uci": move.uci(),
        "fen_before": fen_before,
        "fen_after": fen_after,
        "phase": phase,
        "classification": classification,
        "win_before": win_before,
        "win_after": win_after,
        "loss_win_pct": loss_win_pct,
        "win_white_before": round(win_white_before, 2),
        "win_white_after": round(win_white_after, 2),
        "eval_before": best_line["eval"],
        "eval_after": eval_after,
        "best_eval_cp": best_eval_cp,
        "after_eval_cp_white": after_eval_cp_white,
        "eval_delta_cp": eval_delta_cp,
        "best_move": {"uci": best_uci, "san": best_san},
        "pv": best_line,
        "alternatives": alternatives,
        "refutation": refutation,
        "is_book": bool(is_book),
        "themes": [],
        "tactical_tags": [],
        "explanation": {},
        "weakness_primary": None,
        "depth": depth,
    }


def _cached_search(engine, board: chess.Board, depth: int, multipv: int, cache: dict | None) -> list[EngineLine]:
    """Search a position once. The position after one move is the position before the next."""
    if cache is None:
        return engine.analyse(board.fen(), depth, multipv)
    # Placement, side to move, castling and en passant identify the position. Move clocks do not matter.
    key = (" ".join(board.fen().split()[:4]), int(depth), int(multipv))
    if key not in cache:
        cache[key] = engine.analyse(board.fen(), depth, multipv)
    return cache[key]


def analyse_move_with_engine(
    engine,
    board_before: chess.Board,
    move: chess.Move,
    *,
    depth: int,
    multipv: int,
    user_color: str,
    is_book: bool,
    line_cache: dict | None = None,
) -> dict:
    """Run multi-PV search before and after the move, then combine the results.

    When `line_cache` is given, each position is searched only once across a
    whole game. That halves the engine work for consecutive moves.
    """
    if move not in board_before.legal_moves:
        raise ValueError("Cannot analyse an illegal move.")
    before = board_before.copy(stack=False)
    pre_lines = _cached_search(engine, before, depth, multipv, line_cache)
    after = before.copy(stack=False)
    after.push(move)
    post_lines: list[EngineLine] = []
    if _terminal_after(after) is None:
        post_lines = _cached_search(engine, after, depth, multipv, line_cache)
    return build_move_analysis(
        before,
        move,
        pre_lines,
        post_lines,
        multipv=multipv,
        user_color=user_color,
        is_book=is_book,
        depth=depth,
    )


# ---------------------------------------------------------------------------
# Persistence and background jobs
# ---------------------------------------------------------------------------
def _coach_payload(analysis: dict, *, user_color: str, engine_fallback: bool) -> dict:
    pv = analysis.get("pv") or {}
    return {
        "user_color": user_color,
        "move_color": analysis.get("color", user_color),
        "phase": analysis["phase"],
        "classification": analysis["classification"],
        "move_number": analysis["move_number"],
        "ply": analysis["ply"],
        "played_uci": analysis["uci"],
        "played_san": analysis["san"],
        "best_uci": analysis["best_move"]["uci"],
        "best_san": analysis["best_move"]["san"],
        "fen_before": analysis["fen_before"],
        "fen_after": analysis["fen_after"],
        "loss_win_pct": analysis["loss_win_pct"],
        "win_before": analysis["win_before"],
        "win_after": analysis["win_after"],
        "eval_before": analysis["eval_before"],
        "eval_after": analysis["eval_after"],
        "pv": {"text": pv.get("pv_text", ""), "san": pv.get("pv_san", []), "uci": pv.get("pv_uci", [])},
        "refutation": analysis.get("refutation"),
        "alternatives": analysis.get("alternatives", []),
        "engine_fallback": engine_fallback,
    }


def _finish_analysis_metadata(analysis: dict, *, user_color: str, engine_fallback: bool) -> dict:
    payload = _coach_payload(analysis, user_color=user_color, engine_fallback=engine_fallback)
    explanation = explain_move(payload)
    analysis["explanation"] = explanation
    analysis["themes"] = explanation.get("themes", [])
    analysis["tactical_tags"] = explanation.get("tactical_tags", [])
    tags = explanation.get("tags", {})
    is_user_move = analysis.get("color") == user_color
    analysis["weakness_primary"] = (
        choose_weakness(
            classification=analysis["classification"],
            phase=analysis["phase"],
            win_before=analysis["win_before"],
            refutation_tags=tags.get("refutation", []),
            best_tags=tags.get("best", []),
            played_tags=tags.get("played", []),
        )
        if is_user_move
        else None
    )
    return analysis


_INSERT_MOVE_SQL = """
INSERT INTO moves (
    game_id, ply, move_number, color, san, uci, fen_before, fen_after, phase,
    classification, win_before, win_after, loss_win_pct, win_white_before,
    win_white_after, eval_before, eval_after, best_eval_cp, after_eval_cp_white,
    eval_delta_cp, best_move_uci, best_move_san, pv, alternatives, refutation,
    is_book, themes, tactical_tags, explanation, weakness_primary, created_at
) VALUES (
    :game_id, :ply, :move_number, :color, :san, :uci, :fen_before, :fen_after, :phase,
    :classification, :win_before, :win_after, :loss_win_pct, :win_white_before,
    :win_white_after, :eval_before, :eval_after, :best_eval_cp, :after_eval_cp_white,
    :eval_delta_cp, :best_move_uci, :best_move_san, :pv, :alternatives, :refutation,
    :is_book, :themes, :tactical_tags, :explanation, :weakness_primary, :created_at
)
"""


def _insert_analysis(game_id: int, analysis: dict, *, created_at: str) -> None:
    params = {
        "game_id": game_id,
        "ply": analysis["ply"],
        "move_number": analysis["move_number"],
        "color": analysis["color"],
        "san": analysis["san"],
        "uci": analysis["uci"],
        "fen_before": analysis["fen_before"],
        "fen_after": analysis["fen_after"],
        "phase": analysis["phase"],
        "classification": analysis["classification"],
        "win_before": analysis["win_before"],
        "win_after": analysis["win_after"],
        "loss_win_pct": analysis["loss_win_pct"],
        "win_white_before": analysis["win_white_before"],
        "win_white_after": analysis["win_white_after"],
        "eval_before": json.dumps(analysis["eval_before"]),
        "eval_after": json.dumps(analysis["eval_after"]),
        "best_eval_cp": analysis["best_eval_cp"],
        "after_eval_cp_white": analysis["after_eval_cp_white"],
        "eval_delta_cp": analysis["eval_delta_cp"],
        "best_move_uci": analysis["best_move"]["uci"],
        "best_move_san": analysis["best_move"]["san"],
        "pv": json.dumps(analysis["pv"]),
        "alternatives": json.dumps(analysis["alternatives"]),
        "refutation": json.dumps(analysis["refutation"]) if analysis.get("refutation") else None,
        "is_book": int(bool(analysis.get("is_book"))),
        "themes": json.dumps(analysis.get("themes", []), ensure_ascii=False),
        "tactical_tags": json.dumps(analysis.get("tactical_tags", [])),
        "explanation": json.dumps(analysis.get("explanation", {}), ensure_ascii=False),
        "weakness_primary": analysis.get("weakness_primary"),
        "created_at": created_at,
    }
    with db_session() as conn:
        cur = conn.execute(_INSERT_MOVE_SQL, params)
        move_id = cur.lastrowid
        primary = analysis.get("weakness_primary")
        if primary:
            conn.execute(
                """
                INSERT OR IGNORE INTO weaknesses (game_id, move_id, ply, category, severity, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (game_id, move_id, analysis["ply"], primary, float(analysis["loss_win_pct"]), created_at),
            )
        conn.execute(
            "UPDATE games SET progress_moves = progress_moves + 1 WHERE id = ?", (game_id,)
        )


def _mark_failed(game_id: int, message: str) -> None:
    try:
        with db_session() as conn:
            delete_game_analysis(conn, game_id)
            conn.execute(
                "UPDATE games SET status = 'error', error = ?, progress_moves = 0, analyzed_at = NULL WHERE id = ?",
                (message[:500], game_id),
            )
    except Exception:
        logger.exception("Could not mark game %s as failed", game_id)


def analyze_game(
    game_id: int,
    depth: int = 12,
    multi_pv: int = 3,
    engine_factory: Callable[[], object] | None = None,
) -> bool:
    """Analyse every move in a stored game, for both players. Returns True on success."""
    engine = None
    engine_name: str | None = None
    is_fallback = False
    try:
        with db_session() as conn:
            row = conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
            if row is None:
                raise GameNotFoundError(f"Game {game_id} was not found.")
            pgn = row["pgn"]
            user_color = row["user_color"]
            game = chess.pgn.read_game(io.StringIO(pgn))
            if game is None:
                raise ValueError("The stored PGN could not be read.")
            if game.errors:
                raise ValueError(f"Stored PGN is invalid: {game.errors[0]}")

            board = chess.Board()
            targets: list[tuple[dict, chess.Move]] = []
            for move in game.mainline_moves():
                ply = board.ply() + 1
                targets.append(
                    ({"ply": ply, "move_number": board.fullmove_number, "board": board.copy(stack=False)}, move)
                )
                board.push(move)

            delete_game_analysis(conn, game_id)
            conn.execute(
                """
                UPDATE games SET status = 'analyzing', error = NULL, progress_moves = 0,
                    total_moves = ?, depth = ?, multi_pv = ?, engine_name = NULL,
                    engine_fallback = 0, analyzed_at = NULL
                WHERE id = ?
                """,
                (len(targets), int(depth), int(multi_pv), game_id),
            )

        engine = (engine_factory or create_engine)()
        engine_name = getattr(engine, "name", "Engine")
        is_fallback = bool(getattr(engine, "is_fallback", False))

        line_cache: dict = {}
        for target, move in targets:
            is_book = is_book_move(target["board"], move)
            analysis = analyse_move_with_engine(
                engine,
                target["board"],
                move,
                depth=int(depth),
                multipv=int(multi_pv),
                user_color=user_color,
                is_book=is_book,
                line_cache=line_cache,
            )
            analysis = _finish_analysis_metadata(analysis, user_color=user_color, engine_fallback=is_fallback)
            _insert_analysis(game_id, analysis, created_at=now_iso())

        with db_session() as conn:
            conn.execute(
                """
                UPDATE games SET status = 'done', error = NULL, progress_moves = ?, total_moves = ?,
                    engine_name = ?, engine_fallback = ?, analyzed_at = ?
                WHERE id = ?
                """,
                (len(targets), len(targets), engine_name, int(is_fallback), now_iso(), game_id),
            )
        return True
    except GameNotFoundError:
        logger.exception("Game %s disappeared during analysis", game_id)
        return False
    except Exception as exc:
        logger.exception("Analysis failed for game %s", game_id)
        message = str(exc) or exc.__class__.__name__
        _mark_failed(game_id, message)
        return False
    finally:
        if engine is not None:
            try:
                engine.close()
            except Exception:
                logger.exception("Could not close engine")


def _analysis_worker(game_id: int, depth: int, multi_pv: int) -> None:
    with _ANALYSIS_SLOT:
        analyze_game(game_id, depth=depth, multi_pv=multi_pv)


def queue_analysis(game_id: int, depth: int = 12, multi_pv: int = 3) -> dict:
    """Mark a game as queued and start its analysis in a background thread."""
    with _QUEUE_LOCK:
        with db_session() as conn:
            row = conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
            if row is None:
                raise GameNotFoundError(f"Game {game_id} was not found.")
            if row["status"] in ("queued", "analyzing"):
                raise AnalysisInProgressError("This game is already being analysed.")
            delete_game_analysis(conn, game_id)
            conn.execute(
                """
                UPDATE games SET status = 'queued', error = NULL, progress_moves = 0,
                    depth = ?, multi_pv = ?, engine_name = NULL, engine_fallback = 0,
                    analyzed_at = NULL
                WHERE id = ?
                """,
                (int(depth), int(multi_pv), game_id),
            )
    thread = threading.Thread(
        target=_analysis_worker, args=(game_id, int(depth), int(multi_pv)), daemon=True, name=f"analysis-{game_id}"
    )
    thread.start()
    return get_game_summary(game_id)


def run_sandbox(
    game_id: int,
    ply: int,
    move_uci: str,
    *,
    depth: int | None = None,
    engine_factory: Callable[[], object] | None = None,
) -> dict:
    """Evaluate one alternative move from the position before an analysed move."""
    with db_session() as conn:
        game_row = conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
        if game_row is None:
            raise GameNotFoundError(f"Game {game_id} was not found.")
        move_row = conn.execute(
            "SELECT * FROM moves WHERE game_id = ? AND ply = ?", (game_id, ply)
        ).fetchone()
        if move_row is None:
            raise SandboxError("That move has no saved analysis yet.")
        user_color = game_row["user_color"]
        game_depth = int(game_row["depth"] or 12)
        multipv = int(game_row["multi_pv"] or 3)
        stored = decode_analysis_row(move_row)

    board = chess.Board(stored["fen_before"])
    try:
        move = board.parse_uci(str(move_uci).strip().lower())
    except (ValueError, chess.InvalidMoveError) as exc:
        raise SandboxError("That is not a legal move in this position.") from exc
    if move not in board.legal_moves:
        raise SandboxError("That move is not legal in this position.")

    use_depth = int(depth) if depth is not None else game_depth
    use_depth = max(6, min(24, use_depth))
    engine = None
    try:
        engine = (engine_factory or create_engine)()
        is_fallback = bool(getattr(engine, "is_fallback", False))
        analysis = analyse_move_with_engine(
            engine,
            board,
            move,
            depth=use_depth,
            multipv=multipv,
            user_color=user_color,
            is_book=is_book_move(board, move),
        )
        analysis = _finish_analysis_metadata(analysis, user_color=user_color, engine_fallback=is_fallback)
        analysis.pop("depth", None)
        return {
            "analysis": analysis,
            "engine": {
                "name": getattr(engine, "name", "Engine"),
                "is_fallback": is_fallback,
                "depth": use_depth,
                "multi_pv": multipv,
            },
        }
    finally:
        if engine is not None:
            try:
                engine.close()
            except Exception:
                logger.exception("Could not close engine after sandbox try")
