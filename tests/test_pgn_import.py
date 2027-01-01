"""Tests for PGN parsing and import validation."""
import pytest

from app.importers import GameImportError, external_id_from_site, parse_pgn_games

TRAP_PGN = """[Event "Club Rapid"]
[Site "Local"]
[Date "2026.11.08"]
[Round "3"]
[White "You"]
[Black "Opponent"]
[Result "0-1"]
[WhiteElo "1420"]
[BlackElo "1495"]
[ECO "C20"]
[Opening "King's Pawn Game"]

1. e4 e5 2. Nf3 Nc6 3. Bc4 Nd4 4. Nxe5 Qg5 5. Nxf7 Qxg2 6. Rf1 Qxe4+ 7. Be2 Nf3# 0-1
"""

SCHOLARS_PGN = """[Event "Miniature"]
[Site "https://lichess.org/abcd1234"]
[Date "2026.10.01"]
[White "Viktor"]
[Black "Mira"]
[Result "1-0"]
[WhiteElo "1500"]
[BlackElo "1480"]

1. e4 e5 2. Bc4 Nc6 3. Qh5 Nf6 4. Qxf7# 1-0
"""


def test_parse_single_pgn_defaults_to_white():
    games = parse_pgn_games(TRAP_PGN)
    assert len(games) == 1
    game = games[0]
    assert game["user_color"] == "white"
    assert game["white"] == "You" and game["black"] == "Opponent"
    assert game["white_elo"] == "1420" and game["black_elo"] == "1495"
    assert game["result"] == "0-1"
    assert game["event"] == "Club Rapid"
    assert game["eco"] == "C20"
    assert game["opening"] == "King's Pawn Game"
    assert game["plies"] == 14
    assert game["user_moves"] == 7
    assert game["source"] == "pgn"
    assert game["fingerprint"] and len(game["fingerprint"]) == 40
    # Comments and annotations are stripped from the stored canonical PGN.
    assert "??" not in game["pgn"]
    assert "Nf3#" in game["pgn"]


def test_parse_detects_user_color_from_username_case_insensitively():
    games = parse_pgn_games(SCHOLARS_PGN, user_color="auto", user_name="mira")
    game = games[0]
    assert game["user_color"] == "black"
    assert game["user_name"] == "Mira"
    assert game["user_moves"] == 3  # Black made moves 1...e5, 2...Nc6, 3...Nf6
    assert game["plies"] == 7
    assert game["external_id"] == "abcd1234"
    assert game["source"] == "pgn"


def test_parse_detects_white_user_from_username():
    game = parse_pgn_games(SCHOLARS_PGN, user_name="VIKTOR")[0]
    assert game["user_color"] == "white"
    assert game["user_moves"] == 4


def test_explicit_user_color_overrides_name():
    game = parse_pgn_games(TRAP_PGN, user_color="black", user_name="Whoever")[0]
    assert game["user_color"] == "black"
    assert game["user_name"] == "Opponent"
    assert game["user_moves"] == 7
    assert game["plies"] == 14


def test_username_missing_from_pgn_raises():
    with pytest.raises(GameImportError, match="not White or Black"):
        parse_pgn_games(SCHOLARS_PGN, user_name="Nobody")


def test_multiple_games_are_parsed_and_max_games_is_respected():
    two_games = TRAP_PGN + "\n\n" + SCHOLARS_PGN
    games = parse_pgn_games(two_games, user_color="white", max_games=5)
    assert len(games) == 2
    assert games[0]["white"] == "You"
    assert games[1]["black"] == "Mira"
    assert games[0]["fingerprint"] != games[1]["fingerprint"]

    only_one = parse_pgn_games(two_games, user_color="white", max_games=1)
    assert len(only_one) == 1
    assert only_one[0]["white"] == "You"


def test_fingerprint_is_stable_for_the_same_game_with_different_whitespace():
    first = parse_pgn_games(TRAP_PGN)[0]
    second = parse_pgn_games("\n\n" + TRAP_PGN.replace(" 1. e4", "\n\n1. e4") + "\n\n")[0]
    assert first["fingerprint"] == second["fingerprint"]


@pytest.mark.parametrize("bad_text", ["", "   \n  "])
def test_empty_pgn_raises(bad_text):
    with pytest.raises(GameImportError, match="Paste a PGN"):
        parse_pgn_games(bad_text)


def test_header_only_pgn_raises():
    header_only = '[Event "Empty"]\n[White "A"]\n[Black "B"]\n[Result "*"]\n\n*'
    with pytest.raises(GameImportError, match="no moves"):
        parse_pgn_games(header_only)


def test_random_text_raises():
    with pytest.raises(GameImportError):
        parse_pgn_games("this is certainly not a chess game")


def test_illegal_move_in_pgn_raises():
    illegal = """[Event "Broken"]
[White "A"]
[Black "B"]
[Result "*"]

1. e4 e5 2. Kxe5 *
"""
    with pytest.raises(GameImportError, match="Invalid PGN"):
        parse_pgn_games(illegal)


def test_custom_start_fen_is_rejected_with_a_clear_message():
    custom = """[Event "Endgame study"]
[SetUp "1"]
[FEN "8/8/4k3/8/8/4K3/4P3/8 w - - 0 1"]
[Result "*"]

1. Kd4 Kd6 *
"""
    with pytest.raises(GameImportError, match="custom FEN"):
        parse_pgn_games(custom)


def test_invalid_user_color_raises():
    with pytest.raises(GameImportError, match="user_color"):
        parse_pgn_games(TRAP_PGN, user_color="green")


def test_external_id_from_site():
    assert external_id_from_site("https://lichess.org/abcd1234") == "abcd1234"
    assert external_id_from_site("https://www.chess.com/game/live/123456/") == "123456"
    assert external_id_from_site(None) is None
    assert external_id_from_site("  ") is None
