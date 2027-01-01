"""Pipeline tests using the transparent fallback engine (no Stockfish needed)."""
import pytest

from app.analysis import FLAGGED, run_sandbox, SandboxError, analyze_game, queue_analysis
from app.db import get_game_detail, get_game_summary, insert_game, list_games
from app.engine import FALLBACK_NAME, HeuristicEngine
from app.importers import parse_pgn_games
from app.weaknesses import CATEGORIES, get_weakness_summary

TRAP_PGN = """[Event "Club Rapid"]
[Site "Local"]
[Date "2026.11.08"]
[White "You"]
[Black "Opponent"]
[Result "0-1"]
[ECO "C20"]
[Opening "King's Pawn Game"]

1. e4 e5 2. Nf3 Nc6 3. Bc4 Nd4 4. Nxe5 Qg5 5. Nxf7 Qxg2 6. Rf1 Qxe4+ 7. Be2 Nf3# 0-1
"""


def _store_sample(temp_db):
    parsed = parse_pgn_games(TRAP_PGN, user_color="white")
    return insert_game(parsed[0])[0]


def test_analysis_pipeline_stores_every_move_and_user_weaknesses(temp_db):
    game_id = _store_sample(temp_db)
    assert analyze_game(game_id, depth=8, multi_pv=3, engine_factory=HeuristicEngine) is True

    detail = get_game_detail(game_id)
    game = detail["game"]
    assert game["status"] == "done"
    assert game["engine_fallback"] is True
    assert game["engine_name"] == FALLBACK_NAME
    assert game["total_moves"] == 14  # every ply, both players
    assert game["progress_moves"] == 14
    assert detail["user_color"] == "white"
    assert len(detail["move_list"]) == 14
    assert len(detail["analyses"]) == 14
    assert [m["ply"] for m in detail["move_list"] if m["is_user"]] == [1, 3, 5, 7, 9, 11, 13]
    assert [a["ply"] for a in detail["analyses"]] == list(range(1, 15))
    assert [a["color"] for a in detail["analyses"]] == [
        "white" if ply % 2 else "black" for ply in range(1, 15)
    ]

    flagged_user = []
    for analysis in detail["analyses"]:
        assert analysis["classification"] in ("Best", "Book", "Inaccuracy", "Mistake", "Blunder")
        assert analysis["best_move"]["san"]
        assert analysis["best_move"]["uci"]
        assert analysis["pv"]["pv_text"]
        assert isinstance(analysis["alternatives"], list) and len(analysis["alternatives"]) >= 1
        assert analysis["refutation"] is None or analysis["refutation"]["san"]
        assert 0.0 <= analysis["win_before"] <= 100.0
        assert 0.0 <= analysis["win_after"] <= 100.0
        assert analysis["loss_win_pct"] >= 0.0
        explanation = analysis["explanation"]
        assert explanation["summary"]
        assert len(explanation["points"]) == 3
        assert [p["kind"] for p in explanation["points"]] == ["best", "played", "refutation"]
        assert explanation["takeaway"]
        assert explanation["source"] == "grounded-template"
        assert isinstance(analysis["themes"], list)
        if analysis["color"] != "white":
            # Opponent blunders are classified, but never counted as the user's weakness.
            assert analysis["weakness_primary"] is None
        elif analysis["classification"] in FLAGGED:
            flagged_user.append(analysis)
            assert analysis["weakness_primary"] in CATEGORIES
        else:
            assert analysis["weakness_primary"] is None

    # The pigeonhole of a 1-ply fallback still contains losing moves in this miniature.
    assert flagged_user, "the sample trap should produce at least one flagged user move"
    summary = get_game_summary(game_id)
    # Game card counts cover the user's moves only.
    user_analyses = [a for a in detail["analyses"] if a["color"] == "white"]
    assert (
        summary["counts"]["Best"]
        + summary["counts"]["Book"]
        + len(flagged_user)
        == len(user_analyses)
    )

    patterns = get_weakness_summary()
    assert patterns["games_analyzed"] == 1
    assert patterns["flagged_total"] == len(flagged_user)
    assert sum(c["count"] for c in patterns["categories"]) == len(flagged_user)
    assert all(c["games"] == 1 for c in patterns["categories"])
    assert len(patterns["recent"]) == len(flagged_user)
    assert patterns["recent"][0]["loss_win_pct"] >= patterns["recent"][-1]["loss_win_pct"]


def test_each_position_is_searched_once_across_the_game(temp_db):
    """The position after a move is the position before the next move, so reuse its lines."""
    game_id = _store_sample(temp_db)

    class CountingEngine(HeuristicEngine):
        calls = 0

        def analyse(self, fen, depth=1, multipv=3):
            CountingEngine.calls += 1
            return super().analyse(fen, depth, multipv)

    assert analyze_game(game_id, depth=8, multi_pv=3, engine_factory=CountingEngine) is True
    # 14 plies: starting position + 13 positions before the final checkmate. The final mate
    # is terminal and needs no search.
    assert CountingEngine.calls == 14


def test_reanalysis_replaces_old_rows_instead_of_duplicating(temp_db):
    game_id = _store_sample(temp_db)
    analyze_game(game_id, depth=8, engine_factory=HeuristicEngine)
    first = get_game_detail(game_id)
    first_patterns = get_weakness_summary()

    assert analyze_game(game_id, depth=8, engine_factory=HeuristicEngine) is True
    second = get_game_detail(game_id)
    second_patterns = get_weakness_summary()

    assert len(second["analyses"]) == len(first["analyses"]) == 14
    assert second_patterns["flagged_total"] == first_patterns["flagged_total"]
    assert sum(c["count"] for c in second_patterns["categories"]) == second_patterns["flagged_total"]


def test_analysis_failure_is_recorded_and_old_analysis_is_removed(temp_db):
    game_id = _store_sample(temp_db)
    analyze_game(game_id, depth=8, engine_factory=HeuristicEngine)

    class BrokenEngine:
        name = "Broken test engine"
        is_fallback = False

        def analyse(self, fen, depth, multipv):
            raise RuntimeError("engine exploded")

        def close(self):
            pass

    assert analyze_game(game_id, depth=8, engine_factory=BrokenEngine) is False
    detail = get_game_detail(game_id)
    assert detail["game"]["status"] == "error"
    assert "engine exploded" in detail["game"]["error"]
    assert detail["analyses"] == []
    assert get_weakness_summary()["flagged_total"] == 0


def test_queue_analysis_rejects_duplicate_and_unknown_games(temp_db):
    from app.analysis import AnalysisInProgressError

    with pytest.raises(LookupError):
        queue_analysis(999, depth=8)

    # Simulate a game that is already queued/running without spawning a real engine.
    game_id = _store_sample(temp_db)
    from app.db import db_session

    with db_session() as conn:
        conn.execute("UPDATE games SET status = 'analyzing' WHERE id = ?", (game_id,))
    with pytest.raises(AnalysisInProgressError):
        queue_analysis(game_id, depth=8)


def test_sandbox_evaluates_legal_alternatives_and_rejects_illegal_moves(temp_db):
    game_id = _store_sample(temp_db)
    analyze_game(game_id, depth=8, engine_factory=HeuristicEngine)

    result = run_sandbox(game_id, 1, "d2d4", engine_factory=HeuristicEngine)
    analysis = result["analysis"]
    assert analysis["uci"] == "d2d4"
    assert analysis["san"] == "d4"
    assert analysis["best_move"]["san"]
    assert analysis["classification"] in ("Best", "Book", "Inaccuracy", "Mistake", "Blunder")
    assert analysis["explanation"]["takeaway"]
    assert len(analysis["explanation"]["points"]) == 3
    assert result["engine"]["is_fallback"] is True

    with pytest.raises(SandboxError, match="legal"):
        run_sandbox(game_id, 1, "e2e5", engine_factory=HeuristicEngine)

    with pytest.raises(SandboxError, match="no saved analysis"):
        run_sandbox(game_id, 99, "e2e4", engine_factory=HeuristicEngine)

    # Sandbox tries are not added to stored moves or weakness totals.
    assert len(get_game_detail(game_id)["analyses"]) == 14
    assert get_game_summary(game_id)["progress_moves"] == 14


def test_analysis_of_one_ply_game_checks_the_opponent_move_but_adds_no_weakness(temp_db):
    pgn = """[Event "One ply"]
[White "A"]
[Black "B"]
[Result "*"]

1. e4 *
"""
    game = parse_pgn_games(pgn, user_color="black")[0]
    game_id = insert_game(game)[0]
    assert analyze_game(game_id, depth=8, engine_factory=HeuristicEngine) is True
    detail = get_game_detail(game_id)
    assert detail["game"]["status"] == "done"
    assert detail["game"]["total_moves"] == 1
    assert [a["ply"] for a in detail["analyses"]] == [1]
    assert detail["analyses"][0]["color"] == "white"
    assert detail["analyses"][0]["weakness_primary"] is None
    assert detail["analyses"][0]["explanation"]["summary"]
    assert list_games()[0]["id"] == game_id
    assert get_weakness_summary()["flagged_total"] == 0
