"""Development server with auto-reload.

    python -m backend.dev            # from the repo root; PORT=8001 to change the port

Reloads only when backend code changes. backend/.venv is excluded; uvicorn only
honours an exclude given as an absolute path, so `--reload` alone restarts the
server for every file pip installs into the venv.
"""

import os
from pathlib import Path

import uvicorn

BACKEND_DIR = Path(__file__).resolve().parent

if __name__ == "__main__":
    uvicorn.run(
        "backend.main:app",
        host="127.0.0.1",
        port=int(os.environ.get("PORT", "8000")),
        reload=True,
        reload_dirs=[str(BACKEND_DIR)],
        reload_excludes=[str(BACKEND_DIR / ".venv"), str(BACKEND_DIR / "model_artifacts")],
    )
