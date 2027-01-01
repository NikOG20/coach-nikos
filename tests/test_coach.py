"""Tests for grounded coach explanations and weakness grouping."""
import chess

from app.analysis import _finish_analysis_metadata, build_move_analysis
from app.coach import detect_move_features, explain_move, format_eval_for_user
from app.engine import EngineLine
from app.weaknesses import choose_weakness


def test_format_eval_for_user_is_perspective_aware():
    assert format_eval_for_user({"type": "cp", "value": 35}, "white") == "+0.35"
    assert format_eval_for_user({"type": "cp", "value": 35}, "black") == "-0.35"
    assert format_eval_for_user({"type": "cp", "value": -120}, "white") == "-1.20"
    assert format_eval_for_user({"type": "cp", "value": -120}, "black") == "+1.20"
    assert format_eval_for_user({"type": "mate", "value": 3}, "white") == "+M3"
    assert format_eval_for_user({"type": "mate", "value": 3}, "black") == "-M3"
    assert format_eval_for_user({"type": "mate", "value": -2}, "white") == "-M2"
    assert format_eval_for_user({"type": "mate", "value": -2}, "black") == "+M2"


def test_detect_move_features_finds_castling_development_and_fork():
    board = chess.Board()
    for san in ("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5"):
        board.push_san(san)
    castle = detect_move_features(board, board.parse_san("O-O"), phase="opening")
    assert "castle" in castle["tags"] and "king_safety" in castle["tags"]
    assert any("castles" in note for note in castle["notes"])

    start = chess.Board()
    knight = detect_move_features(start, start.parse_san("Nf3"), phase="opening")
    assert "development" in knight["tags"]
    assert any("develops the knight to f3" in note for note in knight["notes"])

    # Black king h8, black rook g5, white knight d6: Nf7+ forks the king and the rook.
    fork_board = chess.Board("7k/8/3N4/6r1/8/8/8/4K3 w - - 0 1")
    fork = detect_move_features(fork_board, fork_board.parse_san("Nf7+"), phase="middlegame")
    assert "fork" in fork["tags"]
    assert any("forks the" in note for note in fork["notes"])


def test_blunder_explanation_uses_only_grounded_engine_facts():
    board = chess.Board()
    for san in ("e4", "e5", "Bc4", "Nc6", "Qh5"):
        board.push_san(san)
    move = board.parse_san("Nf6")
    pre = [EngineLine(1, "cp", 0, ["d7d6", "d2d4"])]
    # After Nf6 it is White's move; mate in 1 for White is Qxf7#.
    post = [EngineLine(1, "mate", 1, ["h5f7"])]

    analysis = build_move_analysis(
        board, move, pre, post, multipv=3, user_color="black", is_book=False
    )
    assert analysis["classification"] == "Blunder"
    assert analysis["loss_win_pct"] == 50.0
    assert analysis["refutation"]["san"] == "Qxf7#"
    assert analysis["refutation"]["uci"] == "h5f7"

    result = _finish_analysis_metadata(analysis, user_color="black", engine_fallback=False)
    explanation = result["explanation"]
    assert explanation["source"] == "grounded-template"
    assert explanation["headline"].startswith("Nf6 was a blunder")
    assert "d6" in explanation["summary"] and "Nf6" in explanation["summary"]
    assert "50% to 0%" in explanation["summary"]
    assert [p["kind"] for p in explanation["points"]] == ["best", "played", "refutation"]
    assert "d6" in explanation["points"][0]["text"]
    assert "d7d6" not in explanation["points"][0]["text"]  # human SAN PV only
    assert "Qxf7#" in explanation["points"][2]["text"]
    assert "checkmate" in explanation["points"][2]["text"].lower()
    # The refutation text must quote the engine's PV, not a guessed line.
    assert "Qxf7#" in explanation["points"][2]["text"]
    assert explanation["takeaway"].count(".") == 1
    assert "forcing" in explanation["takeaway"].lower() or "check" in explanation["takeaway"].lower()
    assert "Checkmate" in explanation["themes"]
    assert "checkmate" in explanation["tactical_tags"]
    assert result["weakness_primary"] == "tactical_blunders"


def test_book_explanation_is_labelled_and_mentions_the_best_line():
    board = chess.Board()
    move = board.parse_san("e4")
    pre = [EngineLine(1, "cp", 25, ["e2e4", "e7e5", "g1f3"])]
    post = [EngineLine(1, "cp", -25, ["e7e5", "g1f3", "b8c6"])]
    analysis = build_move_analysis(
        board, move, pre, post, multipv=3, user_color="white", is_book=True
    )
    result = _finish_analysis_metadata(analysis, user_color="white", engine_fallback=False)
    explanation = result["explanation"]
    assert result["classification"] == "Book"
    assert explanation["headline"] == "Book move: e4."
    assert "Book move" in explanation["takeaway"]
    assert "1... e5 2. Nf3 Nc6" in explanation["points"][2]["text"]
    assert result["weakness_primary"] is None
    assert "opening" in " ".join(result["themes"]).lower()


def test_llm_path_rewrites_text_but_preserves_engine_points(monkeypatch):
    """A fake HTTP response can reword text; labels and kinds stay anchored."""
    import json as json_module
    import urllib.request

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            content = json_module.dumps(
                {
                    "headline": "Nf6 missed the threat.",
                    "summary": "Nf6 was a blunder. Qxf7# ends the game.",
                    "points": ["d6 was the engine's top move.", "Nf6 allowed mate.", "Qxf7# is checkmate."],
                    "takeaway": "Check forcing replies before you move.",
                }
            )
            return json_module.dumps({"choices": [{"message": {"content": content}}]}).encode()

    monkeypatch.setenv("COACH_LLM_API_KEY", "test-key-not-real")
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=20: FakeResponse())

    board = chess.Board()
    for san in ("e4", "e5", "Bc4", "Nc6", "Qh5"):
        board.push_san(san)
    move = board.parse_san("Nf6")
    analysis = build_move_analysis(
        board,
        move,
        [EngineLine(1, "cp", 0, ["d7d6", "d2d4"])],
        [EngineLine(1, "mate", 1, ["h5f7"])],
        multipv=3,
        user_color="black",
        is_book=False,
    )
    result = _finish_analysis_metadata(analysis, user_color="black", engine_fallback=False)
    explanation = result["explanation"]
    assert explanation["source"] == "llm"
    assert explanation["headline"] == "Nf6 missed the threat."
    # Kinds and labels stay from the grounded template, not from the LLM.
    assert [p["kind"] for p in explanation["points"]] == ["best", "played", "refutation"]
    assert [p["label"] for p in explanation["points"]] == ["Best move", "Your move", "Punishment"]
    assert explanation["points"][2]["text"] == "Qxf7# is checkmate."


def test_bad_llm_response_falls_back_to_grounded_template(monkeypatch):
    import urllib.request

    def boom(request, timeout=20):
        raise OSError("network down")

    monkeypatch.setenv("COACH_LLM_API_KEY", "test-key-not-real")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    payload = {
        "user_color": "white", "phase": "opening", "classification": "Book",
        "move_number": 1, "ply": 1, "played_uci": "e2e4", "played_san": "e4",
        "best_uci": "e2e4", "best_san": "e4", "fen_before": chess.STARTING_FEN,
        "fen_after": "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1",
        "loss_win_pct": 0.0, "win_before": 52.0, "win_after": 52.0,
        "eval_before": {"type": "cp", "value": 25}, "eval_after": {"type": "cp", "value": 25},
        "pv": {"text": "1. e4 e5 2. Nf3", "san": ["e4", "e5", "Nf3"], "uci": ["e2e4", "e7e5", "g1f3"]},
        "refutation": None, "alternatives": [], "engine_fallback": False,
    }
    explanation = explain_move(payload)
    assert explanation["source"] == "grounded-template"
    assert explanation["headline"] == "Book move: e4."


def test_opponent_blunder_is_classified_from_the_mover_and_explained_for_the_user():
    # White (the user) to move. White's Qh5 is fine; then Black (opponent) plays Nf6??.
    board = chess.Board()
    for san in ("e4", "e5", "Bc4", "Nc6", "Qh5"):
        board.push_san(san)
    move = board.parse_san("Nf6")
    pre = [EngineLine(1, "cp", 0, ["d7d6", "d2d4"])]
    post = [EngineLine(1, "mate", 1, ["h5f7"])]  # White mates in 1 after the blunder
    analysis = build_move_analysis(
        board, move, pre, post, multipv=3, user_color="white", is_book=False
    )
    assert analysis["color"] == "black"
    assert analysis["classification"] == "Blunder"
    assert analysis["loss_win_pct"] == 50.0
    # Win chance stays on the user's point of view and goes up.
    assert analysis["win_before"] == 50.0
    assert analysis["win_after"] == 100.0
    assert analysis["refutation"]["san"] == "Qxf7#"

    result = _finish_analysis_metadata(analysis, user_color="white", engine_fallback=False)
    assert result["weakness_primary"] is None  # not the user's weakness
    explanation = result["explanation"]
    assert explanation["headline"].startswith("Opponent's Nf6 was a blunder")
    assert "your win chance rose from 50% to 100%" in explanation["summary"]
    assert [p["label"] for p in explanation["points"]] == ["Opponent's best", "Opponent's move", "Your chance"]
    assert "Qxf7#" in explanation["points"][2]["text"]
    assert "checkmate" in explanation["takeaway"].lower()


def test_user_move_is_still_classified_from_the_mover_when_win_chance_is_user_pov():
    # Same position, but the user is Black. Now Nf6?? is the user's own blunder.
    board = chess.Board()
    for san in ("e4", "e5", "Bc4", "Nc6", "Qh5"):
        board.push_san(san)
    move = board.parse_san("Nf6")
    analysis = build_move_analysis(
        board,
        move,
        [EngineLine(1, "cp", 0, ["d7d6", "d2d4"])],
        [EngineLine(1, "mate", 1, ["h5f7"])],
        multipv=3,
        user_color="black",
        is_book=False,
    )
    assert analysis["color"] == "black"
    assert analysis["classification"] == "Blunder"
    assert analysis["win_before"] == 50.0
    assert analysis["win_after"] == 0.0
    result = _finish_analysis_metadata(analysis, user_color="black", engine_fallback=False)
    assert result["weakness_primary"] == "tactical_blunders"
    assert result["explanation"]["headline"].startswith("Nf6 was a blunder")


def test_choose_weakness_priorities():
    assert choose_weakness(classification="Best", phase="opening", win_before=65.0) is None
    assert choose_weakness(classification="Book", phase="opening", win_before=65.0) is None
    assert (
        choose_weakness(
            classification="Blunder", phase="opening", win_before=65.0,
            refutation_tags=["fork"], best_tags=["development"], played_tags=["development"],
        )
        == "tactical_blunders"
    )
    assert (
        choose_weakness(
            classification="Blunder", phase="opening", win_before=65.0,
            refutation_tags=["capture", "check"], best_tags=[], played_tags=[],
        )
        == "tactical_blunders"
    )
    assert (
        choose_weakness(
            classification="Mistake", phase="opening", win_before=65.0,
            refutation_tags=["development"], best_tags=[], played_tags=["development"],
        )
        == "opening_prep"
    )
    assert (
        choose_weakness(
            classification="Mistake", phase="endgame", win_before=70.0,
            refutation_tags=[], best_tags=[], played_tags=["endgame"],
        )
        == "endgame_conversion"
    )
    assert (
        choose_weakness(
            classification="Mistake", phase="endgame", win_before=30.0,
            refutation_tags=[], best_tags=[], played_tags=["endgame"],
        )
        == "endgame_defense"
    )
    assert (
        choose_weakness(
            classification="Inaccuracy", phase="middlegame", win_before=50.0,
            refutation_tags=["check"], best_tags=["king_safety"], played_tags=["check"],
        )
        == "king_safety"
    )
    assert (
        choose_weakness(
            classification="Inaccuracy", phase="middlegame", win_before=50.0,
            refutation_tags=[], best_tags=[], played_tags=["pawn_structure"],
        )
        == "pawn_structure"
    )
    assert (
        choose_weakness(
            classification="Inaccuracy", phase="middlegame", win_before=50.0,
            refutation_tags=[], best_tags=[], played_tags=[],
        )
        == "calculation"
    )
