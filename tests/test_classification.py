"""Tests for the pure move-classification and evaluation math."""
import chess
import pytest

from app.analysis import (
    BEST_MAX_LOSS,
    BOOK_MAX_LOSS,
    INACCURACY_MAX_LOSS,
    MISTAKE_MAX_LOSS,
    build_move_analysis,
    classify_move,
    classify_phase,
    cp_to_win_pct,
    eval_to_cp,
    normalize_lines,
    white_pov_eval,
    win_pct_for_user,
)
from app.engine import MATE_CP, EngineLine
from app.opening_book import is_book_move

START = chess.STARTING_FEN


# ---------------------------------------------------------------------------
# Win% and eval normalisation
# ---------------------------------------------------------------------------
def test_win_pct_is_50_at_equal_and_symmetric():
    assert cp_to_win_pct(0) == pytest.approx(50.0)
    for cp in (10, 75, 300, 900, 2500):
        assert cp_to_win_pct(cp) + cp_to_win_pct(-cp) == pytest.approx(100.0)
    assert cp_to_win_pct(100) == pytest.approx(59.1, abs=0.1)
    assert cp_to_win_pct(-100) == pytest.approx(40.9, abs=0.1)


def test_win_pct_is_monotonic_and_clamped():
    values = [cp_to_win_pct(cp) for cp in (-MATE_CP, -1000, -100, 0, 100, 1000, MATE_CP)]
    assert values == sorted(values)
    assert cp_to_win_pct(MATE_CP * 10) == pytest.approx(100.0)
    assert cp_to_win_pct(-MATE_CP * 10) == pytest.approx(0.0)
    assert cp_to_win_pct(2500) > 99.0


def test_win_pct_for_user_flips_for_black():
    assert win_pct_for_user(62.5, "white") == 62.5
    assert win_pct_for_user(62.5, "black") == pytest.approx(37.5)


def test_white_pov_eval_handles_cp_and_mate():
    assert white_pov_eval("cp", 45, chess.WHITE) == {"type": "cp", "value": 45}
    assert white_pov_eval("cp", 45, chess.BLACK) == {"type": "cp", "value": -45}
    assert white_pov_eval("mate", 3, chess.WHITE) == {"type": "mate", "value": 3}
    assert white_pov_eval("mate", 3, chess.BLACK) == {"type": "mate", "value": -3}
    # UCI "mate 0" means the side to move is already mated.
    assert white_pov_eval("mate", 0, chess.WHITE) == {"type": "mate", "value": -1}
    assert white_pov_eval("mate", 0, chess.BLACK) == {"type": "mate", "value": 1}


def test_eval_to_cp_maps_mates_to_large_scores():
    assert eval_to_cp({"type": "cp", "value": -37}) == -37
    assert eval_to_cp({"type": "mate", "value": 1}) == 9990
    assert eval_to_cp({"type": "mate", "value": -2}) == -9980
    assert eval_to_cp({"type": "mate", "value": 1}) > 900
    assert eval_to_cp({"type": "mate", "value": -1}) < -900


# ---------------------------------------------------------------------------
# Classification thresholds
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "played,best,loss,is_book,expected",
    [
        # Exact top move is always Best unless it is opening theory.
        ("e2e4", "e2e4", 0.0, False, "Best"),
        ("e2e4", "e2e4", 3.0, False, "Best"),
        # A different move within 2 win% counts as Best (practically equal).
        ("d2d4", "e2e4", 0.0, False, "Best"),
        ("d2d4", "e2e4", 1.99, False, "Best"),
        # Boundary at exactly 2.0 is no longer Best.
        ("d2d4", "e2e4", BEST_MAX_LOSS, False, "Inaccuracy"),
        ("d2d4", "e2e4", 5.0, False, "Inaccuracy"),
        ("d2d4", "e2e4", 9.99, False, "Inaccuracy"),
        # Boundary at exactly 10.0 is a Mistake.
        ("d2d4", "e2e4", INACCURACY_MAX_LOSS, False, "Mistake"),
        ("d2d4", "e2e4", 15.0, False, "Mistake"),
        ("d2d4", "e2e4", 19.99, False, "Mistake"),
        # Boundary at exactly 20.0 is a Blunder.
        ("d2d4", "e2e4", MISTAKE_MAX_LOSS, False, "Blunder"),
        ("d2d4", "e2e4", 60.0, False, "Blunder"),
        # Book takes priority over Best when the loss is small.
        ("e2e4", "e2e4", 0.0, True, "Book"),
        ("d2d4", "e2e4", 4.99, True, "Book"),
        # A book move that loses 5% or more is judged like any other move.
        ("d2d4", "e2e4", BOOK_MAX_LOSS, True, "Inaccuracy"),
        ("d2d4", "e2e4", 15.0, True, "Mistake"),
        # A negative loss is clamped to zero.
        ("d2d4", "e2e4", -3.0, False, "Best"),
    ],
)
def test_classify_move_thresholds(played, best, loss, is_book, expected):
    assert (
        classify_move(played_uci=played, best_uci=best, loss_win_pct=loss, is_book=is_book)
        == expected
    )


# ---------------------------------------------------------------------------
# Phase, book and PV formatting
# ---------------------------------------------------------------------------
def test_classify_phase():
    board = chess.Board()
    assert classify_phase(board) == "opening"

    for san in ("e4", "e5", "Nf3", "Nc6"):
        board.push_san(san)
    assert classify_phase(board) == "opening"

    middlegame = chess.Board("rnbq1rk1/ppp2ppp/3bpn2/3p4/3P4/2NBPN2/PPP2PPP/R1BQ1RK1 w - - 0 12")
    assert classify_phase(middlegame) == "middlegame"

    endgame = chess.Board("8/5pp1/4k3/8/8/4K3/4P3/8 w - - 0 40")
    assert classify_phase(endgame) == "endgame"

    # Low material wins over the move number: this is an endgame on move 8.
    early_endgame = chess.Board("4k3/pppppppp/8/8/8/8/PPPPPPPP/4K3 w - - 0 8")
    assert classify_phase(early_endgame) == "endgame"


def test_opening_book_detects_mainlines_only():
    start = chess.Board()
    assert is_book_move(start, start.parse_san("e4")) is True
    assert is_book_move(start, start.parse_san("a3")) is False

    board = chess.Board()
    for san in ("e4", "e5", "Nf3", "Nc6"):
        board.push_san(san)
    assert is_book_move(board, board.parse_san("Bb5")) is True  # Ruy Lopez
    assert is_book_move(board, board.parse_san("Bc4")) is True  # Italian
    assert is_book_move(board, board.parse_san("a3")) is False

    # The black knight jump from the sample trap is not part of the curated book.
    board.push_san("Bc4")
    assert is_book_move(board, board.parse_san("Nd4")) is False


def test_normalize_lines_white_and_black_perspectives():
    board = chess.Board()
    lines = [
        EngineLine(1, "cp", 30, ["e2e4", "e7e5", "g1f3"]),
        EngineLine(2, "cp", 20, ["d2d4", "d7d5"]),
        EngineLine(3, "cp", 10, ["g1f3", "g8f6"]),
    ]
    result = normalize_lines(lines, board, multipv=3)
    assert [line["rank"] for line in result] == [1, 2, 3]
    assert result[0]["eval"] == {"type": "cp", "value": 30}
    assert result[0]["win_white"] == pytest.approx(cp_to_win_pct(30), abs=0.01)
    assert result[0]["pv_uci"] == ["e2e4", "e7e5", "g1f3"]
    assert result[0]["pv_san"] == ["e4", "e5", "Nf3"]
    assert result[0]["pv_text"] == "1. e4 e5 2. Nf3"

    board.push_san("e4")
    black_lines = [EngineLine(1, "cp", 20, ["e7e5", "g1f3"])]
    black_result = normalize_lines(black_lines, board, multipv=3)
    # UCI cp +20 with Black to move means White is -20.
    assert black_result[0]["eval"] == {"type": "cp", "value": -20}
    assert black_result[0]["win_white"] == pytest.approx(cp_to_win_pct(-20), abs=0.01)
    assert black_result[0]["pv_text"] == "1... e5 2. Nf3"


def test_normalize_lines_stops_at_illegal_pv_move_and_respects_multipv():
    board = chess.Board()
    lines = [
        EngineLine(1, "cp", 30, ["e2e4", "e7e5", "e2e4"]),  # third move is illegal
        EngineLine(2, "cp", 20, ["d2d4"]),
        EngineLine(3, "cp", 10, ["g1f3"]),
        EngineLine(4, "cp", 5, ["c2c4"]),
    ]
    result = normalize_lines(lines, board, multipv=3)
    assert len(result) == 3
    assert result[0]["pv_uci"] == ["e2e4", "e7e5"]


# ---------------------------------------------------------------------------
# Full build_move_analysis math (synthetic engine lines, no Stockfish needed)
# ---------------------------------------------------------------------------
def _lines(*items):
    return [EngineLine(rank, "cp", score, pv) for rank, score, pv in items]


PRE = [
    (1, 30, ["e2e4", "e7e5", "g1f3"]),
    (2, 20, ["d2d4", "d7d5"]),
    (3, 10, ["g1f3", "g8f6"]),
]


def test_best_move_has_zero_loss_and_keeps_eval():
    board = chess.Board()
    move = board.parse_san("e4")
    post = _lines((1, -30, ["e7e5", "g1f3"]))
    analysis = build_move_analysis(
        board, move, _lines(*PRE), post, multipv=3, user_color="white", is_book=False
    )
    assert analysis["classification"] == "Best"
    assert analysis["loss_win_pct"] == 0.0
    assert analysis["win_before"] == pytest.approx(analysis["win_after"])
    assert analysis["win_before"] == pytest.approx(cp_to_win_pct(30), abs=0.01)
    assert analysis["eval_before"] == {"type": "cp", "value": 30}
    assert analysis["eval_after"] == {"type": "cp", "value": 30}
    assert analysis["eval_delta_cp"] == 0
    assert analysis["best_move"] == {"uci": "e2e4", "san": "e4"}
    assert analysis["refutation"]["uci"] == "e7e5"
    assert analysis["refutation"]["san"] == "e5"
    assert analysis["refutation"]["text"] == "1... e5 2. Nf3"
    assert analysis["pv"]["pv_text"] == "1. e4 e5 2. Nf3"
    assert analysis["ply"] == 1 and analysis["move_number"] == 1
    assert analysis["phase"] == "opening"
    assert [line["rank"] for line in analysis["alternatives"]] == [1, 2, 3]
    assert analysis["alternatives"][1]["win_user"] == pytest.approx(
        cp_to_win_pct(20), abs=0.01
    )


def test_mistake_loss_and_eval_delta_are_computed_from_white_pov_lines():
    board = chess.Board()
    move = board.parse_san("a3")
    post = _lines((1, 150, ["e7e5", "d2d4"]))  # Black to move, so White is -150
    analysis = build_move_analysis(
        board, move, _lines(*PRE), post, multipv=3, user_color="white", is_book=False
    )
    expected_before = cp_to_win_pct(30)
    expected_after = cp_to_win_pct(-150)
    assert analysis["win_before"] == pytest.approx(expected_before, abs=0.01)
    assert analysis["win_after"] == pytest.approx(expected_after, abs=0.01)
    assert analysis["loss_win_pct"] == pytest.approx(expected_before - expected_after, abs=0.02)
    assert 10.0 < analysis["loss_win_pct"] < 20.0
    assert analysis["classification"] == "Mistake"
    assert analysis["best_move"] == {"uci": "e2e4", "san": "e4"}
    assert analysis["eval_before"] == {"type": "cp", "value": 30}
    assert analysis["eval_after"] == {"type": "cp", "value": -150}
    assert analysis["eval_delta_cp"] == -180
    assert analysis["best_eval_cp"] == 30
    assert analysis["after_eval_cp_white"] == -150
    assert analysis["refutation"]["san"] == "e5"
    assert analysis["refutation"]["text"] == "1... e5 2. d4"


def test_black_user_perspective_is_flipped():
    board = chess.Board()
    board.push_san("e4")  # after 1.e4 it is Black's turn
    move = board.parse_san("a6")  # a7a6, black's move
    pre = _lines((1, 20, ["g8f6", "d2d4", "d7d5"]), (2, 5, ["g1f3", "b8c6"]))
    # After 1...a6 it is White's turn; UCI cp +120 means White is better.
    post = _lines((1, 120, ["d2d4", "d7d5", "c2c4"]))
    analysis = build_move_analysis(
        board, move, pre, post, multipv=3, user_color="black", is_book=False
    )
    expected_before = win_pct_for_user(cp_to_win_pct(-20), "black")
    expected_after = win_pct_for_user(cp_to_win_pct(120), "black")
    assert analysis["win_before"] == pytest.approx(expected_before, abs=0.01)
    assert analysis["win_after"] == pytest.approx(expected_after, abs=0.01)
    assert analysis["loss_win_pct"] == pytest.approx(expected_before - expected_after, abs=0.02)
    assert analysis["classification"] == "Mistake"
    # Best line for Black was UCI +20, so White POV before is -20 and after is +120.
    assert analysis["eval_before"] == {"type": "cp", "value": -20}
    assert analysis["eval_after"] == {"type": "cp", "value": 120}
    # From Black's point of view the evaluation got 140 cp worse.
    assert analysis["eval_delta_cp"] == -140
    assert analysis["best_move"] == {"uci": "g8f6", "san": "Nf6"}
    assert analysis["refutation"]["san"] == "d4"
    assert analysis["pv"]["pv_text"] == "1... Nf6 2. d4 d5"
    assert analysis["move_number"] == 1 and analysis["ply"] == 2


def test_book_label_wins_when_move_is_theory_and_loss_is_small():
    board = chess.Board()
    move = board.parse_san("e4")
    post = _lines((1, -25, ["e7e5", "g1f3", "b8c6"]))
    analysis = build_move_analysis(
        board, move, _lines(*PRE), post, multipv=3, user_color="white", is_book=True
    )
    assert analysis["is_book"] is True
    assert analysis["classification"] == "Book"


def test_checkmate_after_move_needs_no_post_engine_lines():
    board = chess.Board()
    for san in ("f3", "e5", "g4"):
        board.push_san(san)
    move = board.parse_san("Qh4#")
    analysis = build_move_analysis(
        board,
        move,
        [EngineLine(1, "mate", 1, ["d8h4"])],
        [],  # terminal position: there is no answer to search
        multipv=3,
        user_color="black",
        is_book=False,
    )
    assert analysis["classification"] == "Best"
    assert analysis["refutation"] is None
    assert analysis["eval_after"] == {"type": "mate", "value": -1}  # Black mates
    assert analysis["win_after"] == 100.0
    assert analysis["loss_win_pct"] == 0.0
    assert analysis["eval_delta_cp"] == 0


def test_illegal_move_is_rejected_by_build_move_analysis():
    board = chess.Board()
    illegal = chess.Move.from_uci("e2e5")
    with pytest.raises(ValueError):
        build_move_analysis(
            board, illegal, _lines(*PRE), [], multipv=3, user_color="white", is_book=False
        )
