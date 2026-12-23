"""Word, Excel and text files to PDF without LibreOffice, for hosts that cannot install it (Vercel).

Reads the text, tables and pasted pictures and draws them on plain A4 pages, which then go through the same reader as any scan.
The look of the original is not kept. The built-in font has Latin letters only, so a file in another script is refused, not garbled."""
from __future__ import annotations

import io
import posixpath
import re
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

W, H, MARGIN, SIZE, LEAD = 1654, 2339, 110, 28, 44            # A4 at 200 dpi
MAX_UNPACKED, MAX_PAGES = 100 * 1024 * 1024, 40
REFUSED = "this file can't be converted on this server; please send it as a PDF or a photo"


class CannotConvert(RuntimeError):
    pass


def _xml(z: zipfile.ZipFile, name: str):
    from lxml import etree
    return etree.fromstring(z.read(name), etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False))


def _local(el) -> str:
    return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""


def _attr(el, name: str) -> str | None:
    return next((v for k, v in el.attrib.items() if k.rsplit("}", 1)[-1] == name), None)


def _rels(z: zipfile.ZipFile, part: str) -> dict[str, str]:
    base, name = posixpath.split(part)
    path = f"{base}/_rels/{name}.rels"
    if path not in z.namelist():
        return {}
    return {r.get("Id"): (r.get("Target").lstrip("/") if r.get("Target", "").startswith("/") else posixpath.normpath(posixpath.join(base, r.get("Target", ""))))
            for r in _xml(z, path) if r.get("TargetMode") != "External"}


# Blocks: ("text", str) | ("row", [cells]) | ("image", bytes) | ("page", None)
def _docx(z: zipfile.ZipFile) -> list[tuple]:
    part, rels = "word/document.xml", _rels(z, "word/document.xml")

    def text(el) -> str:
        out = []
        for n in el.iter():
            t = _local(n)
            if t == "t":
                out.append(n.text or "")
            elif t == "tab":
                out.append("    ")
            elif t in ("br", "cr"):
                out.append("\n")
        return "".join(out)

    def walk(parent) -> list[tuple]:
        out: list[tuple] = []
        for el in parent:
            t = _local(el)
            if t == "p":
                out.append(("text", text(el)))
            elif t == "tbl":
                for tr in (r for r in el.iter() if _local(r) == "tr"):
                    out.append(("row", [" ".join(text(p) for p in tc.iter() if _local(p) == "p").strip() for tc in tr if _local(tc) == "tc"]))
            elif t in ("sdt", "sdtContent"):
                out += walk(el)
                continue
            for pic in (n for n in el.iter() if _local(n) == "blip"):
                target = rels.get(_attr(pic, "embed") or "")
                if target in z.namelist():
                    out.append(("image", z.read(target)))
        return out
    return walk(next(e for e in _xml(z, part) if _local(e) == "body"))


def _xlsx(z: zipfile.ZipFile) -> list[tuple]:
    names = z.namelist()
    shared = ["".join(t.text or "" for t in si.iter() if _local(t) == "t") for si in _xml(z, "xl/sharedStrings.xml")] if "xl/sharedStrings.xml" in names else []
    dates: list[bool] = []                                      # by cell style: is the number a date?
    if "xl/styles.xml" in names:
        root = _xml(z, "xl/styles.xml")
        custom = {int(n.get("numFmtId")): re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", n.get("formatCode", "")) for n in root.iter() if _local(n) == "numFmt"}
        for xf in next((e for e in root if _local(e) == "cellXfs"), []):
            f = int(xf.get("numFmtId", 0))
            dates.append(14 <= f <= 17 or f == 22 or bool(re.search(r"[dy]", custom.get(f, ""), re.I)))
    wb = _xml(z, "xl/workbook.xml")
    epoch = datetime(1904, 1, 1) if any(_local(e) == "workbookPr" and e.get("date1904") in ("1", "true") for e in wb) else datetime(1899, 12, 30)
    rels, out = _rels(z, "xl/workbook.xml"), []
    for sheet in (s for s in wb.iter() if _local(s) == "sheet" and s.get("state", "visible") == "visible"):
        path = rels.get(_attr(sheet, "id") or "")
        if path not in names:
            continue
        if out:
            out.append(("page", None))
        for row in (r for r in _xml(z, path).iter() if _local(r) == "row"):
            cells: dict[int, str] = {}
            for c in row:
                kind, v = c.get("t"), next((x.text for x in c if _local(x) == "v"), None)
                if kind == "inlineStr":
                    v = "".join(t.text or "" for t in c.iter() if _local(t) == "t")
                elif v is not None and kind == "s":
                    v = shared[int(v)]
                elif v is not None and kind in (None, "n"):
                    n, s = float(v), int(c.get("s", 0))
                    v = ((epoch + timedelta(days=n)).strftime("%d-%m-%Y") if s < len(dates) and dates[s] and n >= 1 else f"{n:.2f}".rstrip("0").rstrip("."))
                if v:
                    col = 0
                    for ch in re.match(r"[A-Z]*", c.get("r", "")).group():
                        col = col * 26 + ord(ch) - 64
                    cells[col or len(cells) + 1] = str(v)
            if cells:
                out.append(("row", [cells.get(i, "") for i in range(min(cells), min(max(cells), min(cells) + 11) + 1)]))
    return out


def _draw(blocks: list[tuple], out: Path) -> None:
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.load_default(SIZE)
    pages: list = []
    y = H

    def page():
        nonlocal y
        if len(pages) >= MAX_PAGES:
            raise CannotConvert(f"more than {MAX_PAGES} pages; please split the file")
        pages.append(Image.new("RGB", (W, H), "white"))
        y = MARGIN

    def wrap(s: str, width: float) -> list[str]:
        lines = []
        for part in s.split("\n"):
            cur = ""
            for word in part.split(" "):
                while font.getlength(word) > width:             # a word longer than the line is cut
                    n = max(1, int(len(word) * width / font.getlength(word)) - 1)
                    lines += [cur] * bool(cur) + [word[:n]]
                    cur, word = "", word[n:]
                if cur and font.getlength(cur + " " + word) > width:
                    lines.append(cur)
                    cur = word
                else:
                    cur = f"{cur} {word}" if cur else word
            lines.append(cur)
        return lines

    for kind, v in blocks:
        if kind == "page":
            y = H
        elif kind == "image":
            try:
                im = Image.open(io.BytesIO(v)).convert("RGB")
            except Exception:
                raise CannotConvert("a picture inside this file can't be read; please send it as a PDF or a photo") from None
            if min(im.size) < 200:                              # a logo or a bullet
                continue
            page()
            k = min((W - 40) / im.width, (H - 40) / im.height)
            im = im.resize((max(1, int(im.width * k)), max(1, int(im.height * k))))
            pages[-1].paste(im, ((W - im.width) // 2, 20))
            y = H                                               # a picture has its page to itself
        else:
            cells = [c.replace("₹", "Rs. ").translate({0x2013: "-", 0x2014: "-", 0x2018: "'", 0x2019: "'", 0x201c: '"', 0x201d: '"', 0xa0: " ", 0x2022: "-", 0x200b: None})
                     for c in (v if kind == "row" else [v])]
            if any(ord(ch) > 0xFF for c in cells for ch in c):
                raise CannotConvert(REFUSED)
            step = (W - 2 * MARGIN) / max(1, len(cells))
            cols = [wrap(c, step - 16) for c in cells]
            for i in range(max(len(c) for c in cols)):
                if y + LEAD > H - MARGIN:
                    page()
                d = ImageDraw.Draw(pages[-1])
                for j, c in enumerate(cols):
                    if i < len(c) and c[i]:
                        d.text((MARGIN + j * step, y), c[i], fill="black", font=font)
                y += LEAD
    if not pages:
        raise CannotConvert("I found no text in this file")
    pages[0].save(out, "PDF", resolution=200, save_all=True, append_images=pages[1:])


def to_pdf(src: Path, out: Path) -> Path:
    ext = src.suffix.lower()
    if ext == ".txt":
        raw = src.read_bytes()
        try:
            text = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", "replace")
        blocks = [("text", ln.expandtabs(4)) for ln in text.splitlines()] if text.strip() else []
    elif ext in (".docx", ".xlsx"):
        try:
            with zipfile.ZipFile(src) as z:
                if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
                    raise CannotConvert("this file is too large when unpacked")
                blocks = _docx(z) if ext == ".docx" else _xlsx(z)
        except CannotConvert:
            raise
        except Exception:
            raise CannotConvert("this file is damaged or password-protected") from None
        if not any(v and (kind == "image" or "".join(v).strip()) for kind, v in blocks):
            blocks = []
    else:
        raise CannotConvert(REFUSED)
    _draw(blocks, out)
    return out
