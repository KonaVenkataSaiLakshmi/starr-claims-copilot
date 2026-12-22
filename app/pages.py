"""Serve a page image. Page JPEGs are a cache of something regenerable, so a missing one (expired by retention,
or never uploaded) is re-rendered from the immutable original on demand and stored again."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from .ocr import render_one_page
from .storage import BlobNotFound, jpeg_of, materialize


class PageGone(Exception):
    """The original has been purged under the retention policy: the page can no longer be shown."""


def page_jpeg(ctx, claim_id: str, idx: int) -> bytes:
    rows = [p for p in ctx.repo.get_pages(claim_id) if p["idx"] == idx]
    if not rows:
        raise KeyError("page not found")
    p = rows[0]
    try:
        return ctx.blobs.get_bytes(p["image_key"])
    except (BlobNotFound, TypeError):
        pass
    tmp = Path(tempfile.mkdtemp(prefix="rerender-", dir=ctx.settings.scratch_dir))
    try:
        try:
            src = materialize(ctx.blobs, p["src_ref"], tmp)
        except BlobNotFound:
            raise PageGone(claim_id) from None
        png = render_one_page(src, int(p["src_page"] or 1), tmp / "r", ctx.settings.ocr_dpi)
        data = jpeg_of(png, ctx.settings.page_jpeg_quality)
        ctx.blobs.put_bytes(p["image_key"], data, "image/jpeg")
        return data
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
