"""The keepsake: a whole room in one zip file, to keep after the room is gone.

Inside is every file, numbered oldest first so two "IMG_0001.jpg" never clash,
and album.html, a page that shows the photos with their captions and plays the
voice notes. It needs no internet and no CloudDrop: open it from the folder.

Files are added one at a time to a temporary file on disk, so a big room does
not have to fit in memory.
"""

import html
import os
import tempfile
import zipfile
from datetime import datetime, timezone
from typing import Callable

from app.storage import StoredFile, extension

ALREADY_SQUEEZED = {"jpg", "jpeg", "png", "gif", "webp", "heic", "avif", "webm", "ogg",
                    "oga", "m4a", "mp3", "aac", "mp4", "mov", "zip"}


def zip_name(number: int, f: StoredFile) -> str:
    return f"files/{number:03d}-{f.name}"


def album_html(title: str, room: str, items: list[tuple[str, StoredFile]], made: datetime) -> str:
    cards = []
    for path, f in items:
        src = html.escape(path, quote=True)
        when = html.escape(f.last_modified, quote=True)
        if f.is_image:
            body = (f'<img src="{src}" alt="{html.escape(f.caption or f.name, quote=True)}" loading="lazy" '
                    f'onerror="this.outerHTML=\'<a class=file href=&quot;{src}&quot;>Open photo</a>\'">')
        elif f.is_audio:
            body = f'<div class="voice">Voice note</div><audio controls preload="none" src="{src}"></audio>'
        else:
            body = f'<a class="file" href="{src}">{html.escape(f.name)}</a>'
        cap = f'<figcaption>{html.escape(f.caption)}</figcaption>' if f.caption else ""
        cards.append(f'<figure>{body}{cap}<time datetime="{when}">{when}</time></figure>')
    photos = sum(1 for _, f in items if f.is_image)
    notes = sum(1 for _, f in items if f.is_audio)
    others = len(items) - photos - notes
    counts = [f"{photos} photo{'s' * (photos != 1)}", f"{notes} voice note{'s' * (notes != 1)}"]
    if others:
        counts.append(f"{others} other file{'s' * (others != 1)}")
    heading = html.escape(title or f"CloudDrop room {room}")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{heading}</title>
<style>
  body {{ margin:0; background:#0f1220; color:#eef0f8; font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif; }}
  header {{ padding:48px 24px 16px; max-width:1200px; margin:0 auto; }}
  h1 {{ margin:0; font-size:clamp(28px,4vw,44px); letter-spacing:-.02em; }}
  .sub {{ color:#9aa1b8; }}
  main {{ columns:3 280px; column-gap:18px; padding:16px 24px 48px; max-width:1200px; margin:0 auto; }}
  figure {{ break-inside:avoid; margin:0 0 18px; background:#181c2e; border:1px solid #2a3046;
            border-radius:14px; overflow:hidden; }}
  img {{ width:100%; display:block; }}
  figcaption {{ padding:10px 14px 0; font-size:17px; }}
  figure time {{ display:block; padding:4px 14px 12px; color:#9aa1b8; font-size:13px; }}
  .voice {{ padding:16px 14px 0; font-weight:600; }}
  audio {{ width:calc(100% - 28px); margin:10px 14px 0; }}
  .file {{ display:block; padding:16px 14px 0; color:#a9a4ff; word-break:break-all; }}
  footer {{ text-align:center; color:#9aa1b8; font-size:13px; padding:0 0 32px; }}
</style></head>
<body>
<header><h1>{heading}</h1>
<p class="sub">{" · ".join(counts)} · saved <time class="made" datetime="{made.isoformat()}">{made.strftime("%d %B %Y")}</time></p></header>
<main>
{chr(10).join(cards)}
</main>
<footer>Saved from CloudDrop room {html.escape(room)}. Everything is in the files folder next to this page.</footer>
<script>
  for (const t of document.querySelectorAll("figure time"))
    t.textContent = new Date(t.dateTime).toLocaleString([], {{ dateStyle: "medium", timeStyle: "short" }});
  for (const t of document.querySelectorAll("time.made"))
    t.textContent = new Date(t.dateTime).toLocaleDateString([], {{ dateStyle: "long" }});
</script>
</body></html>
"""


def build(room: str, title: str, files: list[StoredFile], read: Callable[[str], bytes]) -> str:
    """Write the keepsake zip to a temporary file and return its path (the caller deletes it)."""
    oldest_first = sorted(files, key=lambda f: f.last_modified)
    folder = f"CloudDrop-{room}/"
    fd, path = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    items = []
    try:
        with zipfile.ZipFile(path, "w") as z:
            for number, f in enumerate(oldest_first, 1):
                name = zip_name(number, f)
                method = zipfile.ZIP_STORED if extension(f.name) in ALREADY_SQUEEZED else zipfile.ZIP_DEFLATED
                z.writestr(folder + name, read(f.id), compress_type=method)
                items.append((name, f))
            made = datetime.now(timezone.utc)
            z.writestr(folder + "album.html", album_html(title, room, items, made),
                       compress_type=zipfile.ZIP_DEFLATED)
    except BaseException:
        os.unlink(path)
        raise
    return path
