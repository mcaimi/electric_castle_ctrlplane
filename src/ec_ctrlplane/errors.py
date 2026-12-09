"""Error responses in the electric_castle envelope."""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse


def error_response(status: int, code: str, message: str, **details: Any) -> JSONResponse:
    """Error in the same envelope electric_castle uses."""
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, "details": details}},
    )
