"""CloudDrop: share photos, voice notes and files through a short room code.

Two ways to use a room:
  - Move files between your own devices: start a room on one, scan its QR code
    on the other, and anything uploaded shows up on both.
  - Run a live wall at an event: put /w/<CODE> on a big screen; guests scan the
    QR code and their photos and voice notes appear on the screen within seconds.

Files live in S3 (when BUCKET_NAME is set) or in a folder on this computer, and
are deleted automatically after 24 hours.

Whoever starts a room gets a host key (kept in that browser). Only the host can
delete files, so a guest cannot remove other people's photos from the wall.

Endpoints
  GET    /                                  home page: start a room or a wall, or join one
  GET    /r/{code}                          room page (upload, record, list)
  GET    /w/{code}                          live wall for a big screen
  GET    /r/{code}/qr.svg                   QR code that opens the room
  GET    /health                            liveness (no dependencies)
  GET    /ready                             readiness (can we reach the storage?)
  POST   /api/rooms                         create a room: code and host key
  GET    /api/rooms/{code}/files            list the room's files, newest first
  POST   /api/rooms/{code}/files            upload a file (multipart "file", optional "caption")
  GET    /api/rooms/{code}/files/{id}       302 to the file (?inline=1 to show instead of save)
  DELETE /api/rooms/{code}/files/{id}       delete a file (header X-Host-Key)
  GET    /api/rooms/{code}/raw/{id}         the file itself, when stored on this computer
"""

import hashlib
import hmac
import html
import io
import logging
import mimetypes
import os
import secrets
import socket
from functools import lru_cache
from pathlib import Path

import segno
from fastapi import Depends, FastAPI, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)

from app.photos import clean_photo
from app.storage import (
    AUDIO_EXTENSIONS,
    FileStore,
    LocalStore,
    StoreFull,
    extension,
    is_image,
    is_valid_file_id,
    is_valid_room,
    new_room_code,
)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
)
log = logging.getLogger("clouddrop")

MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", 10 * 1024 * 1024))
# Files on this computer are shown in the page only if they are pictures or
# sound. Anything else (HTML, SVG, scripts) is always downloaded, never opened,
# so an upload cannot run code on this site.
INLINE_EXTENSIONS = {"jpg", "jpeg", "png", "gif", "webp", "avif", "heic"} | AUDIO_EXTENSIONS

app = FastAPI(title="CloudDrop")


@lru_cache
def get_store() -> FileStore | LocalStore:
    bucket = os.environ.get("BUCKET_NAME")
    if bucket:
        return FileStore(bucket=bucket, region=os.environ.get("AWS_REGION", "us-east-2"))
    root = os.environ.get("DATA_DIR", "data")
    log.info("BUCKET_NAME not set: storing files in %s on this computer", os.path.abspath(root))
    return LocalStore(root, max_bytes=int(os.environ.get("MAX_STORED_BYTES", 0)))


@lru_cache
def get_secret() -> bytes:
    """The key that host keys are made from. Set CLOUDDROP_SECRET on servers;
    on a laptop one is made once and kept in the data folder."""
    if os.environ.get("CLOUDDROP_SECRET"):
        return os.environ["CLOUDDROP_SECRET"].encode()
    store = get_store()
    if isinstance(store, LocalStore):
        path = store.root / ".secret"
        if not path.exists():
            path.write_text(secrets.token_hex(32))
            path.chmod(0o600)
        return path.read_text().strip().encode()
    log.warning("CLOUDDROP_SECRET not set: host keys stop working when the service restarts")
    return secrets.token_bytes(32)


def host_key(room: str, secret: bytes) -> str:
    return hmac.new(secret, room.encode(), hashlib.sha256).hexdigest()[:32]


def checked_room(code: str) -> str:
    code = code.upper()
    if not is_valid_room(code):
        raise HTTPException(status_code=404, detail="room not found")
    return code


def checked_file_id(file_id: str) -> str:
    if not is_valid_file_id(file_id):
        raise HTTPException(status_code=400, detail="invalid file id")
    return file_id


@app.get("/health")
def health():
    return {"status": "ok", "host": socket.gethostname()}


@app.get("/ready")
def ready(store=Depends(get_store)):
    if not store.ping():
        return JSONResponse(status_code=503, content={"status": "storage unavailable"})
    return {"status": "ready"}


@app.post("/api/rooms", status_code=201)
def create_room(secret: bytes = Depends(get_secret)):
    code = new_room_code()
    return {"code": code, "host_key": host_key(code, secret)}


@app.get("/api/rooms/{code}/files")
def list_files(code: str, store=Depends(get_store)):
    room = checked_room(code)
    files = []
    for f in store.list(room):
        link = f"/api/rooms/{room}/files/{f.id}"
        item = f.__dict__ | {"download": link}
        if f.is_image or f.is_audio:
            # A stable link that is turned into a fresh signed URL on every request,
            # so a wall left open for hours can still play an old voice note.
            item["preview"] = link + "?inline=1"
        files.append(item)
    return files


@app.post("/api/rooms/{code}/files", status_code=201)
async def upload_file(
    code: str, file: UploadFile, caption: str = Form(""), store=Depends(get_store)
):
    room = checked_room(code)
    # Read one byte past the limit so we can reject oversize uploads without
    # trusting the client's Content-Length header.
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) == 0:
        raise HTTPException(status_code=400, detail="empty file")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="file too large (max 10 MB)")
    if is_image(file.filename or ""):
        data = clean_photo(data)      # guests share the picture, not where it was taken
    try:
        stored = store.put(room, file.filename or "file", data, file.content_type, caption)
    except StoreFull:
        raise HTTPException(status_code=507, detail="storage is full, try again later")
    log.info("uploaded room=%s id=%s bytes=%d", room, stored.id, stored.size)
    return stored.__dict__


@app.get("/api/rooms/{code}/files/{file_id:path}")
def download_file(code: str, file_id: str, inline: bool = False, store=Depends(get_store)):
    room, file_id = checked_room(code), checked_file_id(file_id)
    if not store.exists(room, file_id):
        raise HTTPException(status_code=404, detail="not found")
    return RedirectResponse(store.download_url(room, file_id, attachment=not inline), status_code=302)


@app.get("/api/rooms/{code}/raw/{file_id:path}")
def raw_file(code: str, file_id: str, download: bool = False, store=Depends(get_store)):
    room, file_id = checked_room(code), checked_file_id(file_id)
    if not getattr(store, "local", False) or not store.exists(room, file_id):
        raise HTTPException(status_code=404, detail="not found")
    name = file_id.split("/", 1)[-1]
    show = not download and extension(name) in INLINE_EXTENSIONS
    # The type comes from the file name, never from what the uploader claimed.
    media_type = (mimetypes.guess_type(name)[0] or "application/octet-stream") if show else None
    if show and extension(name) == "webm":
        media_type = "audio/webm"
    if show and extension(name) == "heic":
        media_type = "image/heic"      # iPhone photos; Python's own list may not know them
    headers = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"}
    return FileResponse(
        store.path(room, file_id),
        media_type=media_type or "application/octet-stream",
        filename=name,
        content_disposition_type="inline" if show else "attachment",
        headers=headers,
    )


@app.delete("/api/rooms/{code}/files/{file_id:path}", status_code=204)
def delete_file(
    code: str,
    file_id: str,
    x_host_key: str = Header(""),
    store=Depends(get_store),
    secret: bytes = Depends(get_secret),
):
    room, file_id = checked_room(code), checked_file_id(file_id)
    if not hmac.compare_digest(x_host_key, host_key(room, secret)):
        raise HTTPException(status_code=403, detail="only the host can delete files")
    if not store.exists(room, file_id):
        raise HTTPException(status_code=404, detail="not found")
    store.delete(room, file_id)
    log.info("deleted room=%s id=%s", room, file_id)


@app.get("/", response_class=HTMLResponse)
def home():
    return page(HOME)


@app.get("/r/{code}", response_class=HTMLResponse)
def room_page(code: str):
    room = checked_room(code)
    if room != code:
        return RedirectResponse(f"/r/{room}", status_code=307)
    return page(ROOM.replace("{{CODE}}", room))


@app.get("/w/{code}", response_class=HTMLResponse)
def wall_page(code: str, request: Request):
    room = checked_room(code)
    if room != code:
        return RedirectResponse(f"/w/{room}", status_code=307)
    link = f"{request.base_url}r/{room}"
    shown = link.split("://", 1)[-1]
    return WALL.replace("{{CODE}}", room).replace("{{LINK}}", html.escape(shown))


@app.get("/r/{code}/qr.svg")
def room_qr(code: str, request: Request, dark: bool = False):
    room = checked_room(code)
    url = f"{request.base_url}r/{room}"
    buf = io.BytesIO()
    segno.make(url, error="m").save(
        buf, kind="svg", scale=6, border=2, xmldecl=False,
        dark="#ffffff" if dark else "#000000", light=None if dark else "#ffffff",
    )
    return Response(buf.getvalue(), media_type="image/svg+xml")


def page(body: str) -> str:
    return LAYOUT.replace("{{BODY}}", body).replace(
        "{{HOST}}", html.escape(socket.gethostname())
    )


STATIC = Path(__file__).parent / "pages"
LAYOUT = (STATIC / "layout.html").read_text()
HOME = (STATIC / "home.html").read_text()
ROOM = (STATIC / "room.html").read_text()
WALL = (STATIC / "wall.html").read_text()
