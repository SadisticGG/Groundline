"""The website of the demo shop: how a site puts the widget on its pages.

The interesting part is `session`. The site knows who is signed in, so its
backend opens the conversation with the API token and gives the browser only
the token of that conversation. The browser never says who the customer is.
"""

import html
import os
import secrets
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

API = os.environ.get("GROUNDLINE_URL", "http://127.0.0.1:8090")
PUBLIC = os.environ.get("GROUNDLINE_PUBLIC_URL", "http://localhost:8090")
TOKEN = os.environ["GROUNDLINE_API_TOKEN"]
HTTPS = PUBLIC.startswith("https:")
BOT = os.environ.get("TELEGRAM_BOT", "")
COOKIE = "voltra_session"
PAGE = (Path(__file__).parent / "page.html").read_text("utf-8")

# Session -> customer and the token of their conversation. A real shop has accounts and a database.
signed_in: dict[str, tuple[str, str | None]] = {}
MAX_SESSIONS = 10_000


async def call(path: str, customer_id: str) -> dict[str, str]:
    async with httpx.AsyncClient(base_url=API) as api:
        response = await api.post(
            path,
            json={"customer_id": customer_id},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        response.raise_for_status()
        return dict(response.json())


async def page(request: Request) -> HTMLResponse:
    known = request.cookies.get(COOKIE) in signed_in
    account = (
        '<span>Анна</span><form method="post" action="/sign-out"><button>Выйти</button></form>'
        if known
        else '<form method="post" action="/sign-in"><button>Войти как Анна</button></form>'
    )
    if known and BOT:
        account = '<a href="/telegram">Продолжить в Telegram</a>' + account
    return HTMLResponse(
        PAGE.replace("{{account}}", account).replace("{{groundline}}", html.escape(PUBLIC))
    )


async def sign_in(_: Request) -> RedirectResponse:
    """No password: every guest becomes an Anna of their own, with the same orders."""
    if len(signed_in) >= MAX_SESSIONS:
        signed_in.pop(next(iter(signed_in)))
    session = secrets.token_urlsafe(32)
    signed_in[session] = (f"guest-{secrets.token_hex(4)}", None)
    response = RedirectResponse("/", 303)
    response.set_cookie(COOKIE, session, httponly=True, samesite="lax", secure=HTTPS)
    return response


async def sign_out(request: Request) -> RedirectResponse:
    signed_in.pop(request.cookies.get(COOKIE, ""), None)
    response = RedirectResponse("/", 303)
    response.delete_cookie(COOKIE)
    return response


async def session(request: Request) -> Response:
    """What the widget asks for: the conversation of the signed-in customer, or nothing."""
    id = request.cookies.get(COOKIE, "")
    if id not in signed_in:
        return Response(status_code=204)
    customer, token = signed_in[id]
    token = token or (await call("/v1/conversations", customer))["token"]
    signed_in[id] = (customer, token)
    return JSONResponse({"token": token})


async def telegram(request: Request) -> RedirectResponse:
    id = request.cookies.get(COOKIE, "")
    if id not in signed_in or not BOT:
        return RedirectResponse("/", 303)
    code = (await call("/v1/telegram-links", signed_in[id][0]))["code"]
    return RedirectResponse(f"https://t.me/{BOT}?start={code}", 303)


app = Starlette(
    routes=[
        Route("/", page),
        Route("/sign-in", sign_in, methods=["POST"]),
        Route("/sign-out", sign_out, methods=["POST"]),
        Route("/support-session", session, methods=["POST"]),
        Route("/telegram", telegram),
    ]
)

if __name__ == "__main__":
    uvicorn.run(app, host=os.environ.get("SITE_HOST", "127.0.0.1"), port=8091, log_level="warning")
