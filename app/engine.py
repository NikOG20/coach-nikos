"""Chess engine adapters.

Stockfish is the source of truth for evaluations. It is spoken to over UCI.
When Stockfish is not installed the app still works, but uses a clearly
labelled one-ply material fallback instead of pretending to be an engine.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import chess

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FALLBACK_NAME = "Material fallback (not Stockfish)"
MATE_CP = 10000
PIECE_VALUES = {
    chess.PAWN: 100,
    chess.KNIGHT: 320,
    chess.BISHOP: 330,
    chess.ROOK: 500,
    chess.QUEEN: 900,
    chess.KING: 0,
}


class EngineError(RuntimeError):
    """Stockfish could not be started or stopped answering."""


@dataclass
class EngineLine:
    """One multi-PV line. score_* is relative to the side to move (UCI convention)."""

    multipv: int
    score_type: str  # "cp" or "mate"
    score_value: int
    pv: list[str] = field(default_factory=list)


def _candidate_paths() -> Iterable[Path]:
    env_path = os.environ.get("STOCKFISH_PATH", "").strip()
    if env_path:
        yield Path(env_path).expanduser()
    for name in ("stockfish", "stockfish.exe"):
        found = shutil.which(name)
        if found:
            yield Path(found)
    engine_dir = PROJECT_ROOT / "engine"
    for name in (
        "stockfish",
        "stockfish.exe",
        "stockfish-ubuntu-x86-64-avx2",
        "stockfish-ubuntu-x86-64",
        "stockfish-macos-m1-apple-silicon",
    ):
        yield engine_dir / name
    for pattern in ("stockfish*", "*/stockfish", "*/*/stockfish", "*/*/stockfish.exe"):
        yield from engine_dir.glob(pattern)
    for fixed in (
        "/usr/games/stockfish",
        "/usr/bin/stockfish",
        "/usr/local/bin/stockfish",
        "/opt/homebrew/bin/stockfish",
        "/opt/local/bin/stockfish",
    ):
        yield Path(fixed)


def find_stockfish() -> Path | None:
    """Return the first usable Stockfish binary, or None."""
    seen: set[Path] = set()
    for candidate in _candidate_paths():
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.is_file() and os.access(resolved, os.X_OK):
            if resolved.name.lower().startswith("stockfish"):
                return resolved
            # A custom STOCKFISH_PATH may use any file name.
            if os.environ.get("STOCKFISH_PATH") and candidate == Path(
                os.environ["STOCKFISH_PATH"]
            ).expanduser():
                return resolved
    return None


class StockfishEngine:
    """Synchronous UCI client for one Stockfish process."""

    is_fallback = False

    def __init__(self, path: str | Path, *, threads: int = 1, hash_mb: int = 64):
        self.path = str(Path(path).resolve())
        self.threads = threads
        self.hash_mb = hash_mb
        self.name = "Stockfish"
        self._proc: subprocess.Popen[str] | None = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> "StockfishEngine":
        if self._proc is not None and self._proc.poll() is None:
            return self
        try:
            self._proc = subprocess.Popen(
                [self.path],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                cwd=str(Path(self.path).parent) or None,
            )
        except OSError as exc:
            raise EngineError(f"Could not start Stockfish at {self.path}: {exc}") from exc

        self._send("uci")
        while True:
            line = self._readline()
            if line.startswith("id name "):
                self.name = line[len("id name ") :].strip() or "Stockfish"
            elif line == "uciok":
                break
            elif line.startswith("id author "):
                continue
        self._send(f"setoption name Threads value {int(self.threads)}")
        self._send(f"setoption name Hash value {int(self.hash_mb)}")
        self._send("isready")
        while self._readline() != "readyok":
            pass
        return self

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin:
                proc.stdin.write("quit\n")
                proc.stdin.flush()
                proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        finally:
            for stream in (proc.stdin, proc.stdout):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass

    def __enter__(self) -> "StockfishEngine":
        return self.start()

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- UCI I/O -----------------------------------------------------------
    def _send(self, command: str) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise EngineError("Stockfish is not running.")
        try:
            proc.stdin.write(command + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise EngineError("Stockfish closed its input unexpectedly.") from exc

    def _readline(self) -> str:
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise EngineError("Stockfish is not running.")
        line = proc.stdout.readline()
        if line == "":
            code = proc.poll()
            raise EngineError(
                f"Stockfish stopped unexpectedly (exit code {code}). "
                "Check STOCKFISH_PATH and that the binary can run on this machine."
            )
        return line.strip()

    def analyse(self, fen: str, depth: int, multipv: int = 3) -> list[EngineLine]:
        """Return up to `multipv` lines for a position, best line first."""
        self.start()
        depth = max(1, int(depth))
        multipv = max(1, int(multipv))
        self._send(f"setoption name MultiPV value {multipv}")
        self._send(f"position fen {fen}")
        self._send(f"go depth {depth}")

        best_by_rank: dict[int, EngineLine] = {}
        while True:
            line = self._readline()
            if line.startswith("bestmove"):
                break
            if not (line.startswith("info ") and " score " in line and " pv " in line):
                continue
            # Bounds are provisional scores; wait for an exact score.
            if " lowerbound" in line or " upperbound" in line:
                continue
            parsed = _parse_info_line(line)
            if parsed is not None:
                best_by_rank[parsed.multipv] = parsed

        if not best_by_rank:
            raise EngineError("Stockfish returned no analysis for this position.")
        lines = [best_by_rank[key] for key in sorted(best_by_rank)]
        return lines[:multipv]


def _parse_info_line(line: str) -> EngineLine | None:
    tokens = line.split()
    try:
        score_index = tokens.index("score")
        pv_index = tokens.index("pv")
        score_type = tokens[score_index + 1]
        score_value = int(tokens[score_index + 2])
        multipv = int(tokens[tokens.index("multipv") + 1]) if "multipv" in tokens else 1
    except (ValueError, IndexError):
        return None
    pv = tokens[pv_index + 1 :]
    if score_type not in ("cp", "mate") or not pv:
        return None
    return EngineLine(multipv=multipv, score_type=score_type, score_value=score_value, pv=pv)


class HeuristicEngine:
    """Transparent fallback when Stockfish is missing.

    It looks one ply ahead and scores material plus a small centre/activity
    bonus. It is NOT a chess engine and the UI labels it as a fallback.
    """

    is_fallback = True
    name = FALLBACK_NAME

    def close(self) -> None:
        pass

    def __enter__(self) -> "HeuristicEngine":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def analyse(self, fen: str, depth: int = 1, multipv: int = 3) -> list[EngineLine]:
        del depth  # The fallback always looks one ply ahead.
        board = chess.Board(fen)
        scored: list[tuple[int, str]] = []
        for move in board.legal_moves:
            scored.append((_fallback_move_score(board, move), move.uci()))
        if not scored:
            return []
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [
            EngineLine(multipv=index, score_type="cp", score_value=score, pv=[uci])
            for index, (score, uci) in enumerate(scored[: max(1, int(multipv))], start=1)
        ]


def _fallback_move_score(board: chess.Board, move: chess.Move) -> int:
    after = board.copy(stack=False)
    after.push(move)
    if after.is_checkmate():
        return MATE_CP - 10
    if after.is_stalemate() or after.is_insufficient_material():
        return 0
    white_eval = _static_material_white(after)
    return white_eval if board.turn == chess.WHITE else -white_eval


def _static_material_white(board: chess.Board) -> int:
    score = 0
    for square, piece in board.piece_map().items():
        value = PIECE_VALUES[piece.piece_type]
        score += value if piece.color == chess.WHITE else -value
        if piece.piece_type in (chess.KNIGHT, chess.BISHOP):
            if chess.square_file(square) in (3, 4) and chess.square_rank(square) in (3, 4):
                score += 18 if piece.color == chess.WHITE else -18
        elif piece.piece_type == chess.PAWN:
            rank = chess.square_rank(square)
            advance = rank if piece.color == chess.WHITE else 7 - rank
            score += (advance - 3) * 6 * (1 if piece.color == chess.WHITE else -1)
            if chess.square_file(square) in (3, 4) and advance >= 3:
                score += 15 if piece.color == chess.WHITE else -15
    return int(score)


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


def create_engine(threads: int | None = None, hash_mb: int | None = None) -> StockfishEngine | HeuristicEngine:
    """Use Stockfish when available; otherwise return the labelled fallback.

    STOCKFISH_THREADS and STOCKFISH_HASH_MB override the defaults, which helps
    on small hosts such as Render's free 512 MB instance.
    """
    path = find_stockfish()
    if path is not None:
        if threads is None:
            threads = _env_positive_int("STOCKFISH_THREADS", max(1, min(4, os.cpu_count() or 1)))
        if hash_mb is None:
            hash_mb = _env_positive_int("STOCKFISH_HASH_MB", 128)
        return StockfishEngine(path, threads=threads, hash_mb=hash_mb)
    return HeuristicEngine()


def probe_stockfish(path: Path) -> str | None:
    try:
        with StockfishEngine(path, threads=1, hash_mb=16) as engine:
            return engine.name
    except EngineError:
        return None


def get_engine_status() -> dict:
    """Describe the engine the app will use, for the UI and setup help."""
    path = find_stockfish()
    available = False
    name = FALLBACK_NAME
    version = None
    path_text = None
    if path is not None:
        probed = probe_stockfish(path)
        if probed is not None:
            available = True
            version = probed
            name = probed
            path_text = str(path)
    return {
        "available": available,
        "is_fallback": not available,
        "name": name,
        "version": version,
        "path": path_text,
        "fallback_name": FALLBACK_NAME,
        "install_hint": (
            "Stockfish was not found. The app will use a material-only fallback, "
            "which is not real engine analysis."
            if not available
            else "Stockfish is ready."
        ),
        "install_commands": [
            "Linux: sudo apt install stockfish",
            "macOS: brew install stockfish",
            "Windows: winget install Stockfish",
            "Any OS (downloads into ./engine): python scripts/install_stockfish.py",
            "Or set STOCKFISH_PATH to your Stockfish binary and restart the server.",
        ],
    }
