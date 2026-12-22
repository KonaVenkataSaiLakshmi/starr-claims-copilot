"""Vercel entry point: the whole application is one ASGI app, served for every route (see vercel.json)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.main import create_app  # noqa: E402

app = create_app(start_worker=False)      # no background threads on serverless: polls drive the queue (DRIVE_ON_POLL)
