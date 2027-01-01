"""API smoke tests for import, detail, legal moves and patterns."""
import chess
from fastapi.testclient import TestClient

from app.main import app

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


def test_home_engine_import_detail_and_legal_endpoints(temp_db):
    with TestClient(app) as client:
        home = client.get("/")
        assert home.status_code == 200
        assert "Chess Coach" in home.text

        engine = client.get("/api/engine")
        assert engine.status_code == 200
        engine_data = engine.json()
        assert "available" in engine_data and "install_commands" in engine_data
        assert "is_fallback" in engine_data

        response = client.post(
            "/api/games/import",
            json={"platform": "pgn", "pgn": TRAP_PGN, "user_color": "white"},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["count"] == 1
        assert payload["created"] == 1
        assert payload["existing"] == 0
        imported = payload["games"][0]
        game_id = imported["id"]
        assert imported["status"] == "pending"
        assert imported["white"] == "You" and imported["black"] == "Opponent"
        assert imported["user_color"] == "white"

        # Importing the same game again reuses the stored row.
        again = client.post(
            "/api/games/import",
            json={"platform": "pgn", "pgn": TRAP_PGN, "user_color": "white"},
        )
        assert again.status_code == 200
        assert again.json()["created"] == 0
        assert again.json()["existing"] == 1
        assert again.json()["games"][0]["id"] == game_id

        listing = client.get("/api/games")
        assert listing.status_code == 200
        assert [g["id"] for g in listing.json()["games"]] == [game_id]

        detail = client.get(f"/api/games/{game_id}")
        assert detail.status_code == 200
        detail_data = detail.json()
        assert detail_data["game"]["status"] == "pending"
        assert detail_data["user_color"] == "white"
        assert detail_data["analyses"] == []
        assert len(detail_data["move_list"]) == 14
        assert detail_data["move_list"][0]["san"] == "e4"
        assert detail_data["move_list"][0]["is_user"] is True
        assert detail_data["move_list"][-1]["san"] == "Nf3#"
        assert detail_data["move_list"][-1]["is_user"] is False

        legal = client.get("/api/legal", params={"fen": chess.STARTING_FEN})
        assert legal.status_code == 200
        legal_data = legal.json()
        assert legal_data["turn"] == "white"
        assert len(legal_data["moves"]) == 20
        assert any(m["uci"] == "e2e4" and m["san"] == "e4" for m in legal_data["moves"])

        patterns = client.get("/api/weaknesses")
        assert patterns.status_code == 200
        patterns_data = patterns.json()
        assert patterns_data["games_analyzed"] == 0
        assert patterns_data["flagged_total"] == 0
        assert patterns_data["categories"] == []
        assert patterns_data["recent"] == []


def test_api_validation_errors_are_readable(temp_db):
    with TestClient(app) as client:
        empty = client.post("/api/games/import", json={"platform": "pgn", "pgn": "  "})
        assert empty.status_code == 400
        assert "Paste a PGN" in empty.json()["detail"]

        garbage = client.post("/api/games/import", json={"platform": "pgn", "pgn": "not a game"})
        assert garbage.status_code == 400
        assert garbage.json()["detail"]

        missing = client.post("/api/games/import", json={"platform": "lichess", "username": ""})
        assert missing.status_code == 400
        assert "username" in missing.json()["detail"].lower()

        no_user = client.post(
            "/api/games/import",
            json={"platform": "pgn", "pgn": TRAP_PGN, "user_color": "auto", "username": "Nobody"},
        )
        assert no_user.status_code == 400
        assert "not White or Black" in no_user.json()["detail"]

        assert client.get("/api/games/99999").status_code == 404
        assert client.post("/api/games/99999/analyze", json={"depth": 8}).status_code == 404
        bad_depth = client.post("/api/games/99999/analyze", json={"depth": 99})
        assert bad_depth.status_code == 422
        assert client.post("/api/sandbox", json={"game_id": 1, "ply": 1, "move_uci": "e2e4"}).status_code == 404
        assert client.get("/api/legal", params={"fen": "not-a-valid-fen"}).status_code == 400
