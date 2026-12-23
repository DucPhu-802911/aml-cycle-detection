"""Response headers for every API answer, and which sites may call the API from a browser."""
from __future__ import annotations

import os

from fastapi.middleware.cors import CORSMiddleware

# The monitoring pages that call /api/v1 (production, and `npm run dev` / `npm run preview`).
V1_DEFAULT_ORIGINS = "https://aml-cycle-web.onrender.com,http://localhost:5173,http://localhost:4173"
SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"strict-transport-security", b"max-age=31536000"),  # browsers ignore it on plain http
]


def _origins(name: str, default: str) -> list[str]:
    raw = os.environ.get(name, "").strip() or default
    return [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]


class CorsByPath:
    """The public research API answers any site (CORS_ORIGINS, default *); /api/v1 holds tenant data and
    answers only its own web app (AML_V1_CORS_ORIGINS). Servers calling with an API key send no Origin."""

    def __init__(self, app):
        common = {"allow_methods": ["GET", "POST", "OPTIONS"], "allow_headers": ["*"]}
        self.public = CORSMiddleware(app, allow_origins=_origins("CORS_ORIGINS", "*"), **common)
        self.v1 = CORSMiddleware(app, allow_origins=_origins("AML_V1_CORS_ORIGINS", V1_DEFAULT_ORIGINS), **common)

    async def __call__(self, scope, receive, send):
        v1 = scope["type"] == "http" and scope["path"].startswith("/api/v1/")
        await (self.v1 if v1 else self.public)(scope, receive, send)


class SecurityHeaders:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def with_headers(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), *SECURITY_HEADERS]}
            await send(message)

        await self.app(scope, receive, with_headers if scope["type"] == "http" else send)
