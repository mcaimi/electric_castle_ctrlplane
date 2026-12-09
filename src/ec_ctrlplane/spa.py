"""Serve the built web UI with an SPA index.html fallback."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from ec_ctrlplane.errors import error_response


def mount_spa(app: FastAPI, static_dir: Path | None) -> None:
    root = static_dir.resolve() if static_dir is not None else None
    if root is not None and (root / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=root / "assets"), name="assets")

    # Sync on purpose: FastAPI runs it in a thread pool, so the filesystem checks don't block.
    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str) -> Response:
        if path.startswith("ui-api/"):
            return error_response(404, "not_found", f"no route for /{path}")
        if root is None:
            return error_response(
                503, "ui_not_configured", "no web UI configured (set server.ui_dir)"
            )
        candidate = (root / path).resolve()
        if path and candidate.is_relative_to(root) and candidate.is_file():
            return FileResponse(candidate)
        index = root / "index.html"
        if index.is_file():
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        return error_response(
            503,
            "ui_not_built",
            f"no index.html in {root} (run `npm run build` in electric_castle_ui/web)",
        )
