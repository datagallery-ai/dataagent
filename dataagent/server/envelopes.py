from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException


class ApiError(HTTPException):
    """An HTTP failure with a stable product error code."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(status_code, detail=message)
        self.code = code


def success(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse({"success": True, "data": data}, status_code=status_code)


def error(code: str, message: str, status_code: int, diagnostics: Any = None) -> JSONResponse:
    return JSONResponse(
        {
            "success": False,
            "error": {
                "code": code,
                "message": message,
                **({"diagnostics": diagnostics} if diagnostics else {}),
            },
        },
        status_code=status_code,
    )


_STATUS_CODES = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "RESOURCE_NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    415: "UNSUPPORTED_FILE_TYPE",
    422: "BAD_REQUEST",
    429: "RATE_LIMITED",
}


# Starlette's router raises these for unknown paths and wrong methods.
_ROUTER_MESSAGES = {
    (404, "Not Found"): "Route not found.",
    (405, "Method Not Allowed"): "Method not allowed.",
}


def error_code(status_code: int) -> str:
    """Envelope code for a bare HTTP status."""
    if status_code >= 500:
        return "INTERNAL_ERROR"
    return _STATUS_CODES.get(status_code, "BAD_REQUEST")


def register_error_handlers(app: FastAPI) -> None:
    """Render HTTPException and request validation errors as the error envelope."""

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        message = _ROUTER_MESSAGES.get((exc.status_code, exc.detail), str(exc.detail))
        code = exc.code if isinstance(exc, ApiError) else error_code(exc.status_code)
        response = error(code, message, exc.status_code)
        if exc.headers:
            response.headers.update(exc.headers)
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        location = ".".join(str(part) for part in first.get("loc", ()))
        message = first.get("msg", "Invalid request")
        diagnostics = [
            {
                "path": ".".join(str(part) for part in item.get("loc", ())),
                "message": item.get("msg", "Invalid request"),
            }
            for item in exc.errors()
        ]
        return error(
            "BAD_REQUEST",
            f"{location}: {message}" if location else message,
            422,
            diagnostics,
        )
