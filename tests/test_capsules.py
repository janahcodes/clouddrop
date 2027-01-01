"""Time capsules and keepsakes, against S3 (moto's fake) and a folder on disk.
A clock that the tests move forward stands in for waiting days."""

import io
import zipfile

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from app.main import app, get_secret, get_store, host_key
from app.storage import Capsule, FileStore, LocalStore

REGION, BUCKET, SECRET = "us-east-2", "test-bucket", b"test-secret"
DAY = 86400
START = 1_800_000_000.0


class Clock:
    def __init__(self):
        self.t = START

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture(params=["s3", "local"])
def store(request, monkeypatch, tmp_path, clock):
    if request.param == "local":
        yield LocalStore(tmp_path, clock=clock)
        return
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        yield FileStore(bucket=BUCKET, region=REGION, client=s3, clock=clock)


@pytest.fixture
def client(store):
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_secret] = lambda: SECRET
    yield TestClient(app)
    app.dependency_overrides.clear()


def make_capsule(client, opens_in=DAY, open_days=7, title="Class of 2027"):
    res = client.post("/api/rooms", json={"opens_at": START + opens_in, "open_days": open_days, "title": title})
    assert res.status_code == 201, res.text
    return res.json()


def upload(client, room, name="photo.jpg", data=b"not really a jpeg", caption=""):
    return client.post(f"/api/rooms/{room}/files", files={"file": (name, data, "image/jpeg")},
                       data={"caption": caption})


def test_plain_room_is_not_a_capsule(client):
    code = client.post("/api/rooms").json()["code"]
    assert client.get(f"/api/rooms/{code}").json()["capsule"] is None


def test_capsule_is_created_with_its_settings(client):
    made = make_capsule(client)
    info = client.get(f"/api/rooms/{made['code']}").json()["capsule"]
    assert info["title"] == "Class of 2027"
    assert info["opens_at"] == START + DAY
    assert info["closes_at"] == START + DAY + 7 * DAY
    assert info["sealed"] is True and info["count"] == 0
    assert made["host_key"] == host_key(made["code"], SECRET)


@pytest.mark.parametrize("opens_in,days,why", [
    (30, 7, "minute"), (400 * DAY, 7, "365 days"), (DAY, 3, "1, 7 or 30"),
])
def test_bad_capsule_settings_are_refused(client, opens_in, days, why):
    res = client.post("/api/rooms", json={"opens_at": START + opens_in, "open_days": days})
    assert res.status_code == 422
    assert why in res.json()["detail"]


def test_guests_can_add_but_nobody_can_look_while_sealed(client):
    made = make_capsule(client)
    code, key = made["code"], made["host_key"]
    assert upload(client, code, caption="see you in a year").status_code == 201
    assert upload(client, code, name="voice-note.webm").status_code == 201
    assert client.get(f"/api/rooms/{code}").json()["capsule"]["count"] == 2
    assert client.get(f"/api/rooms/{code}/files").status_code == 423
    assert client.get(f"/api/rooms/{code}/keepsake.zip").status_code == 423


def test_sealed_files_cannot_be_reached_by_id_even_by_the_host(client, store):
    made = make_capsule(client)
    code, key = made["code"], made["host_key"]
    file_id = upload(client, code).json()["id"]
    assert client.get(f"/api/rooms/{code}/files/{file_id}", follow_redirects=False).status_code == 423
    assert client.get(f"/api/rooms/{code}/raw/{file_id}").status_code in (404, 423)
    assert client.delete(f"/api/rooms/{code}/files/{file_id}", headers={"X-Host-Key": key}).status_code == 423


def test_capsule_opens_at_its_time_and_outlives_a_day(client, clock):
    code = make_capsule(client, opens_in=3 * DAY)["code"]
    upload(client, code, caption="before")
    clock.t += 3 * DAY + 1                          # older than 24 hours: a plain room would be empty
    info = client.get(f"/api/rooms/{code}").json()["capsule"]
    assert info["sealed"] is False and "count" not in info
    files = client.get(f"/api/rooms/{code}/files").json()
    assert [f["caption"] for f in files] == ["before"]
    link = client.get(files[0]["preview"], follow_redirects=False)
    assert link.status_code in (200, 302)


def test_capsule_is_deleted_when_it_closes(client, clock, store):
    code = make_capsule(client, opens_in=DAY, open_days=1)["code"]
    upload(client, code)
    clock.t += DAY + DAY - 10
    assert len(client.get(f"/api/rooms/{code}/files").json()) == 1
    clock.t += 20                                   # closed
    assert client.get(f"/api/rooms/{code}").json()["capsule"] is None
    assert client.get(f"/api/rooms/{code}/files").json() == []


def test_closed_capsule_leaves_nothing_behind(client, clock, store):
    code = make_capsule(client, opens_in=DAY, open_days=1)["code"]
    upload(client, code)
    clock.t += 3 * DAY
    client.get(f"/api/rooms/{code}/files")
    if store.local:
        store._swept = None
        store.sweep()
        assert not (store.root / "capsules" / code).exists()
    else:
        left = store.s3.list_objects_v2(Bucket=BUCKET, Prefix=f"capsules/{code}/").get("KeyCount", 0)
        assert left == 0


def test_capsule_files_stay_apart_from_plain_rooms(client, store):
    code = make_capsule(client)["code"]
    upload(client, code)
    if store.local:
        assert list((store.root / "capsules" / code).glob("*/photo.jpg"))
        assert not (store.root / "rooms" / code).exists()
    else:
        keys = [o["Key"] for o in store.s3.list_objects_v2(Bucket=BUCKET)["Contents"]]
        assert all(k.startswith(f"capsules/{code}/") for k in keys)


def test_capsule_survives_a_restart(store, clock, tmp_path):
    store.create_capsule("ABCDEF", Capsule(START + DAY, 7, "x"))
    if store.local:
        again = LocalStore(tmp_path, clock=clock)
    else:
        again = FileStore(bucket=BUCKET, region=REGION, client=store.s3, clock=clock)
    assert again.capsule("ABCDEF") == Capsule(START + DAY, 7, "x")


# Keepsake ------------------------------------------------------------------

def open_zip(res):
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "application/zip"
    return zipfile.ZipFile(io.BytesIO(res.content))


def test_keepsake_has_every_file_and_an_album(client):
    code = client.post("/api/rooms").json()["code"]
    upload(client, code, name="IMG_0001.jpg", data=b"first", caption="cake <3")
    upload(client, code, name="IMG_0001.jpg", data=b"second")
    upload(client, code, name="voice-note.webm", data=b"hello")
    z = open_zip(client.get(f"/api/rooms/{code}/keepsake.zip"))
    names = sorted(z.namelist())
    folder = f"CloudDrop-{code}/"
    assert folder + "album.html" in names
    photos = [n for n in names if n.endswith("IMG_0001.jpg")]
    assert len(photos) == 2                         # the same name twice, kept apart by number
    assert sorted(z.read(p) for p in photos) == [b"first", b"second"]
    album = z.read(folder + "album.html").decode()
    assert "cake &lt;3" in album                    # captions are escaped
    assert "<audio" in album and "2 photos · 1 voice note" in album
    for n in names:
        if n != folder + "album.html":
            assert n[len(folder):] in album         # the album points at every file


def test_keepsake_of_an_empty_room_is_404(client):
    code = client.post("/api/rooms").json()["code"]
    assert client.get(f"/api/rooms/{code}/keepsake.zip").status_code == 404


def test_keepsake_uses_the_capsule_title_once_open(client, clock):
    code = make_capsule(client, title="Graduation")["code"]
    upload(client, code)
    clock.t += DAY + 1
    z = open_zip(client.get(f"/api/rooms/{code}/keepsake.zip"))
    assert "<h1>Graduation</h1>" in z.read(f"CloudDrop-{code}/album.html").decode()


def test_keepsake_refuses_a_room_too_big(client, monkeypatch):
    monkeypatch.setattr("app.main.KEEPSAKE_MAX_BYTES", 10)
    code = client.post("/api/rooms").json()["code"]
    upload(client, code, data=b"x" * 20)
    assert client.get(f"/api/rooms/{code}/keepsake.zip").status_code == 413


def test_keepsake_leaves_no_temporary_file(client, tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "t"))
    (tmp_path / "t").mkdir()
    code = client.post("/api/rooms").json()["code"]
    upload(client, code)
    open_zip(client.get(f"/api/rooms/{code}/keepsake.zip"))
    assert list((tmp_path / "t").iterdir()) == []


def test_home_page_offers_a_capsule_and_shows_a_notice(client, monkeypatch):
    monkeypatch.setattr("app.main.NOTICE", "Free demo <b>")
    page = client.get("/").text
    assert "Make a time capsule" in page and "Free demo &lt;b&gt;" in page
