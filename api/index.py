"""Vercel serverless entrypoint for pddiktiaw.

Vercel Python functions expose a module-level `app` (WSGI/ASGI callable).
FastAPI's ASGI app is re-exported here; Vercel wraps it.
See https://vercel.com/docs/functions/serverless-functions/runtimes/python
"""

from pddiktiaw import app as asgi_app


class RestoreApiPrefixMiddleware:
    """
    Vercel memasang fungsi serverless di folder `api/` pada prefix `/api`.
    Akibatnya Vercel memotong `/api` dari scope['path'] sebelum masuk ke ASGI,
    sehingga `/api/v1/health` diterima FastAPI sebagai `/v1/health`.

    Padahal rute pddiktiaw didefinisikan dengan prefix `/api/v1/...`.
    Middleware ini mengembalikan prefix `/api` untuk rute API, tanpa mengganggu
    `/`, `/docs`, `/redoc`, dan `/openapi.json`.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = scope.get("path") or "/"

            # Rute yang tidak perlu prefix /api
            passthrough = (
                path == "/"
                or path in ("/docs", "/redoc", "/openapi.json", "/favicon.ico")
                or path.startswith("/docs/")
                or path.startswith("/redoc/")
            )

            # Jika path sudah diawali /api, biarkan apa adanya
            has_api_prefix = (path == "/api" or path.startswith("/api/"))

            if not passthrough and not has_api_prefix:
                new_path = "/api" + (path if path.startswith("/") else "/" + path)
                scope = dict(scope)
                scope["path"] = new_path
                if "raw_path" in scope:
                    scope["raw_path"] = new_path.encode("utf-8")

        await self.app(scope, receive, send)


# Bungkus aplikasi FastAPI agar rute /api/v1/... kembali dikenali
app = RestoreApiPrefixMiddleware(asgi_app)
