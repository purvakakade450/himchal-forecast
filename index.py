"""
Vercel Python serverless entrypoint.

Vercel only auto-discovers functions under /api, and only bundles the
files that this entrypoint actually needs (plus whatever vercel.json's
`includeFiles` says to bundle). The previous root-level main.py failed
with `ModuleNotFoundError: No module named 'backend'` because the
backend/ package wasn't being shipped into the function at all.

This file lives at api/index.py, adds the project root to sys.path
(so `backend` resolves as a package), and re-exports the existing
FastAPI app from backend/main.py unchanged.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.main import app  # noqa: E402

# Vercel's Python runtime looks for a module-level ASGI/WSGI `app` (or
# `handler`) object — this is it.
