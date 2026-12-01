"""Serve the same-origin v2 review workspace and its packaged assets."""

from pathlib import Path

from fastapi.responses import FileResponse


_WEB = Path(__file__).with_name("web")
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def mount(app):
    @app.get("/review", include_in_schema=False)
    def review():
        return FileResponse(_WEB / "review.html", media_type="text/html", headers=_HEADERS)

    @app.get("/review.css", include_in_schema=False)
    def stylesheet():
        return FileResponse(_WEB / "review.css", media_type="text/css", headers=_HEADERS)

    @app.get("/review.js", include_in_schema=False)
    def script():
        return FileResponse(_WEB / "review.js", media_type="text/javascript", headers=_HEADERS)
