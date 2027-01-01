"""Tests for the web service. Every API test runs twice: once against S3
(replaced by moto's in-memory fake, so no real AWS account is touched) and
once against a folder on disk."""

import threading
import time

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from app.main import app, get_secret, get_store, host_key
from app.storage import (
    FileStore,
    LocalStore,
    clean_caption,
    is_image,
    is_valid_file_id,
    is_valid_room,
    new_room_code,
    safe_filename,
)

REGION = "us-east-2"
BUCKET = "test-bucket"


SECRET = b"test-secret"


@pytest.fixture(params=["s3", "local"])
def store(request, monkeypatch, tmp_path):
    if request.param == "local":
        yield LocalStore(tmp_path)
        return
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        boto3.client("s3", region_name=REGION).create_bucket(
            Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION}
        )
        yield FileStore(bucket=BUCKET, region=REGION)


@pytest.fixture
def s3_only(store):
    if store.local:
        pytest.skip("S3 only")


@pytest.fixture
def client(store):
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_secret] = lambda: SECRET
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def room(client):
    return client.post("/api/rooms").json()["code"]


def host(room):
    return {"X-Host-Key": host_key(room, SECRET)}


def upload(client, room, name="hello.txt", data=b"hello", caption=None, kind="text/plain"):
    extra = {"data": {"caption": caption}} if caption is not None else {}
    return client.post(f"/api/rooms/{room}/files", files={"file": (name, data, kind)}, **extra)


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"


def test_ready_when_bucket_reachable(client):
    assert client.get("/ready").status_code == 200


def test_home_page_renders(client):
    res = client.get("/")
    assert res.status_code == 200
    assert "Start a room" in res.text


def test_create_room_gives_valid_code_and_host_key(client):
    res = client.post("/api/rooms")
    assert res.status_code == 201
    body = res.json()
    assert is_valid_room(body["code"])
    assert body["host_key"] == host_key(body["code"], SECRET)


def test_room_page_and_qr_code(client, room):
    res = client.get(f"/r/{room}")
    assert res.status_code == 200
    assert room in res.text
    qr = client.get(f"/r/{room}/qr.svg")
    assert qr.headers["content-type"] == "image/svg+xml"
    assert "<svg" in qr.text


def test_lowercase_room_code_redirects(client, room):
    res = client.get(f"/r/{room.lower()}", follow_redirects=False)
    assert res.status_code == 307
    assert res.headers["location"] == f"/r/{room}"


def test_invalid_room_is_404(client):
    assert client.get("/r/NOPE").status_code == 404
    assert client.get("/api/rooms/abc!!!/files").status_code == 404


def test_upload_then_list(client, room):
    assert upload(client, room).status_code == 201
    files = client.get(f"/api/rooms/{room}/files").json()
    assert [f["name"] for f in files] == ["hello.txt"]
    assert files[0]["size"] == 5
    assert "preview" not in files[0]


def test_rooms_are_separate(client, room):
    other = client.post("/api/rooms").json()["code"]
    upload(client, room)
    assert client.get(f"/api/rooms/{other}/files").json() == []


def test_image_gets_preview_that_opens_inline(client, room, s3_only):
    upload(client, room, name="photo.jpg", data=b"\xff\xd8fakejpeg")
    f = client.get(f"/api/rooms/{room}/files").json()[0]
    assert f["is_image"] is True
    assert f["preview"] == f"/api/rooms/{room}/files/{f['id']}?inline=1"
    url = client.get(f["preview"], follow_redirects=False).headers["location"]
    assert url.startswith(f"https://s3.{REGION}.amazonaws.com/")
    assert "attachment" not in url


def test_download_redirects_to_signed_regional_url(client, room, s3_only):
    f = upload(client, room).json()
    res = client.get(f"/api/rooms/{room}/files/{f['id']}", follow_redirects=False)
    assert res.status_code == 302
    url = res.headers["location"]
    # Regression test: a URL for the global endpoint broke outside us-east-1.
    assert url.startswith(f"https://s3.{REGION}.amazonaws.com/{BUCKET}/rooms/{room}/")
    assert "X-Amz-Signature=" in url and "X-Amz-Expires=300" in url
    assert "attachment" in url


def test_host_can_delete(client, room):
    f = upload(client, room).json()
    assert client.delete(f"/api/rooms/{room}/files/{f['id']}", headers=host(room)).status_code == 204
    assert client.get(f"/api/rooms/{room}/files").json() == []


def test_guests_cannot_delete(client, room):
    f = upload(client, room).json()
    url = f"/api/rooms/{room}/files/{f['id']}"
    assert client.delete(url).status_code == 403
    other = client.post("/api/rooms").json()
    # The host key of one room does not work in another.
    assert client.delete(url, headers={"X-Host-Key": other["host_key"]}).status_code == 403
    assert len(client.get(f"/api/rooms/{room}/files").json()) == 1


def test_missing_file_is_404(client, room):
    file_id = "0" * 32 + "/nope.txt"
    assert client.get(f"/api/rooms/{room}/files/{file_id}", follow_redirects=False).status_code == 404
    assert client.delete(f"/api/rooms/{room}/files/{file_id}", headers=host(room)).status_code == 404


def test_invalid_file_id_is_rejected(client, room):
    assert client.delete(f"/api/rooms/{room}/files/not-a-valid-id", headers=host(room)).status_code == 400
    assert client.get(f"/api/rooms/{room}/files/../../etc/passwd").status_code in (400, 404)


def test_empty_upload_is_rejected(client, room):
    assert upload(client, room, data=b"").status_code == 400


def test_oversize_upload_is_rejected(client, room, monkeypatch):
    monkeypatch.setattr("app.main.MAX_UPLOAD_BYTES", 10)
    assert upload(client, room, data=b"x" * 11).status_code == 413


def test_files_are_stored_under_rooms_prefix(client, room, store, s3_only):
    upload(client, room)
    keys = [o["Key"] for o in store.s3.list_objects_v2(Bucket=BUCKET)["Contents"]]
    # The IAM role and the S3 lifecycle rule both rely on this prefix.
    assert all(k.startswith(f"rooms/{room}/") for k in keys)


def test_room_codes_are_valid_and_random():
    codes = {new_room_code() for _ in range(200)}
    assert all(is_valid_room(c) for c in codes)
    assert len(codes) > 190
    assert not is_valid_room("ABC1O0")  # 1, O and 0 are never used


def test_safe_filename_strips_paths_and_unsafe_characters():
    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename("my report (final).pdf") == "my_report__final_.pdf"
    assert safe_filename("...") == "file"


def test_file_id_pattern():
    assert is_valid_file_id("a" * 32 + "/file.txt")
    assert not is_valid_file_id("../secret")
    assert not is_valid_file_id("a" * 32 + "/../x")


# --- Live wall: captions, voice notes, local storage ---


def test_caption_is_saved_and_cleaned(client, room):
    upload(client, room, name="cake.jpg", data=b"\xff\xd8x", caption="  Happy\nbirthday, Mira! 🎂 ")
    f = client.get(f"/api/rooms/{room}/files").json()[0]
    assert f["caption"] == "Happy birthday, Mira! 🎂"


def test_caption_is_capped_at_140_characters(client, room):
    upload(client, room, caption="x" * 500)
    assert len(client.get(f"/api/rooms/{room}/files").json()[0]["caption"]) == 140


def test_voice_note_is_recognised_and_playable(client, room, store):
    upload(client, room, name="voice-note.webm", data=b"\x1a\x45\xdf\xa3fake", kind="audio/webm")
    f = client.get(f"/api/rooms/{room}/files").json()[0]
    assert f["is_audio"] is True and f["is_image"] is False
    assert f["preview"].endswith("?inline=1")
    res = client.get(f["preview"], follow_redirects=False)
    assert res.status_code == 302
    if store.local:
        played = client.get(res.headers["location"])
        assert played.content == b"\x1a\x45\xdf\xa3fake"
        assert played.headers["content-type"] == "audio/webm"
    else:
        assert "voice-note.webm" in res.headers["location"] and "attachment" not in res.headers["location"]


def test_newest_first(client, room, store):
    for name in ["a.txt", "b.txt", "c.txt"]:
        upload(client, room, name=name)
    names = [f["name"] for f in client.get(f"/api/rooms/{room}/files").json()]
    assert set(names) == {"a.txt", "b.txt", "c.txt"}
    dates = [f["last_modified"] for f in client.get(f"/api/rooms/{room}/files").json()]
    assert dates == sorted(dates, reverse=True)


def test_wall_page_renders(client, room):
    res = client.get(f"/w/{room}")
    assert res.status_code == 200
    assert room in res.text and "Add your photos and voice notes" in res.text
    assert client.get(f"/w/{room.lower()}", follow_redirects=False).status_code == 307
    assert client.get("/w/NOPE").status_code == 404


def test_white_qr_code_for_the_dark_wall(client, room):
    assert 'stroke="#fff"' in client.get(f"/r/{room}/qr.svg?dark=1").text


def test_local_file_is_served_by_the_app(store, client, room):
    if not store.local:
        pytest.skip("local only")
    f = upload(client, room, name="photo.jpg", data=b"\xff\xd8jpeg").json()
    res = client.get(f"/api/rooms/{room}/files/{f['id']}?inline=1")
    assert res.status_code == 200 and res.content == b"\xff\xd8jpeg"
    assert res.headers["content-type"] == "image/jpeg"
    assert res.headers["content-disposition"].startswith("inline")
    saved = client.get(f"/api/rooms/{room}/files/{f['id']}")
    assert saved.headers["content-disposition"].startswith("attachment")


def test_uploaded_html_is_never_opened_in_the_page(store, client, room):
    # An uploaded web page must not run on this site, even if the uploader says it is HTML.
    if not store.local:
        pytest.skip("local only")
    f = upload(client, room, name="evil.html", data=b"<script>alert(1)</script>", kind="text/html").json()
    res = client.get(f"/api/rooms/{room}/raw/{f['id']}")
    assert res.headers["content-type"] == "application/octet-stream"
    assert res.headers["content-disposition"].startswith("attachment")
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["content-security-policy"] == "sandbox"


def test_raw_route_is_off_with_s3(store, client, room):
    if store.local:
        pytest.skip("S3 only")
    f = upload(client, room).json()
    assert client.get(f"/api/rooms/{room}/raw/{f['id']}").status_code == 404


def test_local_files_expire_after_a_day(tmp_path):
    now = [1_000_000.0]
    store = LocalStore(tmp_path, clock=lambda: now[0])
    store.put("ABCDEF", "old.txt", b"old", "text/plain")
    now[0] += 3600
    store.put("ABCDEF", "new.txt", b"new", "text/plain")
    now[0] += 23.5 * 3600            # old.txt is now 24.5 hours old, new.txt 23.5
    assert [f.name for f in store.list("ABCDEF")] == ["new.txt"]
    now[0] += 3600
    assert store.list("ABCDEF") == []
    assert not (tmp_path / "rooms" / "ABCDEF").exists()


def test_full_server_refuses_uploads_until_old_files_expire(tmp_path):
    now = [1_000_000.0]
    store = LocalStore(tmp_path, clock=lambda: now[0], max_bytes=1000)
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_secret] = lambda: SECRET
    try:
        client = TestClient(app)
        code = client.post("/api/rooms").json()["code"]
        assert upload(client, code, data=b"x" * 800).status_code == 201
        full = upload(client, code, data=b"y" * 300)
        assert full.status_code == 507
        assert "full" in full.json()["detail"]
        now[0] += 25 * 3600              # the first file is gone, so there is room again
        assert upload(client, code, data=b"y" * 300).status_code == 201
    finally:
        app.dependency_overrides.clear()


def test_laptop_store_has_no_limit_by_default(tmp_path):
    store = LocalStore(tmp_path)
    store.put("ABCDEF", "big.bin", b"z" * 50_000, "application/octet-stream")
    assert store.max_bytes == 0 and store.used_bytes() >= 50_000


def test_s3_listing_finds_the_newest_beyond_the_first_page(client, room, store, s3_only):
    # S3 returns keys in name order (random uuids), 1000 per page at most; the
    # newest file must still come first even when it sorts last by name.
    for i in range(5):
        upload(client, room, name=f"f{i}.txt")
    time.sleep(1.1)                  # S3 times are in whole seconds
    newest = upload(client, room, name="newest.txt").json()
    listed = store.list(room, limit=1)
    assert listed[0].id == newest["id"]


def test_clean_caption():
    assert clean_caption(None) == ""
    assert clean_caption("a\tb\x00c") == "a b c"


def test_long_photo_name_is_still_a_photo():
    name = safe_filename("holiday " * 30 + ".jpg")
    assert len(name) == 128 and is_image(name)
    assert len(safe_filename("a" * 300)) == 128
    assert len(safe_filename("a." + "b" * 300)) == 128


def test_iphone_photo_is_sent_as_a_picture(store, client, room):
    if not store.local:
        pytest.skip("local only")
    up = upload(client, room, "IMG_1.HEIC", b"data", kind="image/heic").json()
    res = client.get(f"/api/rooms/{room}/files/{up['id']}?inline=1")
    assert res.headers["content-type"] == "image/heic"


def test_uploading_while_a_wall_is_open(tmp_path):
    """Guests upload and the host deletes while walls keep listing the same room."""
    store = LocalStore(tmp_path)
    photo, problems, done = b"x" * 200_000, [], threading.Event()

    def wall():
        while not done.is_set():
            try:
                for f in store.list("ABC234"):
                    if f.caption != "hello" or f.size != len(photo):
                        problems.append("seen before it was complete")
            except Exception as err:
                problems.append(repr(err))

    def guest():
        for _ in range(40):
            try:
                f = store.put("ABC234", "a.jpg", photo, "image/jpeg", "hello")
                store.delete("ABC234", f.id)
            except Exception as err:
                problems.append(repr(err))

    walls = [threading.Thread(target=wall) for _ in range(2)]
    guests = [threading.Thread(target=guest) for _ in range(4)]
    for t in walls + guests:
        t.start()
    for t in guests:
        t.join()
    done.set()
    for t in walls:
        t.join()
    assert not problems, f"{len(problems)} problems, first: {problems[0]}"


def test_unfinished_upload_is_cleaned_up_at_start(tmp_path):
    LocalStore(tmp_path)
    (tmp_path / "incoming" / "half").mkdir()
    LocalStore(tmp_path)
    assert not list((tmp_path / "incoming").iterdir())


def test_a_guest_cannot_find_out_where_a_photo_was_taken(client, room, store):
    from tests.test_photos import SECRETS, photo

    made = upload(client, room, name="party.jpg", data=photo("JPEG"), kind="image/jpeg").json()
    if store.local:
        saved = client.get(f"/api/rooms/{room}/files/{made['id']}").content
    else:
        saved = store.s3.get_object(Bucket=BUCKET, Key=f"rooms/{room}/{made['id']}")["Body"].read()
    assert saved.startswith(b"\xff\xd8") and len(saved) == made["size"]
    assert not [s for s in SECRETS if s in saved]


def test_files_that_are_not_photos_arrive_exactly_as_sent(client, room, store):
    from tests.test_photos import photo

    data = photo("JPEG")      # named as a plain file, so it is a file transfer, not a wall photo
    assert upload(client, room, name="backup.bin", data=data).json()["size"] == len(data)
