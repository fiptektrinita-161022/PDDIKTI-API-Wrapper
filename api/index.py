"""Vercel serverless entrypoint for pddiktiaw.

Vercel Python functions expose a module-level `app` (WSGI/ASGI callable).
FastAPI's ASGI app is re-exported here; Vercel wraps it.
See https://vercel.com/docs/functions/serverless-functions/runtimes/python
"""
from pddiktiaw import app as asgi_app

# Vercel expects a module-level `app` callable.
app = asgi_app
