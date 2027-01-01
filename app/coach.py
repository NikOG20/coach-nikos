"""Grounded coach explanations.

The default coach is deterministic: it only describes facts from the
pre-computed engine payload (moves, lines, evaluations, detected tactics).
An optional OpenAI-compatible LLM can reword the same facts, but it never
calculates evaluations and never chooses legal moves. If the LLM is missing
or fails, the grounded template is used unchanged.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any

import chess

from .engine import MATE_CP, PIECE_VALUES

logger = logging.getLogger(__name__)

PIECE_NAMES = {
    chess.PAWN: "pawn",
    chess.KNIGHT: "knight",
    chess.BISHOP: "bishop",
    chess.ROOK: "rook",
    chess.QUEEN: "queen",
    chess.KING: "king",
}
PHASE_LABELS = {"opening": "Opening", "middlegame": "Middlegame", "endgame": "Endgame"}
TAG_LABELS = {
    "fork": "Fork",
    "pin": "Pin",
    "hanging_piece": "Hanging piece",
    "check": "Check",
    "checkmate": "Checkmate",
    "capture": "Capture",
    "castle": "King safety",
    "king_safety": "King safety",
    "development": "Piece development",
    "center": "Centre control",
    "pawn_structure": "Pawn structure",
    "passed_pawn": "Passed pawn",
    "promotion": "Promotion",
    "endgame": "Endgame technique",
}
CENTRE_SQUARES = {"d4", "e4", "d5", "e5"}
CENTER_BONUS_SQUARES = {"d4", "e4", "d5", "e5", "c4", "f4", "c5", "f5"}


def _add(tags: list[str], notes: list[str], tag: str, note: str | None = None) -> None:
    if tag not in tags:
        tags.append(tag)
    if note:
        notes.append(note)


def _unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def detect_move_features(board: chess.Board, move: chess.Move, *, phase: str | None = None) -> dict:
    """Describe concrete, checkable effects of a legal move on `board`.

    Returns tags (machine themes) and short verb phrases grounded in the board.
    This is intentionally conservative: if a tactic is not clearly present,
    no claim is made about it.
    """
    phase = phase or "middlegame"
    before = board
    moving_color = before.turn
    enemy = not moving_color
    piece = before.piece_at(move.from_square)
    captured = before.piece_at(move.to_square)
    is_ep = before.is_en_passant(move)
    was_castle = before.is_castling(move)
    moving_name = PIECE_NAMES.get(piece.piece_type, "piece") if piece else "piece"
    to_sq = move.to_square
    to_name = chess.square_name(to_sq)

    tags: list[str] = []
    notes: list[str] = []
    after = before.copy(stack=False)
    after.push(move)

    if after.is_checkmate():
        _add(tags, notes, "checkmate", "delivers checkmate")
        _add(tags, notes, "check")
    elif after.is_check():
        _add(tags, notes, "check", "gives check")

    if move.promotion:
        promoted = PIECE_NAMES.get(move.promotion, "piece")
        _add(tags, notes, "promotion", f"promotes the pawn to a {promoted}")

    if captured is not None or is_ep:
        captured_type = captured.piece_type if captured is not None else chess.PAWN
        captured_name = PIECE_NAMES.get(captured_type, "piece")
        _add(tags, notes, "capture")
        defenders = after.attackers(enemy, to_sq)
        if not defenders and PIECE_VALUES[captured_type] >= 300:
            _add(tags, notes, "hanging_piece", f"captures the loose {captured_name} on {to_name} and wins it")
        elif is_ep:
            notes.append("captures en passant")
        else:
            notes.append(f"captures the {captured_name} on {to_name}")

    # A fork attacks two or more valuable enemy pieces (king counts) with the moved piece.
    moved_piece = after.piece_at(to_sq)
    if moved_piece is not None and moved_piece.piece_type != chess.KING:
        targets: list[tuple[chess.Square, chess.Piece]] = []
        for sq in after.attacks(to_sq):
            target_piece = after.piece_at(sq)
            if target_piece is None or target_piece.color != enemy:
                continue
            if target_piece.piece_type == chess.KING or PIECE_VALUES[target_piece.piece_type] >= 300:
                targets.append((sq, target_piece))
        if len(targets) >= 2 and any(p.piece_type != chess.KING for _, p in targets):
            described = [
                f"{PIECE_NAMES[p.piece_type]} on {chess.square_name(sq)}" for sq, p in targets[:3]
            ]
            _add(tags, notes, "fork", "forks the " + " and the ".join(described))

    # A pin created by the moved sliding piece.
    if moved_piece is not None and moved_piece.piece_type in (chess.BISHOP, chess.ROOK, chess.QUEEN):
        pinned: list[str] = []
        for sq, other in after.piece_map().items():
            if other.color != enemy or other.piece_type == chess.KING:
                continue
            if after.pin(enemy, sq) == to_sq:
                pinned.append(f"{PIECE_NAMES[other.piece_type]} on {chess.square_name(sq)}")
        if pinned:
            _add(tags, notes, "pin", f"pins the {pinned[0]} to the king")

    if was_castle:
        _add(tags, notes, "castle", "castles the king to safety")
        _add(tags, notes, "king_safety")

    if piece is not None and piece.piece_type in (chess.KNIGHT, chess.BISHOP) and phase == "opening":
        home_rank = 0 if moving_color == chess.WHITE else 7
        if chess.square_rank(move.from_square) == home_rank and chess.square_rank(to_sq) != home_rank:
            note = f"develops the {moving_name} to {to_name}"
            if to_name in CENTER_BONUS_SQUARES:
                note += " and takes the centre"
            _add(tags, notes, "development", note)

    if piece is not None and piece.piece_type == chess.PAWN:
        if to_name in CENTRE_SQUARES:
            _add(tags, notes, "center", "takes space in the centre")
        else:
            _add(tags, notes, "pawn_structure", "adjusts the pawn structure")
        if phase == "endgame" and not is_ep:
            file_idx = chess.square_file(to_sq)
            rank_idx = chess.square_rank(to_sq)
            direction = 1 if moving_color == chess.WHITE else -1
            passed = True
            for sq, other in after.piece_map().items():
                if other.color != enemy or other.piece_type != chess.PAWN:
                    continue
                if abs(chess.square_file(sq) - file_idx) <= 1:
                    relative_rank = (chess.square_rank(sq) - rank_idx) * direction
                    if relative_rank > 0:
                        passed = False
                        break
            if passed:
                _add(tags, notes, "passed_pawn", f"pushes the passed pawn to {to_name}")

    if piece is not None and piece.piece_type == chess.KING and not was_castle and phase == "endgame":
        _add(tags, notes, "endgame", "activates the king")

    return {"tags": tags, "notes": notes}


def _effect_phrase(features: dict) -> str | None:
    notes = features.get("notes") or []
    if not notes:
        return None
    if len(notes) == 1:
        return notes[0]
    return " and ".join(notes[:2])


def _eval_to_user(eval_white: dict, user_color: str) -> int:
    value = int(eval_white.get("value", 0))
    return value if user_color == "white" else -value


def format_eval_for_user(eval_white: dict, user_color: str) -> str:
    """Format a White-POV evaluation from the user's point of view."""
    score_type = eval_white.get("type", "cp")
    value = _eval_to_user(eval_white, user_color)
    if score_type == "mate":
        if value > 0:
            return f"+M{abs(value)}"
        if value < 0:
            return f"-M{abs(value)}"
        return "0.00"
    sign = "+" if value >= 0 else "-"
    return f"{sign}{abs(value) / 100:.2f}"


def _themes(tags: list[str], phase: str) -> list[str]:
    labels = [TAG_LABELS[tag] for tag in tags if tag in TAG_LABELS]
    labels.append(PHASE_LABELS.get(phase, phase.title()))
    return _unique(labels)


def _safe_move(board: chess.Board, uci: str | None) -> chess.Move | None:
    if not uci:
        return None
    try:
        return board.parse_uci(uci)
    except ValueError:
        return None


def _template_explanation(payload: dict) -> dict:
    user_color = payload["user_color"]
    move_color = payload.get("move_color") or user_color
    opponent_move = move_color != user_color
    phase = payload["phase"]
    classification = payload["classification"]
    played_san = payload["played_san"]
    played_uci = payload["played_uci"]
    best_san = payload["best_san"]
    best_uci = payload["best_uci"]
    loss = float(payload.get("loss_win_pct") or 0.0)
    win_before = float(payload.get("win_before") or 0.0)
    win_after = float(payload.get("win_after") or 0.0)
    flagged = classification in ("Inaccuracy", "Mistake", "Blunder")

    board_before = chess.Board(payload["fen_before"])
    board_after = chess.Board(payload["fen_after"])
    played_move = _safe_move(board_before, played_uci)
    best_move = _safe_move(board_before, best_uci)

    best_features = detect_move_features(board_before, best_move, phase=phase) if best_move else {"tags": [], "notes": []}
    played_features = detect_move_features(board_before, played_move, phase=phase) if played_move else {"tags": [], "notes": []}
    refutation = payload.get("refutation")
    ref_features = {"tags": [], "notes": []}
    if refutation:
        ref_move = _safe_move(board_after, refutation.get("uci"))
        if ref_move is not None:
            ref_features = detect_move_features(board_after, ref_move, phase=phase)

    tactical_tags = _unique(
        [t for t in ref_features["tags"] if t in ("fork", "pin", "hanging_piece", "check", "checkmate", "capture", "promotion")]
        + [t for t in best_features["tags"] if t in ("fork", "pin", "hanging_piece", "check", "checkmate", "capture", "promotion")]
        + [t for t in played_features["tags"] if t in ("fork", "pin", "hanging_piece", "check", "checkmate", "capture", "promotion")]
    )
    themes = _themes(_unique(best_features["tags"] + played_features["tags"] + ref_features["tags"]), phase)

    eval_before_text = format_eval_for_user(payload["eval_before"], user_color)
    eval_after_text = format_eval_for_user(payload["eval_after"], user_color)
    pv_text = (payload.get("pv") or {}).get("text") or best_san

    # Headline
    if flagged:
        if opponent_move:
            headline = f"Opponent's {played_san} was a {classification.lower()}: they lost {loss:.1f}% win chance."
        else:
            headline = f"{played_san} was a {classification.lower()}: {loss:.1f}% win chance lost."
    elif classification == "Book":
        headline = f"Book move: {played_san}."
    elif played_uci == best_uci:
        headline = f"Opponent's best move: {played_san}." if opponent_move else f"Best move: {played_san}."
    else:
        if opponent_move:
            headline = f"Opponent's {played_san} was solid (practically equal to {best_san})."
        else:
            headline = f"Best move: {played_san} (practically equal to {best_san})."

    # Summary: two short sentences, all facts from the payload.
    if flagged:
        if opponent_move:
            summary = (
                f"Stockfish wanted {best_san} for your opponent before {played_san}. "
                f"After {played_san}, your win chance rose from {win_before:.0f}% to {win_after:.0f}%."
            )
        else:
            summary = (
                f"Stockfish wanted {best_san} before {played_san}. "
                f"After {played_san}, your win chance fell from {win_before:.0f}% to {win_after:.0f}%."
            )
    elif classification == "Book":
        if opponent_move:
            summary = (
                f"{played_san} is main-line opening theory for your opponent. "
                f"Your win chance stays at about {win_after:.0f}%."
            )
        elif played_uci == best_uci:
            summary = (
                f"{played_san} is main-line opening theory and also Stockfish's top move. "
                f"Your win chance stays at about {win_after:.0f}%."
            )
        else:
            summary = (
                f"{played_san} is main-line opening theory, while Stockfish prefers {best_san}. "
                f"Your win chance stays at about {win_after:.0f}%."
            )
    elif played_uci == best_uci:
        if opponent_move:
            summary = (
                f"{played_san} is Stockfish's top move for your opponent. "
                f"Your win chance stays at about {win_after:.0f}%."
            )
        else:
            summary = (
                f"{played_san} is Stockfish's top move. "
                f"Your win chance stays at about {win_after:.0f}%."
            )
    else:
        if opponent_move:
            summary = (
                f"{played_san} gives up only {loss:.1f}% win chance for your opponent, so it is "
                f"practically as good as Stockfish's first choice, {best_san}."
            )
        else:
            summary = (
                f"{played_san} gives up only {loss:.1f}% win chance, so it is practically as good as "
                f"Stockfish's first choice, {best_san}."
            )

    points: list[dict] = []

    # 1. What the best move does.
    best_phrase = _effect_phrase(best_features)
    if best_phrase:
        best_text = f"{best_san} {best_phrase}. Stockfish's top line is {pv_text} ({eval_before_text})."
    else:
        best_text = f"{best_san} was Stockfish's top choice. Its top line is {pv_text} ({eval_before_text})."
    points.append({"kind": "best", "label": "Opponent's best" if opponent_move else "Best move", "text": best_text})

    # 2. What the played move did or missed.
    played_phrase = _effect_phrase(played_features)
    loser = "your opponent's" if opponent_move else "your"
    if flagged:
        if played_phrase:
            played_text = f"{played_san} {played_phrase}. Even so, {loser} win chance dropped by {loss:.1f}%."
        else:
            played_text = (
                f"{played_san} made no immediate capture, check or threat. "
                f"{loser.capitalize()} win chance dropped by {loss:.1f}%."
            )
    elif classification == "Book":
        if opponent_move:
            if played_uci == best_uci:
                played_text = f"{played_san} follows a main line and matches the engine's first choice."
            else:
                played_text = f"{played_san} follows a book line. It gives your opponent {loss:.1f}% less win chance than {best_san}."
        elif played_uci == best_uci:
            played_text = f"{played_san} follows the main line and matches the engine's first choice."
        else:
            played_text = f"{played_san} follows a book line. It gives up {loss:.1f}% win chance compared with {best_san}."
    elif played_uci == best_uci:
        if opponent_move:
            played_text = f"{played_san} matches the engine's first choice for your opponent and keeps the evaluation at {eval_after_text}."
        else:
            played_text = f"{played_san} matches the engine's first choice and keeps the evaluation at {eval_after_text}."
    else:
        if opponent_move:
            played_text = (
                f"{played_san} gives up only {loss:.1f}% win chance for your opponent, so it is practically as good as {best_san}."
            )
        else:
            played_text = (
                f"{played_san} gives up only {loss:.1f}% win chance, so it is practically as good as {best_san}."
            )
    points.append({"kind": "played", "label": "Opponent's move" if opponent_move else "Your move", "text": played_text})

    # 3. Refutation or opponent reply.
    if not refutation:
        if board_after.is_checkmate():
            ref_label = "Checkmate"
            if opponent_move:
                ref_text = f"{played_san} delivers checkmate, so you have no reply."
            else:
                ref_text = f"{played_san} delivers checkmate, so the opponent has no reply."
        elif board_after.is_stalemate():
            ref_label = "Draw"
            if opponent_move:
                ref_text = f"{played_san} leaves you with no legal move: stalemate and a draw."
            else:
                ref_text = f"{played_san} leaves the opponent with no legal move: stalemate and a draw."
        else:
            ref_label = "Reply"
            ref_text = f"The game ends after {played_san}. There is no reply."
    else:
        ref_san = refutation.get("san", "")
        ref_line = refutation.get("text") or ref_san
        ref_phrase = _effect_phrase(ref_features)
        if flagged and opponent_move:
            ref_label = "Your chance"
            if ref_phrase:
                ref_text = f"{ref_san} is your best reply: it {ref_phrase}. The continuation runs {ref_line}."
            else:
                ref_text = f"{ref_san} is your best reply. The continuation runs {ref_line}."
        elif flagged:
            ref_label = "Punishment"
            if ref_phrase:
                ref_text = f"{ref_san} is the punishment: it {ref_phrase}. The refutation line runs {ref_line}."
            else:
                ref_text = f"{ref_san} is the punishment. The refutation line runs {ref_line}."
        elif opponent_move:
            ref_label = "Your reply"
            if ref_phrase:
                ref_text = f"Your best reply is {ref_san}, which {ref_phrase}. The line can continue {ref_line}."
            else:
                ref_text = f"Your best reply is {ref_san}. The line can continue {ref_line}."
        else:
            ref_label = "Opponent's reply"
            if ref_phrase:
                ref_text = f"The opponent's best reply is {ref_san}, which {ref_phrase}. The line can continue {ref_line}."
            else:
                ref_text = f"The opponent's best reply is {ref_san}. The line can continue {ref_line}."
    points.append({"kind": "refutation", "label": ref_label, "text": ref_text})

    # One-sentence takeaway.
    ref_tags = set(ref_features["tags"])
    best_tags = set(best_features["tags"])
    reply_san = refutation.get("san") if refutation else None
    if flagged and opponent_move:
        if "checkmate" in ref_tags and reply_san:
            takeaway = f"{played_san} allows checkmate: {reply_san} ends the game."
        elif "hanging_piece" in ref_tags and reply_san:
            takeaway = f"{played_san} leaves material loose: your best reply {reply_san} wins it."
        elif "fork" in ref_tags and reply_san:
            takeaway = f"{played_san} walks into a fork: {reply_san} attacks two pieces."
        elif reply_san and "capture" in ref_tags and "check" in ref_tags:
            takeaway = f"{played_san} allows {reply_san}, a capture with check."
        elif phase == "opening" and reply_san:
            takeaway = f"Your opponent's {classification.lower()} {played_san} is a chance to take the initiative with {reply_san}."
        elif reply_san:
            takeaway = f"After {played_san}, check your forcing moves first: {reply_san} is Stockfish's top reply."
        else:
            takeaway = f"Your opponent's {classification.lower()} {played_san} gives you a chance; look for your most forcing reply."
    elif flagged:
        if "checkmate" in ref_tags:
            takeaway = f"Always check forcing replies first: {played_san} walked into {refutation.get('san') if refutation else 'checkmate'}."
        elif "hanging_piece" in ref_tags:
            takeaway = f"Before you move, check every loose piece: {played_san} let the opponent win material."
        elif "fork" in ref_tags:
            takeaway = f"Before you move, ask what your opponent can attack next: {played_san} allowed a fork."
        elif best_tags & {"fork", "hanging_piece", "checkmate"} and not (ref_tags & {"pin", "fork", "hanging_piece", "checkmate"}):
            takeaway = f"Look for forcing moves first: {best_san} was a concrete tactic you missed."
        elif phase == "opening":
            takeaway = f"Prepare this opening line: knowing {best_san} before the game would have saved {loss:.1f}% win chance."
        elif phase == "endgame":
            takeaway = f"In the endgame, calculate the pawn race before you commit: {best_san} kept the better chances."
        elif "king_safety" in ref_tags or "check" in ref_tags:
            takeaway = f"Deal with checks and king safety before you start your own plan: {refutation.get('san') if refutation else 'the check'} had to be answered."
        elif classification == "Inaccuracy":
            takeaway = f"Look for the most forcing move first: {best_san} kept more of your advantage."
        else:
            takeaway = "Pause for a blunder check before each move: name your opponent's best reply before you commit."
    elif opponent_move:
        if classification == "Book":
            takeaway = f"Your opponent played theory with {played_san}; learn the plan behind it."
        elif played_uci == best_uci:
            takeaway = f"Your opponent found {played_san}. Look at the idea behind it before you choose your reply."
        elif reply_san:
            takeaway = f"Your opponent's {played_san} is slightly imprecise; {reply_san} is your best reply."
        else:
            takeaway = f"Your opponent's {played_san} is playable; keep your plan simple."
    elif classification == "Book":
        takeaway = f"Book move {played_san} is fine, but learn the plan behind it, not just the moves."
    elif played_uci == best_uci:
        takeaway = f"Good calculation: {played_san} was the engine's top move, so try to understand why it works."
    else:
        takeaway = f"{played_san} is a safe alternative to {best_san}; when two moves are this close, choose the one you understand better."

    return {
        "headline": headline,
        "summary": summary,
        "points": points,
        "takeaway": takeaway,
        "themes": themes,
        "tactical_tags": tactical_tags,
        "tags": {
            "best": best_features["tags"],
            "played": played_features["tags"],
            "refutation": ref_features["tags"],
        },
        "eval_before_text": eval_before_text,
        "eval_after_text": eval_after_text,
        "source": "grounded-template",
    }


LLM_SYSTEM_PROMPT = """You are a concise chess coach. You receive a JSON object with pre-computed engine facts and a grounded draft explanation. The engine has already chosen all legal moves, evaluations and lines. Never calculate, guess or invent a move, variation, centipawn score, percentage or tactical motif that is not in the JSON. Use only the supplied facts. Rewrite the draft to be clear and direct for a club player. Keep the same meaning and do not add new claims. Return only valid JSON with keys: headline (one short sentence), summary (two short sentences), points (array of exactly three strings, in the same order: best move, played move, refutation/reply), takeaway (exactly one sentence)."""


def _refine_with_llm(template: dict, payload: dict, facts: dict) -> dict:
    api_key = os.environ.get("COACH_LLM_API_KEY", "").strip()
    if not api_key:
        return template
    base_url = os.environ.get("COACH_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.environ.get("COACH_LLM_MODEL", "gpt-4o-mini")
    try:
        timeout = float(os.environ.get("COACH_LLM_TIMEOUT", "20"))
    except ValueError:
        timeout = 20.0
    llm_facts = dict(facts)
    llm_facts["draft"] = {
        "headline": template["headline"],
        "summary": template["summary"],
        "points": [p["text"] for p in template["points"]],
        "takeaway": template["takeaway"],
    }
    body = {
        "model": model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": LLM_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(llm_facts, ensure_ascii=True)},
        ],
    }
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"].strip()
        if content.startswith("```"):
            content = content.strip("`")
            if content.lower().startswith("json"):
                content = content[4:].strip()
        refined = json.loads(content)
        headline = refined.get("headline")
        summary = refined.get("summary")
        takeaway = refined.get("takeaway")
        raw_points = refined.get("points")
        if not (isinstance(headline, str) and isinstance(summary, str) and isinstance(takeaway, str)):
            raise ValueError("LLM response is missing text fields")
        if not isinstance(raw_points, list) or len(raw_points) != len(template["points"]):
            raise ValueError("LLM response has the wrong number of points")
        if not all(isinstance(p, str) and p.strip() for p in raw_points):
            raise ValueError("LLM points must be non-empty strings")
        points = []
        for template_point, text in zip(template["points"], raw_points):
            points.append({**template_point, "text": text.strip()})
        return {
            **template,
            "headline": headline.strip(),
            "summary": summary.strip(),
            "points": points,
            "takeaway": takeaway.strip(),
            "source": "llm",
        }
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        logger.warning("Coach LLM unavailable, using grounded template: %s", exc)
        return template


def explain_move(payload: dict, *, use_llm: bool = True) -> dict:
    """Build a grounded explanation from a pre-computed move analysis payload."""
    template = _template_explanation(payload)
    if not use_llm or not os.environ.get("COACH_LLM_API_KEY", "").strip():
        return template
    facts = {
        "user_color": payload.get("user_color"),
        "phase": payload.get("phase"),
        "classification": payload.get("classification"),
        "move_number": payload.get("move_number"),
        "played_san": payload.get("played_san"),
        "played_uci": payload.get("played_uci"),
        "best_san": payload.get("best_san"),
        "best_uci": payload.get("best_uci"),
        "fen_before": payload.get("fen_before"),
        "fen_after": payload.get("fen_after"),
        "loss_win_pct": payload.get("loss_win_pct"),
        "win_before": payload.get("win_before"),
        "win_after": payload.get("win_after"),
        "eval_before_text": template["eval_before_text"],
        "eval_after_text": template["eval_after_text"],
        "top_line": (payload.get("pv") or {}).get("text"),
        "refutation": payload.get("refutation"),
        "tactical_tags": template["tactical_tags"],
        "detected_effects": template["tags"],
        "source": "Stockfish engine JSON" if not payload.get("engine_fallback") else "material fallback engine JSON",
    }
    return _refine_with_llm(template, payload, facts)
