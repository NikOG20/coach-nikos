"""Import games from PGN text, Lichess or Chess.com public APIs."""
from __future__ import annotations

import hashlib
import io
import re
from typing import Any

import chess
import chess.pgn
import httpx

USER_AGENT = "ChessCoach/1.0 (local study app)"
USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{2,50}$")
MAX_PGN_CHARS = 2_000_000


class GameImportError(ValueError):
    """A user-facing problem with an import request."""


def _clean_username(username: str | None) -> str:
    name = (username or "").strip()
    if not name:
        raise GameImportError("Enter a username first.")
    if not USERNAME_RE.match(name):
        raise GameImportError("Usernames can contain letters, numbers, '_' and '-' only.")
    return name


def _canonical_pgn(game: chess.pgn.Game) -> str:
    exporter = chess.pgn.StringExporter(
        headers=True, variations=False, comments=False, columns=80
    )
    return game.accept(exporter).strip()


def _resolve_user_color(
    game: chess.pgn.Game, user_color: str | None, user_name: str | None
) -> tuple[str, str]:
    side = (user_color or "auto").strip().lower()
    white = game.headers.get("White", "?")
    black = game.headers.get("Black", "?")
    if side in ("white", "black"):
        return side, white if side == "white" else black
    if side != "auto":
        raise GameImportError("user_color must be 'white', 'black' or 'auto'.")
    if user_name:
        wanted = user_name.strip().casefold()
        if white.strip().casefold() == wanted:
            return "white", white
        if black.strip().casefold() == wanted:
            return "black", black
        raise GameImportError(
            f'Username "{user_name}" is not White or Black in this PGN.'
        )
    # A plain PGN has no owner information; the UI defaults to White.
    return "white", white


def external_id_from_site(site: str | None) -> str | None:
    if not site:
        return None
    cleaned = site.strip().rstrip("/")
    if not cleaned:
        return None
    last = cleaned.rsplit("/", 1)[-1]
    return last or None


def parse_pgn_games(
    pgn_text: str,
    *,
    user_color: str = "auto",
    user_name: str | None = None,
    max_games: int = 10,
    source: str = "pgn",
) -> list[dict[str, Any]]:
    """Parse one or more PGN games into storage-ready dictionaries.

    Raises GameImportError with a readable message for empty, malformed or
    mismatched input.
    """
    text = (pgn_text or "").strip()
    if not text:
        raise GameImportError("Paste a PGN first.")
    if len(text) > MAX_PGN_CHARS:
        raise GameImportError("That PGN is too large (limit: 2,000,000 characters).")
    if max_games < 1:
        raise GameImportError("max_games must be at least 1.")

    stream = io.StringIO(text)
    parsed: list[dict[str, Any]] = []
    saw_game = False
    while len(parsed) < max_games:
        position = stream.tell()
        try:
            game = chess.pgn.read_game(stream)
        except Exception as exc:  # python-chess can raise on severely broken input
            raise GameImportError(f"Could not read that PGN: {exc}") from exc
        if game is None:
            break
        if stream.tell() == position:
            break
        saw_game = True
        if game.errors:
            first = game.errors[0]
            raise GameImportError(f"Invalid PGN: {first}")
        if game.headers.get("SetUp") == "1" or game.headers.get("FEN"):
            raise GameImportError(
                "PGNs that start from a custom FEN are not supported. Import games that start from the standard position."
            )
        try:
            moves = list(game.mainline_moves())
        except Exception as exc:
            raise GameImportError(f"Invalid PGN move: {exc}") from exc
        if not moves:
            # Skip a header-only game, but keep reading in case more follow.
            continue
        color, owner = _resolve_user_color(game, user_color, user_name)
        user_moves = sum(
            1 for idx in range(len(moves)) if (idx % 2 == 0) == (color == "white")
        )
        canonical = _canonical_pgn(game)
        headers = game.headers
        parsed.append(
            {
                "source": source,
                "external_id": external_id_from_site(headers.get("Site")),
                "white": headers.get("White", "?"),
                "black": headers.get("Black", "?"),
                "white_elo": headers.get("WhiteElo"),
                "black_elo": headers.get("BlackElo"),
                "result": headers.get("Result", "*") or "*",
                "event": headers.get("Event"),
                "site": headers.get("Site"),
                "date": headers.get("UTCDate") or headers.get("Date"),
                "opening": headers.get("Opening"),
                "eco": headers.get("ECO"),
                "pgn": canonical,
                "fingerprint": hashlib.sha1(canonical.encode("utf-8")).hexdigest(),
                "user_color": color,
                "user_name": owner if owner != "?" else user_name,
                "user_moves": user_moves,
                "plies": len(moves),
            }
        )

    if not parsed:
        if saw_game:
            raise GameImportError("That PGN has headers but no moves.")
        raise GameImportError("No valid chess games were found in that PGN.")
    return parsed


def fetch_lichess_games(username: str, max_games: int = 5) -> str:
    """Download recent public Lichess games as PGN text."""
    name = _clean_username(username)
    url = f"https://lichess.org/api/games/user/{name}"
    params = {
        "max": max(1, min(int(max_games), 20)),
        "pgnInJson": "false",
        "clocks": "false",
        "evals": "false",
        "opening": "true",
    }
    headers = {"User-Agent": USER_AGENT, "Accept": "application/x-chess-pgn"}
    try:
        with httpx.Client(timeout=30.0, follow_redirects=True, headers=headers) as client:
            response = client.get(url, params=params)
    except httpx.TimeoutException as exc:
        raise GameImportError("Lichess took too long to respond. Try again.") from exc
    except httpx.HTTPError as exc:
        raise GameImportError("Could not reach Lichess. Check your connection.") from exc
    if response.status_code == 404:
        raise GameImportError(f'Lichess user "{name}" was not found.')
    if response.status_code == 429:
        raise GameImportError("Lichess is rate-limiting requests. Wait a minute and try again.")
    if response.status_code >= 400:
        raise GameImportError(f"Lichess returned an error (HTTP {response.status_code}).")
    text = response.text.strip()
    if not text:
        raise GameImportError(f'Lichess user "{name}" has no public games to import.')
    return text


def fetch_chesscom_games(username: str, max_games: int = 5) -> str:
    """Download recent public Chess.com games as PGN text."""
    name = _clean_username(username)
    wanted = max(1, min(int(max_games), 20))
    base = "https://api.chess.com/pub/player"
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    try:
        with httpx.Client(timeout=30.0, follow_redirects=True, headers=headers) as client:
            archives_resp = client.get(f"{base}/{name}/games/archives")
            if archives_resp.status_code == 404:
                raise GameImportError(f'Chess.com user "{name}" was not found.')
            if archives_resp.status_code == 429:
                raise GameImportError("Chess.com is rate-limiting requests. Wait a minute and try again.")
            if archives_resp.status_code >= 400:
                raise GameImportError(
                    f"Chess.com returned an error (HTTP {archives_resp.status_code})."
                )
            archives = archives_resp.json().get("archives", [])
            if not archives:
                raise GameImportError(f'Chess.com user "{name}" has no public games to import.')
            collected: list[str] = []
            for archive_url in reversed(archives):
                if len(collected) >= wanted:
                    break
                resp = client.get(archive_url)
                if resp.status_code >= 400:
                    continue
                games = resp.json().get("games", [])
                for game in reversed(games):
                    pgn = (game.get("pgn") or "").strip()
                    if not pgn:
                        continue
                    white = (game.get("white", {}).get("username") or "").casefold()
                    black = (game.get("black", {}).get("username") or "").casefold()
                    if name.casefold() not in (white, black):
                        continue
                    collected.append(pgn)
                    if len(collected) >= wanted:
                        break
    except GameImportError:
        raise
    except httpx.TimeoutException as exc:
        raise GameImportError("Chess.com took too long to respond. Try again.") from exc
    except httpx.HTTPError as exc:
        raise GameImportError("Could not reach Chess.com. Check your connection.") from exc
    except ValueError as exc:
        raise GameImportError("Chess.com returned an unexpected response.") from exc
    if not collected:
        raise GameImportError(f'Chess.com user "{name}" has no public standard games to import.')
    return "\n\n".join(collected)
