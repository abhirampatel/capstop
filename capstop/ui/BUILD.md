# T2-11 /ui dashboard: build notes (Frontend)

Internal notes (BUILD.md is gitignored in backend/). Written 10 Nov 2026 08:03 IST.

Worktree /workspace/forge/ai-spend-guard-ui, branch slice2-ui (from slice2 @ b58224b).
Backend has uncommitted T2-07/08/10 work in backend/ on slice2, so nothing was touched there.
Commits: b0371e1 (static UI), 9c95773 (fake API v2 + tests).

## Files
- capstop/ui/index.html, assets/{app.js,format.js,app.css,favicon.svg,fonts/*}: the page. No inline script/style.
- capstop/ui/__init__.py: render_index(token|None), asset_path(name), SECURITY_HEADERS, CONTENT_TYPES. Rendering only.
- tests/ui/fake_dashboard.py: fake of docs/dashboard-api.md v2 (not backend code).
- tests/ui/test_ui_contract.py (HTTP), tests/ui/test_ui_e2e.py (Playwright), tests/ui/unit/format.test.mjs (node).

## Run
    python3 -m venv --system-site-packages /workspace/capstop-ui-venv && /workspace/capstop-ui-venv/bin/pip install pytest
    python3 -m playwright install chromium-headless-shell      # once
    cd /workspace/forge/ai-spend-guard-ui
    node --test tests/ui/unit/*.test.mjs
    CAPSTOP_UI_PROOF=/workspace/forge/ai-spend-guard-ui-proof /workspace/capstop-ui-venv/bin/python -m pytest -q tests/ui
    /workspace/ai-spend-guard-venv/bin/python -m pytest -q tests          # backend suite (ui tests skip: no playwright there)
    # preview by hand against the fake:
    /workspace/capstop-ui-venv/bin/python -m tests.ui.fake_dashboard --port 8799   # open http://127.0.0.1:8799/ui
    # remote mode: add --allow-remote ; scenarios: --scenario empty|over
    # against a real process once T2-10 lands (loopback mode):
    CAPSTOP_UI_REAL=http://127.0.0.1:8787 CAPSTOP_UI_REAL_TOKEN=$(cat <token file>) /workspace/capstop-ui-venv/bin/python -m pytest -q tests/ui/test_ui_contract.py

## Real output (this run)
    node --test:      ℹ tests 17 ℹ pass 17 ℹ fail 0 
    pytest tests/ui:  71 passed in 16.85s
    backend suite:    48 passed, 1 skipped, 5 warnings in 6.91s
    ruff check + format --check capstop/ui tests/ui: All checks passed
    Page weight (uncompressed, all files /ui loads): 135,929 bytes (fonts 73,252)
    Console: no errors/warnings in any flow, except Chromium's own "Failed to load resource ... 403" in the deliberate wrong-token test.
    External requests: 0 (asserted per test).
    Screenshots: /workspace/forge/ai-spend-guard-ui-proof/ (desktop normal/edit/empty/over-cap/403/paste-token/remote, mobile 360 normal/edit)

## Backend wiring needed (T2-10)
    GET /ui            -> render_index(token if H1(req) else None), text/html, H9 headers, no token required
    GET /ui/assets/{p} -> asset_path(p) with CONTENT_TYPES; 404 if None
    H9 headers on /ui, /ui/assets, /api/* (SECURITY_HEADERS mirrors the doc)
    package-data for capstop.ui added to pyproject.toml.
