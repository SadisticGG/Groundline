"""Serves the built console and widget (see web/)."""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

_CONSOLE_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:;"
    " font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self';"
    " frame-ancestors 'none'"
)


class _Console(StaticFiles):
    async def get_response(self, path: str, scope: object) -> Response:
        response = await super().get_response(path, scope)  # type: ignore[arg-type]
        response.headers["Content-Security-Policy"] = _CONSOLE_POLICY
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        # Names of assets change with their content, the page keeps its name.
        fixed = not path.startswith("assets")
        response.headers["Cache-Control"] = "no-cache" if fixed else "max-age=31536000, immutable"
        return response


def mount_web(app: FastAPI, folder: Path) -> None:
    @app.get("/widget.js", include_in_schema=False)
    async def widget(_: Request) -> FileResponse:
        return FileResponse(
            folder / "widget.js",
            media_type="text/javascript",
            headers={
                "Cache-Control": "max-age=300",
                "X-Content-Type-Options": "nosniff",
                "Cross-Origin-Resource-Policy": "cross-origin",
            },
        )

    app.mount("/console", _Console(directory=folder / "console", html=True), name="console")
