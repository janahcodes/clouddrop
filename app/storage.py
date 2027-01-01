"""Where uploaded files live: an S3 bucket in the cloud, or a folder on disk.

Every file belongs to a room and is stored under "rooms/<CODE>/<id>", where
<id> is "<uuid>/<safe-filename>". Files are deleted one day after upload: in
S3 by a lifecycle rule, on disk by a sweep, at most once a minute.

Both stores have the same methods, so the web service does not care which one
it talks to. With S3 the service never handles AWS keys: boto3 picks up
temporary credentials from the EC2 instance role (IMDSv2).
"""

import json
import os
import re
import secrets
import shutil
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote

import boto3
from botocore.exceptions import ClientError

# Room codes skip I, L, O, 0 and 1 so they are easy to read and type.
ROOM_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
ROOM_PATTERN = re.compile(r"^[A-HJKMNP-Z2-9]{6}$")
# File ids look like "<uuid>/<safe-filename>". Anything else is rejected so a
# caller cannot reach objects outside their room.
FILE_ID_PATTERN = re.compile(r"^[0-9a-f]{32}/[A-Za-z0-9._-]{1,128}$")
UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]")
IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "gif", "webp", "heic", "avif"}
# Voice notes: Chrome and Firefox record webm or ogg, Safari records mp4 audio.
AUDIO_EXTENSIONS = {"webm", "ogg", "oga", "m4a", "mp3", "wav", "aac"}
MAX_CAPTION = 140
LIFETIME_SECONDS = 24 * 3600
MAX_LISTED = 1000


@dataclass
class StoredFile:
    id: str
    name: str
    size: int
    last_modified: str
    is_image: bool
    is_audio: bool = False
    caption: str = ""


def new_room_code() -> str:
    return "".join(secrets.choice(ROOM_ALPHABET) for _ in range(6))


def is_valid_room(code: str) -> bool:
    return bool(ROOM_PATTERN.match(code))


def is_valid_file_id(file_id: str) -> bool:
    return bool(FILE_ID_PATTERN.match(file_id))


def safe_filename(name: str) -> str:
    """Strip directories and unsafe characters from a client-supplied name."""
    base = name.replace("\\", "/").split("/")[-1].strip()
    cleaned = UNSAFE_CHARS.sub("_", base).strip("._")
    cleaned = cleaned or "file"
    if len(cleaned) <= 128:
        return cleaned
    # Shorten the middle, not the end: without ".jpg" a photo would not count as a photo.
    stem, dot, ext = cleaned.rpartition(".")
    if dot and len(ext) <= 10:
        return stem[: 127 - len(ext)] + dot + ext
    return cleaned[:128]


def clean_caption(text: str | None) -> str:
    """One line of plain text, at most 140 characters, no control characters."""
    if not text:
        return ""
    text = "".join(" " if unicodedata.category(c).startswith("C") else c for c in text)
    return " ".join(text.split())[:MAX_CAPTION]


def extension(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def is_image(name: str) -> bool:
    return extension(name) in IMAGE_EXTENSIONS


def is_audio(name: str) -> bool:
    return extension(name) in AUDIO_EXTENSIONS


def describe(file_id: str, size: int, modified: datetime, caption: str) -> StoredFile:
    name = file_id.split("/", 1)[-1]
    return StoredFile(
        id=file_id,
        name=name,
        size=size,
        last_modified=modified.isoformat(),
        is_image=is_image(name),
        is_audio=is_audio(name),
        caption=caption,
    )


def newest_first(files: list[StoredFile], limit: int) -> list[StoredFile]:
    return sorted(files, key=lambda f: f.last_modified, reverse=True)[:limit]


class FileStore:
    """Files in a private S3 bucket. Captions ride along as object metadata."""

    local = False

    def __init__(self, bucket: str, region: str, client=None):
        self.bucket = bucket
        # Regional endpoint: presigned URLs built for the global endpoint get
        # redirected by S3 outside us-east-1, and the redirect breaks the signature.
        self.s3 = client or boto3.client(
            "s3", region_name=region, endpoint_url=f"https://s3.{region}.amazonaws.com"
        )
        # Captions never change, so each one is read once (one HEAD request per file).
        self._captions: dict[str, str] = {}

    @staticmethod
    def _prefix(room: str) -> str:
        return f"rooms/{room}/"

    def ping(self) -> bool:
        # A one-key listing rather than HeadBucket: the IAM role may only
        # list keys under "rooms/".
        try:
            self.s3.list_objects_v2(Bucket=self.bucket, Prefix="rooms/", MaxKeys=1)
            return True
        except ClientError:
            return False

    def put(
        self, room: str, filename: str, data: bytes, content_type: str, caption: str = ""
    ) -> StoredFile:
        name = safe_filename(filename)
        file_id = f"{uuid.uuid4().hex}/{name}"
        caption = clean_caption(caption)
        key = self._prefix(room) + file_id
        self.s3.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type or "application/octet-stream",
            # S3 metadata must be ASCII, so the caption is percent-encoded.
            Metadata={"caption": quote(caption)} if caption else {},
        )
        self._captions[key] = caption
        return describe(file_id, len(data), datetime.now(timezone.utc), caption)

    def _caption(self, key: str) -> str:
        if key not in self._captions:
            meta = self.s3.head_object(Bucket=self.bucket, Key=key).get("Metadata", {})
            self._captions[key] = unquote(meta.get("caption", ""))
        return self._captions[key]

    def list(self, room: str, limit: int = 100) -> list[StoredFile]:
        # S3 lists keys in name order, and names start with a random uuid, so
        # read every page (up to MAX_LISTED) before picking the newest.
        prefix = self._prefix(room)
        files = []
        pages = self.s3.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix, PaginationConfig={"MaxItems": MAX_LISTED}
        )
        for page in pages:
            for obj in page.get("Contents", []):
                files.append(
                    describe(obj["Key"][len(prefix):], obj["Size"], obj["LastModified"], "")
                )
        files = newest_first(files, limit)
        for f in files:
            f.caption = self._caption(prefix + f.id)
        return files

    def exists(self, room: str, file_id: str) -> bool:
        try:
            self.s3.head_object(Bucket=self.bucket, Key=self._prefix(room) + file_id)
            return True
        except ClientError as err:
            if err.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    def download_url(
        self, room: str, file_id: str, expires: int = 300, attachment: bool = True
    ) -> str:
        # The bucket stays private; clients get a short-lived signed URL.
        # attachment=True makes the browser save the file instead of opening it.
        params = {"Bucket": self.bucket, "Key": self._prefix(room) + file_id}
        if attachment:
            name = file_id.split("/", 1)[-1]
            params["ResponseContentDisposition"] = f'attachment; filename="{name}"'
        return self.s3.generate_presigned_url("get_object", Params=params, ExpiresIn=expires)

    def delete(self, room: str, file_id: str) -> None:
        key = self._prefix(room) + file_id
        self.s3.delete_object(Bucket=self.bucket, Key=key)
        self._captions.pop(key, None)


class StoreFull(Exception):
    """This computer already holds as much as it was told to keep."""


class LocalStore:
    """Files in a folder on this computer, for running CloudDrop with no cloud account.

    data/rooms/<CODE>/<uuid>/<name> holds the file and data/rooms/<CODE>/<uuid>.json
    its caption. The web service streams files itself (see /api/rooms/.../raw/...).

    Many guests upload while a wall lists the room, so a file is written in
    data/incoming/ first and moved into the room when it is complete. A lock keeps
    adding, deleting and sweeping apart. Listing takes no lock, so however many
    walls are open, they never hold up an upload.
    """

    local = True

    def __init__(
        self,
        root: str | Path,
        lifetime: int = LIFETIME_SECONDS,
        clock=time.time,
        max_bytes: int = 0,
    ):
        self.root = Path(root)
        self.lifetime = lifetime
        self.max_bytes = max_bytes      # 0: no limit (a laptop); a public server sets one
        self.clock = clock
        self._lock = threading.Lock()
        self._swept = None
        (self.root / "rooms").mkdir(parents=True, exist_ok=True)
        shutil.rmtree(self.root / "incoming", ignore_errors=True)   # unfinished uploads from last time
        (self.root / "incoming").mkdir()

    def _room_dir(self, room: str) -> Path:
        return self.root / "rooms" / room

    def path(self, room: str, file_id: str) -> Path:
        # file_id has already passed FILE_ID_PATTERN, so it cannot contain "..".
        return self._room_dir(room) / file_id

    def ping(self) -> bool:
        return os.access(self.root / "rooms", os.W_OK)

    def sweep(self) -> None:
        """Delete files older than the lifetime, then empty rooms. At most once a minute."""
        now = self.clock()
        if self._swept is not None and now - self._swept < 60:
            return
        self._swept = now
        cutoff = now - self.lifetime
        with self._lock:
            for room_dir in (self.root / "rooms").iterdir():
                if not room_dir.is_dir():
                    continue
                for item in list(room_dir.iterdir()):
                    if item.is_dir() and item.stat().st_mtime < cutoff:
                        shutil.rmtree(item, ignore_errors=True)
                        item.with_suffix(".json").unlink(missing_ok=True)
                if not any(room_dir.iterdir()):
                    room_dir.rmdir()

    def used_bytes(self) -> int:
        return sum(f.stat().st_size for f in (self.root / "rooms").rglob("*") if f.is_file())

    def put(
        self, room: str, filename: str, data: bytes, content_type: str, caption: str = ""
    ) -> StoredFile:
        self.sweep()
        if self.max_bytes and self.used_bytes() + len(data) > self.max_bytes:
            raise StoreFull()
        name = safe_filename(filename)
        uid = uuid.uuid4().hex
        caption = clean_caption(caption)
        arriving = self.root / "incoming" / uid
        arriving.mkdir()
        (arriving / name).write_bytes(data)
        now = self.clock()
        with self._lock:
            room_dir = self._room_dir(room)
            room_dir.mkdir(exist_ok=True)
            (room_dir / f"{uid}.json").write_text(
                json.dumps({"caption": caption, "content_type": content_type or ""})
            )
            arriving.rename(room_dir / uid)
            os.utime(room_dir / uid, (now, now))
        return describe(f"{uid}/{name}", len(data), datetime.fromtimestamp(now, timezone.utc), caption)

    def _meta(self, room: str, uid: str) -> dict:
        try:
            return json.loads((self._room_dir(room) / f"{uid}.json").read_text())
        except (OSError, ValueError):
            return {}

    def list(self, room: str, limit: int = 100) -> list[StoredFile]:
        self.sweep()
        cutoff = self.clock() - self.lifetime
        files = []
        try:
            folders = [f for f in self._room_dir(room).iterdir() if f.is_dir()]
        except FileNotFoundError:
            return []
        for folder in folders:
            try:
                # Caption first: deleting removes the file first, so if the file is
                # still there afterwards, the caption we read was real.
                caption = self._meta(room, folder.name).get("caption", "")
                modified = folder.stat().st_mtime
                found = [(f.name, f.stat().st_size) for f in folder.iterdir()]
            except FileNotFoundError:
                continue   # deleted while we were looking
            for name, size in found:
                file_id = f"{folder.name}/{name}"
                if modified >= cutoff and is_valid_file_id(file_id):
                    when = datetime.fromtimestamp(modified, timezone.utc)
                    files.append(describe(file_id, size, when, caption))
        return newest_first(files, limit)

    def exists(self, room: str, file_id: str) -> bool:
        return self.path(room, file_id).is_file()

    def content_type(self, room: str, file_id: str) -> str:
        return self._meta(room, file_id.split("/", 1)[0]).get("content_type", "")

    def download_url(
        self, room: str, file_id: str, expires: int = 300, attachment: bool = True
    ) -> str:
        url = f"/api/rooms/{room}/raw/{file_id}"
        return url + "?download=1" if attachment else url

    def delete(self, room: str, file_id: str) -> None:
        uid = file_id.split("/", 1)[0]
        with self._lock:
            shutil.rmtree(self._room_dir(room) / uid, ignore_errors=True)
            (self._room_dir(room) / f"{uid}.json").unlink(missing_ok=True)
