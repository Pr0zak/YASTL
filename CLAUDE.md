# CLAUDE.md

## Project Overview

YASTL (Yet Another STL) is a full-stack web application for browsing, searching, and previewing 3D model files. Python FastAPI backend with a Vue 3 + Three.js frontend (Vite SFC build).

**Repo:** https://github.com/Pr0zak/YASTL

## Tech Stack

- **Backend:** Python 3.11+, FastAPI, Uvicorn, aiosqlite (async SQLite with FTS5)
- **Frontend:** Vue 3 + Three.js — Vite SFC build (`frontend/` → `app/static/dist/`)
- **Build:** Vite 6, vue-tsc, ESLint
- **3D Processing:** trimesh, numpy-stl, pygltflib, manifold3d, scipy
- **trimesh extras:** networkx (3MF scene graphs), lxml (3MF XML parsing), cascadio + gmsh (STEP files, optional)
- **Hashing:** xxhash (xxh128 for duplicate detection)
- **File Watching:** watchdog
- **Testing:** pytest, pytest-asyncio, httpx
- **Linting:** ruff
- **Deployment:** Docker / Docker Compose / Proxmox LXC

## Project Structure

```
app/                    # Main application package
  main.py               # FastAPI app init and lifespan (serves Vite dist/)
  config.py             # Pydantic settings (YASTL_ env prefix)
  workers.py            # Shared ProcessPoolExecutor + memory diagnostics
  database.py           # Runtime DB logic (imports schema from database_schema.py)
  database_schema.py    # SCHEMA_SQL, FTS_SCHEMA_SQL, migrations, indexes
  api/                  # Route modules (split into focused files)
    _helpers.py         # Shared route helpers (_get_db_path, _fetch_model_with_relations, open_db)
    routes_models.py    # Model CRUD (name, description, source_url)
    routes_model_files.py # File serving, GLB conversion, thumbnails
    routes_model_tags.py  # Per-model tag operations
    routes_model_categories.py # Per-model category operations
    routes_search.py    # Full-text search with filters
    routes_scan.py      # Scan triggers (full/update/single-library), cancel, reindex, repair
    routes_tags.py      # Tag management
    routes_categories.py # Category management
    routes_libraries.py # Library management
    routes_import.py    # URL import + file upload (source_url, description metadata)
    routes_settings.py  # Settings API, thumbnail regeneration, bed config
    routes_stats.py     # Library statistics dashboard (GET /api/stats)
    routes_status.py    # System health status (scanner, watcher, DB, thumbnails)
    routes_catalog.py   # Favorites, collections, bulk ops, saved searches
    routes_update.py    # Git-based update check and apply
    routes_connect.py   # YASTL Connect browser-extension API (token-gated)
  models/schemas.py     # Pydantic request/response schemas
  services/             # Business logic (split into focused modules)
    scanner.py          # Directory scanning, auto-categories from dir structure
    processor.py        # 3D metadata extraction (FORMAT_MAP, TRIMESH_SUPPORTED)
    importer.py         # Import pipeline (URL download, zip handling)
    scrapers.py         # Site detection + metadata scraping (6 sites)
    downloader.py       # File download + S3 detection
    tagger.py           # Auto-tag suggestions from URLs and filenames
    import_credentials.py # Credential CRUD + masking
    thumbnail.py        # Thumbnail generation entry point
    thumbnail_render.py # Rendering backends (wireframe, solid)
    thumbnail_mesh.py   # Mesh collection + simplification
    hasher.py           # xxhash-based file hashing
    watcher.py          # watchdog file system observer
    zip_handler.py      # Zip archive support (extraction, caching)
    step_converter.py   # STEP→trimesh conversion (OCP or gmsh backends)
  static/               # Static file root
    favicon.svg         # Browser favicon (hexagonal mesh mark with dark bg)
    icon-192.png        # PWA icon 192x192
    icon-512.png        # PWA icon 512x512
    dist/               # Vite build output
extension/              # YASTL Connect browser extension (MV3, no build step)
  manifest.json         # Manifest V3
  src/
    background.js       # Service worker: downloads, correlation, upload queue
    api.js              # YASTL client (info/targets/capture)
    state.js            # chrome.storage wrappers + capture queue
    sites.js            # Metadata normalizers (pure, unit-tested)
    content.js          # Page harvester (scrapes, interprets nothing)
    popup/, options/    # Destination picker; server + token config
  tests/sites.test.mjs  # node --test extension/tests/
frontend/               # Vite + Vue SFC source
  src/
    App.vue             # Main Vue app component
    api.js              # API wrapper functions
    components/         # Vue SFC components (DetailPanel, ImportModal, SettingsPanel, etc.)
    composables/        # Vue composables (useImport, useViewer, etc.)
  public/
    logo.svg            # Master logo SVG (hexagonal mesh mark, transparent bg)
    manifest.json       # PWA manifest
    sw.js               # Service worker
  vite.config.js        # Vite config (builds to ../app/static/dist/)
tests/                  # pytest test suite
  conftest.py           # Shared fixtures (temp dirs, temp DB, async client)
```

## Common Commands

```bash
# Install (editable, with dev deps)
pip install -e ".[dev]"

# Install with STEP file support
pip install -e ".[dev,step]"

# Run dev server
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# Run all tests
pytest

# Run a specific test file
pytest tests/test_routes_models.py

# Run tests matching a name pattern
pytest -k test_name

# Lint
ruff check app/ tests/

# Format
ruff format app/ tests/

# Build Vite frontend
cd frontend && npm run build

# Docker
docker compose up -d
```

## Code Conventions

- **Async-first:** All I/O operations use async/await (aiosqlite, FastAPI async endpoints)
- **CPU-bound work:** Use `loop.run_in_executor(get_pool(), ...)` with the shared `ProcessPoolExecutor` from `app.workers` for CPU-bound ops (trimesh, hashing); use default thread pool (`None`) for I/O-bound work
- **Type hints:** Python 3.10+ union syntax (`str | None`, `list[str]`)
- **Naming:** snake_case for functions/variables, PascalCase for classes
- **No ORM:** Direct SQL with parameterized queries (`?` placeholders) and context managers
- **Error handling:** `HTTPException` for API errors; try/except with logging in services
- **Logging:** `logging` module with `"yastl"` root logger name
- **Frontend:** Vue 3 composition API (SFC), CSS custom properties for theming, inline SVG icons

## Architecture Notes

- **Vite frontend** — SFC build in `frontend/` outputs to `app/static/dist/`; `main.py` serves dist/. Build filenames include `Date.now()` timestamp via rollup config to guarantee unique filenames on every deploy (prevents browser cache collisions). `index.html` is served with `Cache-Control: no-store` to prevent browsers from caching stale asset references.
- **SQLite with WAL mode** — concurrent reads, FTS5 for full-text search (porter tokenizer)
- **Service layer pattern** — business logic in `app/services/`, routes in `app/api/`
- **Process pool** — `app/workers.py` manages a shared `ProcessPoolExecutor(max_workers=1)` created at startup. CPU-bound work (thumbnail rendering, metadata extraction, file hashing) uses `loop.run_in_executor(get_pool(), ...)` to bypass the GIL — CPU work runs on core 1 while the asyncio event loop stays responsive on core 0. **Only 1 worker** to avoid OOM; each worker process loads ~300MB of Python+trimesh+numpy — 2 workers caused OOM when CT333 had 4GB RAM (now 8GB but kept at 1 for safety). I/O-bound work (zip extraction, file discovery) stays on the default thread pool.
- **Worker recycling** — `app/workers.py` provides `tick_job()` and `maybe_recycle()`. After every 25 CPU-bound jobs the worker pool is shut down and recreated via `recycle_pool()`, shedding accumulated memory from trimesh/numpy loads. All CPU-bound callers (scanner, thumbnail regen) call `tick_job()` after each job and `maybe_recycle()` after thumbnail generation. Always use `get_pool()` fresh before each `run_in_executor` call (never cache the pool reference) since recycling replaces the pool instance.
- **Combined metadata+thumbnail extraction** — `processor.process_and_thumbnail()` performs a single `trimesh.load()` call and extracts both metadata (vertex/face counts, dimensions) and generates the thumbnail from the same in-memory object. The scanner uses this for new files to halve peak memory usage (previously two separate loads could push the worker past `RLIMIT_AS`). Moved files use `extract_metadata()` alone (no thumbnail regen needed). Models taking >10s trigger a forced `recycle_pool()`.
- **Memory cleanup** — `processor.py` and `thumbnail.py` wrap trimesh loads in try/finally blocks that clear `loaded._cache`, iterate scene geometries to clear their caches, `del` references, and call `gc.collect()`. This prevents Python's allocator from holding freed numpy arrays indefinitely.
- **Memory diagnostics** — `app/workers.py` provides `log_memory(context)` which logs process RSS + system available/total/swap via `/proc/meminfo`. Called at scan start/end, thumbnail regen start/end, every 50 models during regen, on worker recycle, and on any model taking >10s (logged as `WARNING: Slow thumbnail: model <id> took <N>s <path>`). View with `journalctl -u yastl | grep -E 'Memory:|Slow thumbnail|recycle'`.
- **Slow request logging** — `main.py` middleware logs a `WARNING` for any HTTP request taking >1s, including method, path, duration, and status code. View with `journalctl -u yastl | grep 'Slow request'`.
- **Incremental scan commits** — the scanner commits to the database after each new/moved file is processed, so progress is preserved if the service restarts mid-scan. Previously, a single `db.commit()` at the end of the scan meant all progress was lost on restart. Progress is logged every 100 files.
- **One indexer** — `services/scanner.py` holds all indexing code; the watcher calls `Scanner.index_file()` / `index_zip()` rather than its own copy. A known file is compared by size and `models.file_mtime`, and re-read when either changed: the hash decides whether geometry, thumbnail and caches are renewed, and the name, description, tags, categories and collections are never touched. A changed zip has its entries compared the same way. Full scans refresh changed files, update-only scans look for new ones only. Never hold a SQLite write transaction across a worker job.
- **Unreadable folders** — a library whose root is empty, or that contains a folder that cannot be listed, counts as incomplete (an unmounted NAS looks exactly like this), and the scan marks nothing missing or moved in it. An unreadable zip keeps its models. A library that really was emptied therefore keeps its entries until some file is in it again.
- **Background tasks** — directory scanning and file watching run off the request/response thread
- **Server-side thumbnails** — trimesh rendering with Pillow wireframe fallback (256x256 PNG)
- **GLB conversion** — server-side trimesh conversion for formats Three.js can't load natively (3MF, STEP). GLB preview cache in `preview_cache/` directory is capped at 500 MB with LRU eviction by mtime.
- **Zip archive support** — models inside zip files are extracted on demand and cached; shown with purple ZIP badge in UI. Multi-model zips are grouped into a single card with a count badge; clicking drills into individual models, shown as a removable zip chip in the filter bar.
- **Unified collections** — regular and smart collections share a single sidebar section. Every collection can optionally have smart filter rules. Collections without rules are manual (add models explicitly); collections with rules auto-match models. `is_smart` flag is auto-detected from rules content.
- **Thumbnail tracking** — `thumbnail_mode`, `thumbnail_quality`, `thumbnail_generated_at` columns track generation settings per model; UI shows colored status dots (green=current, amber=stale, red=missing)
- **Stats & status** — `/api/stats` returns aggregate library statistics; `/api/status` returns system health. Both displayed in a unified Stats dialog (bar-chart button with health dot in the navbar; in the More menu on phones). Format, library, collection, tag and duplicate rows emit `filter` and open the library narrowed to that value; largest models open directly. Restart asks for confirmation.
- **Print bed overlay** — configurable bed dimensions stored as settings (`bed_width`, `bed_depth`, `bed_height`, `bed_shape`, `bed_enabled`). Viewer renders a wireframe build volume at correct scale; shows "Fits" / "Too large" indicator. Presets for common printers (Ender 3, Prusa MK3S+, Bambu Lab P1S/A1, Voron 2.4).
- **Settings page** — `SettingsModal.vue` renders a full page (`.settings-page`), not a modal: a section list (Libraries, Appearance, Printing, Maintenance, AI, Browser extension, Backup and sites, Updates) with one section shown at a time; on phones it is list → section → back. The last section is remembered in localStorage. Every setting saves on change: all writes in `useSettings.js` go through `saveSettings()`, which bumps `lastSavedAt`, and the page header shows a brief "Saved" tick. Bed and AI fields autosave ~500ms after a `change` event; there are no Save buttons and no per-field success toasts (errors still toast).
- **Last scanned tracking** — `libraries.last_scanned_at` column tracks when each library was last scanned. Scanner sets `CURRENT_TIMESTAMP` after completing each library's file processing + orphan reconciliation. Shown in UI as relative time ("2h ago", "Never scanned").
- **Detail panel** — Overview/Organise tabs on phones only; from 769px (`isWide` matchMedia) both render as one scroll. Empty description/source/licence collapse into one row of "+ Add" chips (`missingFields`). The pinned action bar is the slicer action, Download and a "⋯" menu (print queue, add to collection, redo thumbnail, Delete…); Delete is no longer a visible button. The panel is a labelled dialog with its own focus trap and returns focus to the opening tile.
- **Viewer render modes** — `useViewer.js` exposes `setRenderMode(mode)` for `shaded` (the model's own materials) | `wireframe` | `normals` | `xray`. One shared material per mode replaces every mesh material; the originals are held in a Map keyed by mesh uuid and restored on the way back, so switching costs nothing and never reloads the model. X-ray uses `depthWrite: false` so overlapping shells accumulate (revealing interior walls) and disables `castShadow`, because the shadow pass derives its own depth material and ignores opacity. Selector lives in the detail-panel viewer toolbar.
- **PLY point clouds** — a PLY carries either a triangulated surface or a bare point cloud, told apart only by whether the header declares an `element face`. `frontend/src/ply.js` `plyHasFaces()` classifies from the header, the parse worker forwards that verdict plus any per-vertex colour, and the main thread builds `THREE.Points` rather than a `THREE.Mesh` (which would render nothing). Match `end_header` **line-anchored** — a bare substring search also hits the token inside a `comment` line and misreads a mesh as a cloud.
- **FBX / DAE are client-only** — trimesh registers **no FBX loader at all**, and its Collada loader needs `pycollada`, which is not a dependency. Server-side metadata, thumbnails and GLB conversion therefore all fail for both. `processor.CLIENT_ONLY = {".dae", ".fbx"}` keeps them known to the scanner and importer while skipping the trimesh work; the viewer loads them natively through lazily imported `FBXLoader`/`ColladaLoader`. Do not put these back in `TRIMESH_SUPPORTED`. **`all_known` is unioned in three places** — `processor.py` ×2 and `importer.py` ×1; miss one and imports of that format are rejected. Both loaders are also wrapped in a fresh identity Group before `addModelToScene`, which assumes an untransformed object: ColladaLoader applies the file's `<unit>` to the scene root and FBXLoader collapses its root onto a transformed child. Collada normalises to metres, so the scene is scaled to millimetres to match every dimension YASTL reports.
- **Self-contained model loading** — a model is served as a single URL with no siblings, so a texture an FBX or Collada file references by relative path can never resolve. `TextureLoader.load()` returns a truthy `Texture` synchronously and only fills in `image` later, so the presence of `map` cannot distinguish a working texture from a 404. A `LoadingManager` refuses any URL that is not `blob:` or `data:`, and a model that referenced one falls back to the default material wholesale. Embedded media still works; its object URLs are revoked in `disposeMaterial`.
- **Theme-aware 3D viewer** — `useViewer.js` exposes `setViewerTheme(theme)` which updates the Three.js scene background and grid colors. `initViewer()` accepts an optional theme parameter. `App.vue` passes `colorTheme` on init and calls `setViewerTheme()` when the theme changes while the viewer is open. Dark theme: navy background (`0x12182a`), blue grid. Light theme: light gray background (`0xf5f5f5`), subtle gray grid.
- **Import** — one box takes files (drop or browse) or pasted links; `setImportUrls` flips `importMode` to `url`, choosing files flips it back. The destination (library + subfolder) is remembered in localStorage. `openImportModal({ files })` / `({ urls })` pre-fill it: App.vue listens for file drags on the window (shows `.drop-anywhere`; only drags whose `dataTransfer.types` include `Files`, so card-to-collection drags are unaffected) and for `paste` of http(s) links while not typing.
- **AppDialog** — every modal (confirm, duplicates, queue, filament, collections, save search, bulk tag, stats, import, facet picker) renders in `components/AppDialog.vue`: a centred card on desktop, a bottom sheet with a sticky footer ≤768px. It sets role/aria-modal, traps focus, restores focus to the opener and handles Escape in the capture phase with `stopImmediatePropagation`, keeping a module-level stack so only the topmost dialog reacts. It adds `body.dialog-open`; App.vue's arrow-key model navigation checks that class. Do not reintroduce ad-hoc `.detail-overlay` modals — the Duplicates modal once used undefined `.modal-*` classes and rendered ~4,000px below the viewport.
- **Shell layout** — `NavBar` (search, Import, stats, one "More" menu with a print-queue badge) + `FilterBar` (facet chips Format/Tags/Category/Library/Favourites that open `FacetPicker`, context chips for collection/zip/duplicates, count, sort, view) + `SideBar` (places only: library, collections with a per-row "⋯" menu, saved searches, and a Library health group that pulls the "Failed to Process" collection out of the list). Heights are `--navbar-h` + `--filterbar-h` = `--topbar-h`. Phones get a floating Import button; selection mode shows a floating `SelectionBar` pill for the whole mode (Delete/Auto-tag behind its "⋯"); Escape leaves selection mode.
- **Gallery grid & collection colour** — grid cards are square `.tile`s with the name on a gradient; one `.tile-open` button covers each tile for keyboard access. With the `collection_card_tint` setting on, the thumbnail is recoloured in its first collection's hue client-side: thumbnails are transparent PNGs, so `.tile-tint` is masked by the thumbnail URL and uses `mix-blend-mode: color` (keeps the render's shading, no re-render). Format badges are neutral by design; colour is reserved for state.
- **Infinite scroll** — a `.load-more` marker below the grid calls `loadMore()` when it comes within 800px of the viewport (IntersectionObserver), and re-checks after every load because an observer only fires on changes. A failed page rolls `pagination.offset` back and sets `loadMoreFailed`, which stops auto-loading and shows "Try again". The per-page selector is gone; the batch size is still `yastl_page_size` (default 50).
- **Model counts** — with `group_zips=true`, `GET /api/models` counts a multi-model zip once in `total` and also returns `total_files`; the filter bar shows "N items · M files" when they differ, which is why it can disagree with the file count in Stats.
- **Error tracking** — Files that fail during scanning (oversized >80MB, worker crash/OOM, processing errors) are inserted as `status='error'` models with `error_reason` text. Auto-added to a "Failed to Process" collection (red, `#dc3545`), which the sidebar shows under Library health rather than among user collections.
- **Single-library scan** — `POST /api/scan?library_id=N` scans only one library. Settings UI has a per-library rescan button. `apiTriggerScan(mode, libraryId)` in `api.js` supports the optional `libraryId` param.
- **Scan cancellation** — `POST /api/scan/cancel` sets `_cancel_requested` flag on the scanner. Cancellation is checked in all phases: file discovery, zip expansion, per-library processing, zip metadata extraction, and per-file iteration. Orphan reconciliation is skipped on cancel to avoid false "missing" status. UI shows a cancel button (X) in the scan progress banner.
- **Busy timeout** — `_helpers.py` provides `open_db()` async context manager with `PRAGMA busy_timeout = 5000` to prevent SQLite lock contention when the scanner holds a write connection. Scanner also sets busy_timeout on its own connection.
- **Logo & branding** — Hexagonal mesh mark: a regular hexagon subdivided into 6 triangular facets radiating from center (like a triangulated STL surface). Each facet uses a different shade from the project palette in a lightest-to-darkest diagonal sweep (top-right `#61afef` → bottom-left `#16213e`), with wireframe edges in `#2a3a5c`. Master SVG at `frontend/public/logo.svg` (transparent bg); favicon at `app/static/favicon.svg` (with `#1a1a2e` rounded-rect bg); PNG icons at `app/static/icon-{192,512}.png` for PWA. All 6 colors are from the existing CSS variable palette: `#61afef`, `#44aacc`, `#2ec4b6`, `#12b5a6`, `#0f9b8e`, `#16213e`.
- **YASTL Connect (browser extension)** — a Manifest V3 extension in `extension/` that captures model downloads from Printables/Thingiverse/MakerWorld/Thangs/MyMiniFactory/Cults3D into a library with the page's metadata attached. It exists for what server-side URL import structurally cannot do: files behind a site login, Cloudflare-gated sites, and one-shot presigned CDN links. Server side is `app/api/routes_connect.py` — `GET /api/connect/info` (unauthenticated handshake, so "reachable but disabled" is distinguishable from "unreachable"), `GET /api/connect/targets`, `POST /api/connect/capture`, `POST /api/connect/token`. Gated by settings `connect_enabled` (default `false`) and `connect_token` (masked like the AI keys, compared with `secrets.compare_digest`). **CORS is required, scoped to `/api/connect` and to extension origins only** (`connect_cors_middleware`). An MV3 service worker is *not* reliably exempt from CORS for a host it holds an optional permission for — Chrome sends the request and the server logs a clean 200, then discards the response before the extension's JS sees it. Do not widen the middleware to the rest of the API: YASTL has no auth, so that would let any installed extension read the whole library. `X-YASTL-Token` is a custom header, so every capture is preceded by an `OPTIONS` preflight carrying no token, which is why the CORS handling is middleware rather than a route dependency. All network calls still live in the worker (content scripts get no exemption at all) and the popup/options page message it. Three constraints drive the extension's shape, all documented in `extension/README.md`: an extension **cannot read a downloaded file off disk** (so the URL is re-fetched from the worker with `credentials: 'include'`, which is what makes login-gated files work); `DownloadItem` carries **no `tabId`** (so downloads are correlated to pages by `referrer`, then by most-recent-supported-tab, then parked as `needs-page` for manual attribution); and the worker is **recycled after ~30s idle** (so nothing may live in a module-level variable — all state goes through `chrome.storage`). Metadata is layered: the server's own Python scrapers win via `/api/import/preview`, then JSON-LD, then Open Graph, then per-site DOM selectors — so a site redesign costs tags, not the capture. The extension is also **served by the app itself** — `GET /api/connect/extension.zip` packages `extension/` in memory (excluding `tests/`), unauthenticated because it is a plain `<a download>` link from Settings and holds nothing private; `/api/connect/info` advertises `extension_version` so an installed copy can notice it is stale, which matters because an unpacked extension has no auto-update path at all. `Dockerfile` must keep `COPY extension/ extension/` or the endpoint 404s in a container build. Plan and task list: `docs/plan-connect-extension.md`.
- **PWA support** — `manifest.json` (served at `/manifest.json` with `application/manifest+json`), minimal service worker (`sw.js` at root scope), and PNG icons (192x192 + 512x512 in `app/static/`). Manifest includes both `any` and `maskable` purpose icons. SW has install/activate/fetch handlers but no caching (app requires live API). iOS meta tags (`apple-mobile-web-app-capable`, etc.) in `index.html`. On LAN without HTTPS, use Chrome flag `chrome://flags/#unsafely-treat-insecure-origin-as-secure` with the server origin to enable PWA install.

## Database Migrations

`database.py` uses a migration pattern for existing databases:
- `SCHEMA_SQL` defines `CREATE TABLE IF NOT EXISTS` — safe for both new and existing DBs
- New columns added via `ALTER TABLE` migrations gated by `PRAGMA table_info` checks
- **Critical:** Indexes on migrated columns go in `_POST_MIGRATION_INDEXES` (created *after* all ALTER TABLE runs), NOT in `SCHEMA_SQL` — otherwise `executescript` fails on existing DBs that don't have the column yet

## Model Status

The `models` table has a `status` column:
- `'active'` — file exists on disk, shown in UI
- `'missing'` — file no longer found on disk (set by scanner during re-scan)
- `'error'` — file failed to process (oversized, worker crash, processing error); stored with `error_reason` column

All listing/search API endpoints filter `WHERE status = 'active'` by default so missing/error models don't appear in normal browsing. The `GET /api/models` endpoint accepts an optional `status` query param (`active`, `error`, or `all`). Error models are auto-added to a "Failed to Process" collection.

## Thumbnail Tracking

The `models` table has thumbnail tracking columns:
- `thumbnail_mode` — rendering mode used (`wireframe` or `solid`)
- `thumbnail_quality` — rendering quality used (always `fast` — quality option removed from UI)
- `thumbnail_generated_at` — timestamp of last generation

The frontend compares `thumbnail_mode` against the current setting to show status dots on model cards. Bulk regeneration via `POST /api/settings/regenerate-thumbnails` tracks progress in a module-level dict, exposed via `GET /api/settings/regenerate-thumbnails/status`.

## Environment Variables

All use the `YASTL_` prefix:

| Variable | Default | Purpose |
|---|---|---|
| `YASTL_MODEL_LIBRARY_DB` | `/data/library.db` | SQLite database path |
| `YASTL_MODEL_LIBRARY_SCAN_PATH` | *(none)* | Legacy: auto-imports as a library on first start |
| `YASTL_MODEL_LIBRARY_THUMBNAIL_PATH` | `/data/thumbnails` | Thumbnail storage directory |

Libraries (scan directories) are now managed via the web UI Settings page rather than environment variables.

## Testing

Tests use `pytest-asyncio` with `asyncio_mode = "auto"` and shared fixtures from `tests/conftest.py` that provide temporary directories, an in-memory database, and an async HTTP client. All route tests use `httpx.AsyncClient` against the FastAPI test app.

## Deployment (CT333, dynamic node)

- **Host:** Proxmox LXC container CT333 (Debian 12 bookworm). The node is **dynamic** — ProxBalance migrates CT333 across the cluster (like pitstop/homedepot), so don't assume a fixed node. Discover the current host before any SSH command:
  ```bash
  for n in pve3 pve4 pve5 pve6; do [ -f /etc/pve/nodes/$n/lxc/333.conf ] && echo "CT333 on: $n"; done
  ```
  (On pve4 as of 2026-08-27; it has also lived on pve3 and pve5. Run the loop rather than trusting this line — it goes stale by design.)
- **SSH access:** `ssh root@<node> "lxc-attach -n 333 -- <cmd>"` (preferred over `pct exec` which can hang)
- **Networking:** `net0` is DHCP (UniFi reserves `10.0.0.59`). The in-container interface is named `net0`, not `eth0` — `/etc/network/interfaces` must reference `net0`. If CT333 is healthy on `127.0.0.1:8000` but unreachable on the LAN after a migration/reboot, check `ip -4 addr show net0` for a missing lease; `dhclient net0` is the runtime recovery.
- **Install path:** `/opt/yastl/` (src/, venv/, data/)
- **Editable install:** Package MUST be installed with `pip install -e .` (editable mode) so Python imports from the source tree. Non-editable `pip install .` copies files to site-packages and `git pull`/`npm run build` changes won't take effect. The `yastl-update` script and in-app updater both use `-e`.
- **Systemd service:** `yastl.service` — restart with `systemctl restart yastl`
- **Database:** `/opt/yastl/data/library.db`
- **Thumbnails:** `/opt/yastl/data/thumbnails/`
- **Model source files:** NFS mount at `/mnt/DATA/3dPrinting`
- **Port:** 8000
- **Resources:** 8GB RAM (previously 4GB, upgraded to avoid OOM)
- **Update from main:** `yastl-update` script (git pull + npm build + pip install -e + restart)
- **Manual update:** `cd /opt/yastl/src && git checkout -- . && git pull origin main && cd frontend && npm run build && cd .. && /opt/yastl/venv/bin/pip install -e . && systemctl restart yastl`
