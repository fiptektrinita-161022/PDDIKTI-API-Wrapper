"""Vercel serverless entrypoint for pddiktiaw.

Vercel Python functions expose a module-level `app` (WSGI/ASGI callable).
FastAPI's ASGI app is re-exported here; Vercel wraps it.
See https://vercel.com/docs/functions/serverless-functions/runtimes/python
"""
from pddiktiaw import app as asgi_app

# Vercel expects a module-level `app` callable.
app = asgi_app

class StripApiPrefix:
    """Middleware untuk menghapus prefix /api dari path."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = scope.get("path") or ""
            if path == "/api" or path.startswith("/api/"):
                new_path = path[4:] or "/"
                scope = dict(scope)
                scope["path"] = new_path
                if "raw_path" in scope:
                    scope["raw_path"] = new_path.encode("utf-8")
        await self.app(scope, receive, send)

# Bungkus aplikasi FastAPI yang sudah ada
app = StripApiPrefix(app)
