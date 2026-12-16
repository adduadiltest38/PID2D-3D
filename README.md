# PID_3D

Turns oil & gas P&ID drawings (PDF, PNG, JPG) into a **conceptual 3D model** (`.glb`).

A vision LLM reads the drawing into a graph (equipment, valves, instruments, lines, tags).
Rules and a small text LLM check that graph. A person reviews and approves it. Code then lays
the plant out, and headless Blender builds the model, which you view and download in the browser.

> **A P&ID is a schematic, not a map.** Positions, elevations and pipe routes come from layout
> rules, not from the drawing. The output is a conceptual model for understanding and discussion,
> **not as-built geometry**.

## Requirements

| | Version used | Notes |
|---|---|---|
| OS | Windows 11, macOS (Apple silicon) | Linux should work; not tested |
| Python | 3.12 | |
| Blender | 5.2 | Headless only; only needed for the 3D build step |
| OpenRouter account | — | API key; vision + text model slugs |
| Google Chrome | any recent | Only for the visible Playwright UI demos |

No GPU needed. All model calls go to OpenRouter.

## Setup

Quickest on any OS: `python run.py --install` (see [Run](#run)), then copy `backend/.env.example`
to `backend/.env`. By hand:

Windows (PowerShell):

```powershell
cd backend
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt      # or requirements.lock for exact versions
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt  # tests + Playwright demos (optional)
copy .env.example .env
```

macOS / Linux (the system `python3` on macOS is 3.9: install 3.12 with `brew install python@3.12`
or `uv python install 3.12`):

```bash
cd backend
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip install -r requirements-dev.txt          # optional
cp .env.example .env
```

In the commands below and in the scripts' docstrings, `python` means the venv's Python:
`.venv\Scripts\python.exe` on Windows, `.venv/bin/python` on macOS / Linux (or activate the venv:
`.venv\Scripts\activate` / `source .venv/bin/activate`).

Fill in `backend/.env` (never commit it; it is gitignored):

| Setting | Meaning |
|---|---|
| `OPENROUTER_API_KEY` | Your OpenRouter key. Server-side only. |
| `OPENROUTER_MODEL_VISION` | Extraction model, e.g. `google/gemini-3.8-flash` |
| `OPENROUTER_MODEL_TEXT` | Validator / spec model, e.g. `anthropic/claude-haiku-5.5` |
| `BLENDER_PATH` | Full path to the Blender executable. Windows: `C:\Program Files\Blender Foundation\Blender 5.2\blender.exe`; macOS: `/Applications/Blender.app/Contents/MacOS/Blender`; Linux: `which blender` |
| `DATA_DIR` | Uploads, work files, models and the SQLite DB (default `../data`, relative to `backend/`) |
| `JOB_TOKEN_BUDGET` | Max LLM tokens per job (default 300000) |
| `RATE_*`, `MAX_*` | Rate limits and upload / body caps (see `.env.example`) |

Every other setting has a working default. `.env.example` lists them all with comments.

## Run

From the repo root, with any Python 3.12+ (`python3.12` on macOS / Linux):

```bash
python run.py --install   # first time: creates backend/.venv and installs backend/requirements.txt
python run.py             # checks the environment, then serves the API and the web UI on port 8000
python run.py --open      # same, and opens the browser
python run.py --check     # checks only
```

`run.py` re-runs itself with `backend/.venv`'s Python. Its checks cover the Python version, the
pinned packages, `backend/.env` (key, models, Blender path), the frontend folder, the data dir and
the port. A `[FAIL]` stops the start; a `[WARN]` (for example no Blender) only disables that step.
The backend serves the frontend itself, so there is one server. `--port` and `--host` change the
address (default `127.0.0.1`, this machine only).

Without `run.py`: `cd backend` then `python -m uvicorn app.main:app --port 8000 --timeout-graceful-shutdown 3`
(the timeout keeps Ctrl+C quick while a live twin page is open).

Open <http://localhost:8000>:

1. Drop a drawing on the home page. It runs to the 3D model by itself: the symbols found appear on
   your drawing, then the drawing turns into its model. **Download .glb** and **Open full viewer** follow.
   **Download animation** renders an 8 s MP4: the camera circles the finished model, with a tag label
   over each part (headless Blender, several minutes on a CPU; progress shows on the button), and downloads it. The clip is kept, so
   the next click downloads it at once; a re-layout or rebuild drops it. Also on the viewer page.
2. If the checks find blocking issues, the run stops at **Needs review**: open the review, fix the
   graph (nodes, edges, tags, sizes), then **Approve**; layout and the Blender build run next.
3. **Advanced** (top right) lists all projects and jobs, with step re-runs. **Light theme** switches
   the colours (remembered per browser).

API docs: <http://localhost:8000/docs>. Stop the server with Ctrl+C. A Blender build that is still
running is killed, and the job resumes on the next start.

## Demo

For showing the app live, with a fallback that needs no network:

```bash
cd backend
python -m tools.seed_demo     # once, with the server stopped: builds sample sheet 01
cd ..
python run.py --open
```

- **Live:** drop `pids/01_HP_Separator_Kenexis.png` on the home page. After a first run, LLM replies
  come from the cache, so a repeat costs $0 and takes a few seconds.
- **Demo mode:** open <http://localhost:8000/?demo=sample01>. It replays the pre-built sheet 01 job
  made by `seed_demo` (no upload, no AI calls), so it works when the network or OpenRouter is down.
  If it was never seeded, the page says so. On a fresh database the first `seed_demo` run calls the
  models (about $0.05); later runs hit the cache.
- **Reduced motion:** with the system setting to reduce motion on (Windows: Settings → Accessibility →
  Visual effects → Animation effects off; macOS: System Settings → Accessibility → Display → Reduce motion), the hero video stays on its poster, the 3D reveal jumps to
  its final state and button / drop-box effects are skipped. Everything else works the same.
- **Scripted walk-through:** `python backend/tests/ui/demo_full.py` drives a
  visible Chrome window through the whole app (drop, stages, reveal, orbit, download, review page,
  viewer, light theme, demo mode, error states, phone width), then waits on the Playwright Inspector.
  Needs the server running and `seed_demo` done; screenshots go to `data/demo/S17/`.

## Pipeline

| # | Step | Type | Output |
|---|---|---|---|
| 1 | Ingest | code (PyMuPDF, Pillow) | PDF: text spans + line segments; raster: page image + 1024 px tiles |
| 2 | Extract | vision LLM | `PIDGraph` JSON (raw) |
| 3 | Validate | ISA-5.1 rules + text LLM on flagged items only | fixes, issues list |
| 4 | Spec | regex, LLM only where needed, defaults table as fallback | equipment dimensions |
| 5 | Review | human, in the browser | approved graph |
| 6 | Layout | code | `SceneSpec`: positions, elevations, orthogonal A* pipe routes |
| 7 | Build | headless Blender, one fixed script | `model.glb` |
| 8 | View | three.js | 3D view + download |

Job states: `uploaded → ingested → extracted → validated → review → approved → laid_out → built`
(any step can go to `failed`). Each step saves its output, so a re-run from any step reuses earlier
results; LLM replies are cached by input hash, so a repeat costs no tokens.

A background worker thread runs queued jobs. Its queue is the jobs table, so queued work survives a restart.
A second thread renders queued animation clips one at a time (`ANIMATION_SAMPLES`, `ANIMATION_TIMEOUT_S`),
so a render never holds up the pipeline.

## Tests and tools

Run these from `backend/`:

```bash
python -m pytest -q --ignore=tests/ui   # all unit/API tests; no network (blocked in tests)
python -m tests.smoke_llm               # real OpenRouter call, < 1 cent
python -m tests.smoke_injection         # real prompt-injection check, ~1 cent
python -m tools.e2e                     # sample sheets end to end (server must be stopped)
python -m tools.seed_demo               # demo mode job (server must be stopped)
python -m tools.eval_extract --help     # extraction accuracy vs ground truth
python -m tools.make_demo_pids          # 3 original, free-to-share demo P&IDs -> pids/demo/
python -m tools.cleanup --days 30       # retention: dry run; add --yes to delete
```

The UI demos (`backend/tests/ui/demo_*.py`) open a visible Chrome window and need a running server.

## Security notes

- **API key** is used only in the backend `.env`. It never goes to the browser, into DB rows or API responses, and it is redacted from logs.
- **LLM output is never executed.** Replies are parsed into strict Pydantic schemas (strict JSON-schema mode), and a reply that does not match is rejected. Blender runs one fixed script that reads validated JSON.
- **Drawing content is untrusted.** Drawing text is wrapped in `<untrusted_data>` delimiters (any look-alike tag inside it is defused), and the system prompt tells the model to treat it as data only. This is tested with mocked replies and live (`tests/smoke_injection.py`).
- **Uploads:** the file type comes from magic bytes, and the extension must match (PDF / PNG / JPG only). Limits: 20 MB, 20 pages, 100 MP per image (pixel bomb guard). Files are stored under UUID names, so a user-supplied name never becomes a path. File names with path characters or invisible / bidi characters are rejected.
- **Request bodies** are capped as they stream in, chunked uploads included: upload size + 1 MB on the upload route, 10 MB on every other route.
- **Rate limits** apply per client IP, in memory: upload 10/min, run 10/min, debug steps 5/min, graph edit 30/min. Over the limit, the server answers `429` with `Retry-After`.
- **Headers:** strict CSP (`'self'` only) on every page and API response. The 3D viewer may also load the pinned three.js path (SRI-checked) and its importmap, allowed by hash. `/docs` allows Swagger's CDN path plus inline script. Every response also sends `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and `Referrer-Policy: no-referrer`. CORS allows only localhost origins.
- **Blender subprocess:** argument list, `shell=False`, path from config only, timeout with a kill of the whole process tree, secrets stripped from the environment, `--factory-startup`.
- **Errors** reach the client as a generic message plus an error id; details stay in the JSON server log under the same id.
- **Retention:** `DELETE /api/v1/projects/{id}` and `DELETE /api/v1/jobs/{id}` remove rows and files. `tools/cleanup.py` removes old idle jobs and orphan files.
- **Dependencies** are pinned (`requirements.txt`, full set in `requirements.lock`). The `pip-audit` run on 2026-11-22 found no known vulnerabilities.
- **No login yet.** Anyone who can reach the port can use the app. Run it on localhost or a trusted network only.

## Limitations

- The 3D model is conceptual (see top): equipment sits in one row, small items go in a front plane, and there is no pipe rack. Pipes avoid equipment bodies but can cross each other.
- Extraction is not 100% accurate. That is why the human review step is mandatory. Raster sheets get better small-valve recall than vector PDFs.
- One sheet per job. Off-sheet connectors are not merged across sheets.
- The viewer loads three.js from jsdelivr, so it needs internet access.
- Single process: in-memory rate limits and an in-process worker. Behind a reverse proxy, every client shares the proxy's IP.

## Layout

```
backend/   FastAPI app (app/), Blender script + parts (blender/), tests/, tools/
frontend/  plain HTML/CSS/JS (ES modules): index, project (review), viewer
data/      runtime data (gitignored)
pids/      sample drawings + ground truth (training/blog material: internal use only, do not publish)
```
