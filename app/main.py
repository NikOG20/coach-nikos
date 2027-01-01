"""FastAPI application: API routes and static browser UI."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import chess
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .analysis import (
    AnalysisInProgressError,
    SandboxError,
    queue_analysis,
    run_sandbox,
)
from .db import GameNotFoundError, get_game_detail, get_game_summary, init_db, insert_game, list_games
from .engine import EngineError, get_engine_status
from .importers import (
    GameImportError,
    fetch_chesscom_games,
    fetch_lichess_games,
    parse_pgn_games,
)
from .weaknesses import get_weakness_summary

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="Chess Coach", version="1.0.0", lifespan=lifespan)


@app.middleware("http")
async def no_cache_for_app_files(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


class ImportRequest(BaseModel):
    platform: Literal["pgn", "lichess", "chesscom"] = "pgn"
    pgn: str | None = None
    username: str | None = None
    user_color: Literal["white", "black", "auto"] = "auto"
    max_games: int = Field(default=10, ge=1, le=20)


class AnalyzeRequest(BaseModel):
    depth: int = Field(default=12, ge=6, le=24)
    multi_pv: int = Field(default=3, ge=1, le=5)


class SandboxRequest(BaseModel):
    game_id: int
    ply: int = Field(ge=1)
    move_uci: str = Field(min_length=4, max_length=5)
    depth: int | None = Field(default=None, ge=6, le=24)


@app.get("/api/engine")
def api_engine() -> dict:
    return get_engine_status()


@app.get("/api/games")
def api_games() -> dict:
    return {"games": list_games()}


@app.get("/api/games/{game_id}")
def api_game_detail(game_id: int) -> dict:
    try:
        return get_game_detail(game_id)
    except GameNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/games/{game_id}/status")
def api_game_status(game_id: int) -> dict:
    try:
        return {"game": get_game_summary(game_id)}
    except GameNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/games/import")
def api_import_games(request: ImportRequest) -> dict:
    platform = request.platform
    try:
        if platform == "pgn":
            if not request.pgn or not request.pgn.strip():
                raise GameImportError("Paste a PGN first.")
            parsed = parse_pgn_games(
                request.pgn,
                user_color=request.user_color,
                user_name=request.username,
                max_games=request.max_games,
                source="pgn",
            )
        elif platform == "lichess":
            if not request.username:
                raise GameImportError("Enter a Lichess username.")
            text = fetch_lichess_games(request.username, request.max_games)
            parsed = parse_pgn_games(
                text,
                user_color=request.user_color,
                user_name=request.username.strip(),
                max_games=request.max_games,
                source="lichess",
            )
        else:
            if not request.username:
                raise GameImportError("Enter a Chess.com username.")
            text = fetch_chesscom_games(request.username, request.max_games)
            parsed = parse_pgn_games(
                text,
                user_color=request.user_color,
                user_name=request.username.strip(),
                max_games=request.max_games,
                source="chesscom",
            )
    except GameImportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    imported_games: list[dict] = []
    created = 0
    for item in parsed:
        game_id, was_created = insert_game(item)
        if was_created:
            created += 1
        imported_games.append(get_game_summary(game_id))
    return {
        "games": imported_games,
        "count": len(imported_games),
        "created": created,
        "existing": len(imported_games) - created,
    }


@app.post("/api/games/{game_id}/analyze")
def api_analyze_game(game_id: int, request: AnalyzeRequest) -> dict:
    try:
        game = queue_analysis(game_id, depth=request.depth, multi_pv=request.multi_pv)
    except GameNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AnalysisInProgressError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"game": game}


@app.post("/api/sandbox")
def api_sandbox(request: SandboxRequest) -> dict:
    try:
        return run_sandbox(
            request.game_id, request.ply, request.move_uci, depth=request.depth
        )
    except GameNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SandboxError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except EngineError as exc:
        raise HTTPException(status_code=503, detail=f"Engine error: {exc}") from exc


@app.get("/api/legal")
def api_legal(fen: str = Query(min_length=10, max_length=200)) -> dict:
    try:
        board = chess.Board(fen)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid FEN.") from exc
    moves = []
    for move in sorted(board.legal_moves, key=lambda m: m.uci()):
        moves.append(
            {
                "uci": move.uci(),
                "san": board.san(move),
                "from": chess.square_name(move.from_square),
                "to": chess.square_name(move.to_square),
                "promotion": move.promotion,
            }
        )
    return {"fen": board.fen(), "turn": "white" if board.turn == chess.WHITE else "black", "moves": moves}


@app.get("/api/weaknesses")
def api_weaknesses() -> dict:
    return get_weakness_summary()


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error on %s", request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Unexpected server error."})


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")
