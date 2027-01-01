# Chess Coach

Chess Coach reviews your chess games with a real engine and explains every move, yours and your opponent's, in plain language.

- Import a game from **PGN text**, a **Lichess username**, or a **Chess.com username**.
- Stockfish checks every position **before and after every move, for both players** (top 3 lines, depth 12 by default). Each position is searched once and reused for the next move.
- For every move you get a label (**Best, Book, Inaccuracy, Mistake, Blunder**) from the mover's point of view, the best move and main line, the best reply, and a grounded coaching note with a one-sentence takeaway.
- The board shows an evaluation bar, green/blue/red arrows, a clickable move list, and a **Try your move** sandbox on every flagged move of yours.
- The **Patterns** view groups your flagged moves into recurring weaknesses and stores them in SQLite. Opponent blunders are classified and explained, but they never count as your weaknesses.

The stack is Python + FastAPI + python-chess + SQLite, with a no-build browser UI (vanilla JS and CSS). Stockfish is spoken to over UCI.

---

## Quick start

Requirements: Python 3.10 or newer. Stockfish is strongly recommended.

```bash
# 1. Install Python dependencies
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 2. Install Stockfish (choose one)
python scripts/install_stockfish.py  # downloads an official build into ./engine
# or: sudo apt install stockfish      # Debian / Ubuntu
# or: brew install stockfish          # macOS
# or: winget install Stockfish        # Windows

# 3. Start the app
uvicorn app.main:app --port 3000
```

Open <http://localhost:3000>.

`python scripts/install_stockfish.py` downloads the current official release for your OS into `engine/stockfish` (or `engine/stockfish.exe`). No admin rights are needed. If GitHub changes asset names before the script is updated, use your package manager or set `STOCKFISH_PATH`.

### If Stockfish is not installed

The app still starts and does not pretend to have an engine:

- The top bar shows an amber **Fallback engine** badge and the import page shows a warning.
- Analysis uses a transparent one-ply material + centre-space heuristic. It is labelled **"Material fallback (not Stockfish)"** everywhere, including the game record and coach footer.
- Click the badge for setup commands. Real coaching needs Stockfish.

The fallback exists so the UI, imports, tests and workflow stay usable on a machine without Stockfish. Treat its move labels as a rough guide only.

---

## Using the app

1. **Import**
   - **Paste PGN**: paste one or more games, choose whether you played White or Black, then press **Import & review**.
   - **Lichess / Chess.com**: enter a public username. The app fetches the latest 3, 5 or 10 public games (internet required) and detects your side from each game.
   - **Load sample game** fills a short trap game with several instructive mistakes.
   - The first imported game starts analysis automatically. Other imported games sit in the library until you open them and press **Analyze game**. Older games that were analysed before every-move analysis existed need one press of **Re-analyze**.
2. **Review**
   - The game list is on the left. Cards show analysis status and a short mistake summary.
   - The board starts on your first flagged move. Click any move in the **Moves** list, or use the **« ‹ › »** buttons / arrow keys, to step through the game.
   - **Best move** view (board before the move): green arrow = Stockfish's top move, blue arrow = the move that was played.
   - **Refutation** view (board after the move): red arrow = the best reply. After your mistake it is the punishment; after your opponent's mistake it is your winning reply; after a good move it is the opponent's best reply.
   - The eval bar is always from White's point of view. White fills from the bottom. The tag shows the evaluation in pawns or mate (`+M3`, `-M2`).
   - The **Coach Explanation** panel shows the move label, your win chance before/after, the three points (best move, played move, reply), a one-sentence takeaway, and the top engine lines. Opponent moves carry an "Opponent move" tag.
3. **Try your move**
   - Your flagged moves have a **Try your move** button.
   - The board returns to the position before your move. Click one of your pieces, then a highlighted square. (Promotion defaults to a queen.)
   - The server checks legality with python-chess, runs Stockfish on the candidate move, and returns a fresh classification, line, refutation and coaching note. Your tries are not added to the stored game or weakness counts.
4. **Patterns**
   - **Patterns** aggregates flagged moves across all finished and partially stored games. It shows the most common theme, games affected, average win chance lost, a focus tip, and the biggest slips. Click a slip to jump straight to it in the review board.
   - Categories: tactical blunders, opening preparation, endgame conversion, endgame defense, king safety, pawn structure, piece development, calculation.

---

## How the analysis works

### Engine, not the LLM, is the source of truth

For every move in the game, the server needs the evaluation before and after it:

1. **Before the move**: multi-PV search (default top 3 lines) gives the best move, main line and pre-move evaluation.
2. **After the move**: multi-PV search gives the best reply and the post-move evaluation.

The position after one move is the position before the next. The analysis keeps a per-game cache keyed by position (placement, side to move, castling, en passant), depth and MultiPV, so each position is searched only once. A game of N moves needs about N+1 engine searches to check every move, instead of 2N. Terminal positions need no search. Stockfish uses up to 4 CPU threads and a 128 MB hash when the machine has them.

Scores from UCI are relative to the side to move. They are converted to White's point of view, then to the user's point of view for win chance. The LLM (if enabled) only rewords text from this JSON payload. It never chooses moves, legal lines or scores. If it fails or is not configured, a deterministic grounded template is used.

### Classifying moves

Win chance uses the Lichess-style logistic curve on White-POV centipawns:

```
win% = 50 + 50 * (2 / (1 + exp(-0.00368208 * cp)) - 1)
```

For the player who made the move, `loss = max(0, win_before - win_after)`. Win chance shown in the UI always uses your point of view.

| Label | Rule |
|---|---|
| **Book** | The move is in the built-in opening book and loss is under 5%. |
| **Best** | The move is the engine's top move, or a different move with loss under 2%. |
| **Inaccuracy** | Loss is 2% or more and under 10%. |
| **Mistake** | Loss is 10% or more and under 20%. |
| **Blunder** | Loss is 20% or more. |

Mate scores map to ±(10000 − 10 × moves-to-mate) centipawns, so a forced mate is far beyond the blunder threshold. A move that delivers checkmate gets a win chance of 100% (or 0% for the loser) and no refutation line.

**Book** comes from a curated set of common mainlines in `app/opening_book.py` (about 40 openings). It is a useful theory label, not a complete opening database.

**Phase**: `endgame` when total non-pawn material is 32 points or less (N/B=3, R=5, Q=9); otherwise `opening` up to move 10; otherwise `middlegame`.

**Weakness category** (one primary category per flagged move):

- Tactical blunders: the refutation is a fork, pin, loose-piece capture, mate, promotion, or capture-with-check, or the best move was a missed fork/mate/loose piece.
- Opening preparation: flagged in the opening with no immediate tactic.
- Endgame conversion / endgame defense: flagged in the endgame when your win chance was at least 50% / below 50%.
- King safety, pawn structure, piece development, or general calculation: positional fallbacks.

### Coach explanations

`app/coach.py` detects concrete effects with python-chess: checks, checkmate, captures, loose/hanging pieces, forks, pins, castling, development, centre pawns, passed pawns and king activation. The template only states what these detections and the engine JSON support. For example:

- Best move: what it does, plus the engine's top line and evaluation.
- Your move: what it did, even if that was not enough.
- Punishment: the refutation move, its effect, and the refutation line.
- Takeaway: one practical sentence tied to the motif or phase.

The optional LLM uses an OpenAI-compatible `/chat/completions` endpoint. It receives the engine facts and template draft, and must return JSON with `headline`, `summary`, three `points` and `takeaway`. Point labels and kinds stay anchored to the template; an invalid or failed response falls back silently to the grounded template.

---

## Configuration

| Environment variable | Default | Purpose |
|---|---|---|
| `STOCKFISH_PATH` | auto-detected | Path to a Stockfish binary. Auto-detection checks `PATH`, common install paths and `./engine`. |
| `STOCKFISH_THREADS` | up to 4 | Number of Stockfish search threads. Set `1` on small hosts. |
| `STOCKFISH_HASH_MB` | `128` | Stockfish hash size in MB. Set `16` on small hosts with about 512 MB RAM. |
| `CHESS_COACH_DB` | `data/chess_coach.sqlite3` | SQLite database file. |
| `COACH_LLM_API_KEY` | unset | Optional. Enables LLM rewording of coaching text. Without it, the grounded template is used. |
| `COACH_LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible base URL. |
| `COACH_LLM_MODEL` | `gpt-4o-mini` | Model name for the optional LLM. |
| `COACH_LLM_TIMEOUT` | `20` | LLM request timeout in seconds. |

Example with an LLM:

```bash
export COACH_LLM_API_KEY="your-key"
export COACH_LLM_MODEL="gpt-4o-mini"
uvicorn app.main:app --port 3000
```

Engine depth and line count are chosen in the UI (Quick 10, Standard 12, Deep 14, Very deep 16; MultiPV is fixed at 3). The API accepts `depth` 6-24 and `multi_pv` 1-5.

> **Privacy and exposure:** this app has no accounts or authentication. If you put it online, anyone with the link can use it and can see the shared game library. Do not put private data in a public instance. Public usernames and games are fetched only when you ask for them.

---

## Deploy on Render

The repository includes a `Dockerfile` that installs Stockfish and a `render.yaml` blueprint. You do not need this if you only run the app on your own PC.

1. Push this repository to GitHub.
2. Create a free account at <https://render.com> and connect your GitHub account.
3. Choose **New → Blueprint**, pick the repository, and click **Apply**. Render reads `render.yaml` and builds the Docker image.
4. When the build finishes, Render gives you a public link such as `https://coach-nikos.onrender.com`. Open it on any device.

Without a blueprint, you can also choose **New → Web Service**, pick the repository, set **Language** to **Docker**, and add the environment variables `STOCKFISH_PATH=/usr/games/stockfish`, `STOCKFISH_THREADS=1`, and `STOCKFISH_HASH_MB=16`. On a 512 MB free instance, the smaller hash and one thread keep Stockfish inside the memory limit.

Free plan limits:

- The service sleeps after 15 minutes without visitors. The next visit takes about a minute to wake it.
- There is no persistent disk. Saved games and patterns are lost when the service restarts or redeploys. For permanent storage, use a paid instance with a disk mounted at `/var/data` and set `CHESS_COACH_DB=/var/data/chess_coach.sqlite3` (see the comments in `render.yaml`).
- The CPU share is small, so Stockfish analysis is slow. Choose **Quick** depth in the UI.
- There are no accounts. Anyone with the link shares the same game library.

---

## API summary

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/engine` | Engine availability, name, path and install help. |
| `POST` | `/api/games/import` | Import PGN / Lichess / Chess.com games. Body: `{platform, pgn?, username?, user_color?, max_games?}`. |
| `GET` | `/api/games` | Game library with status and label counts. |
| `GET` | `/api/games/{id}` | Game detail, full move list and saved analyses. |
| `GET` | `/api/games/{id}/status` | Small status/progress summary for polling. |
| `POST` | `/api/games/{id}/analyze` | Queue background analysis. Body: `{depth?, multi_pv?}`. Returns `409` if already running. |
| `POST` | `/api/sandbox` | Evaluate a legal alternative. Body: `{game_id, ply, move_uci, depth?}`. |
| `GET` | `/api/legal?fen=...` | Legal moves (UCI + SAN) for the sandbox. |
| `GET` | `/api/weaknesses` | Aggregated patterns and recent flagged moves. |

Analysis runs in a background thread, one game at a time per server process. The UI polls for progress. Run a single Uvicorn worker (the default).

---

## Tests

```bash
source .venv/bin/activate
pytest -q
```

The suite currently has 65 tests and does not need Stockfish or internet access:

- `tests/test_pgn_import.py` — PGN parsing, multi-game import, username/colour detection, fingerprinting, rejection of broken/empty/custom-FEN PGNs.
- `tests/test_classification.py` — win% curve, White-POV conversion, mate scores, every label threshold and boundary, Book precedence, phase detection, opening book, PV formatting, and full `build_move_analysis` math for White, Black and checkmate.
- `tests/test_analysis_pipeline.py` — stores analysis for every move (both players) with the transparent fallback engine, reuses each position once, keeps weaknesses user-only, re-analysis replacement, error handling, queue guards, sandbox legality, and one-ply games.
- `tests/test_coach.py` — grounded blunder/book explanations for user and opponent moves, tactic detection, weakness priorities, and the optional LLM path with a fake response (including fallback on error).
- `tests/test_api.py` — home page, engine, import/dedupe, detail, legal moves, patterns and validation errors.

`pytest` prints one third-party deprecation warning from Starlette's `TestClient`; it does not affect the app.

---

## Project layout

```
app/
  main.py           FastAPI routes and static file serving
  importers.py      PGN parsing, Lichess and Chess.com fetchers
  engine.py         Stockfish UCI client, fallback engine, detection
  opening_book.py   Curated mainlines used for the Book label
  analysis.py       Pure evaluation/classification math + persistence + background job
  coach.py          Grounded template coach and optional LLM rewording
  weaknesses.py     Weakness categories, aggregation and summary
  db.py             SQLite schema and queries
  static/           index.html, styles.css, app.js
scripts/
  install_stockfish.py
tests/
data/               SQLite database lives here at runtime (git-ignored)
engine/             Auto-downloaded Stockfish binary lives here (git-ignored)
```

---

## Good to know

- PGNs must start from the standard position. Games with a custom `[FEN]` setup are rejected with a clear message, because the revision board would not match.
- Username imports fetch public games from the Lichess and Chess.com APIs. Availability, rate limits and public profile settings are controlled by those sites. Network failures show an inline error and do not crash the app.
- The built-in opening book and tactic detector are deliberately conservative. They explain only what is clearly present; they are not a full chess engine or tablebase.
- The fallback engine looks one ply ahead. It is not suitable for serious analysis.
- Stockfish is a separate GPLv3 project. The install script downloads it from the official GitHub releases; the binary is not part of this repository.
- Sandbox promotion defaults to a queen, and analysis depth 16 on a long game can take noticeably longer than depth 10.
