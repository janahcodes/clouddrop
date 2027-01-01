# CloudDrop

Put everyone's photos and voice notes on one big screen. Open a wall on a TV
or projector, guests scan one QR code with their phone camera, and what they
send appears on the screen within a couple of seconds. No accounts, no app to
install, and everything disappears after 24 hours.

The same rooms also move files between your own phone and laptop.

**Try it live: https://clouddrop-y45b.onrender.com** (free hosting: if nobody has used it for 15
minutes, the first visit takes about a minute to wake it up.)

| The wall, on a big screen | A guest's phone |
|---|---|
| ![Live wall with a QR code, the newest photo large, a voice note and an older photo](docs/images/wall.jpg) | ![Phone page with a caption box, a voice-note button and the room's items](docs/images/phone.jpg) |

*Screenshots from a local test run with made-up pictures, captions and a voice note.*

## What it does

- **Live wall** (`/w/<code>`). The newest photo fills the top of the screen; older photos and voice
  notes fill a grid below. New items slide in without a reload, and each shows its caption and how
  long ago it arrived. Press F for full screen.
- **From any phone** (`/r/<code>`). Send photos or files with an optional caption, or tap
  *Record a voice note* (up to one minute). Nothing to sign up for.
- **Only the host can take things down.** Whoever starts the room gets a host key, kept in that
  browser. Guests can add, but a delete without the key is refused, so nobody can remove someone
  else's photo from the wall.
- **Photos leave their secrets behind.** A phone can write the exact place, time and camera inside a
  photo. CloudDrop removes them on arrival, so a guest who downloads your photo cannot see where it
  was taken. The picture itself is not compressed again.
- **Runs on a laptop for free, or on AWS.** With no cloud settings, files go in a `data/` folder and
  are swept after 24 hours. With `BUCKET_NAME` set they go to a private S3 bucket, where a lifecycle
  rule deletes them after a day.

## Try it on your laptop

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open http://localhost:8000 and click **Start a wall**. For phones on the same Wi-Fi, open the wall
through your laptop's network address instead (for example `http://192.168.1.20:8000`), so the QR
code points somewhere a phone can reach.

Browsers only allow the microphone on a secure (https) page or on the computer's own `localhost`.
So on a plain `http://192.168...` link, guests can send photos but not voice notes; the AWS setup
below serves https, where both work.

## Run it free on Render

[render.yaml](render.yaml) describes a free Render web service built from this repo: in Render,
choose **New → Blueprint**, pick the repo, and apply. It serves https, so voice notes work, and it
keeps files on the service's own disk (200 MB at most, deleted after 24 hours). On the free plan the
service sleeps after 15 minutes without visitors and takes about a minute to wake, and a restart
empties every room. A [Dockerfile](Dockerfile) does the same for hosts that run containers.

## How it works

```
phone ──upload──▶ FastAPI ──▶ storage: S3 bucket (cloud) or data/ folder (laptop)
wall  ──every 2 s: "what's in room ABC234?"──▶ FastAPI ──▶ newest first, with captions
```

- **Rooms** are 6-character codes from an alphabet without look-alikes (no I, L, O, 0 or 1).
  Every file is stored under `rooms/<CODE>/<random id>/<clean name>`, and ids are checked against a
  strict pattern, so a request cannot reach outside its room.
- **The wall** asks for the room's list every 2 seconds and only adds what is new, so photos that
  are already on screen never flicker and a voice note keeps playing.
- **Pictures and voice notes** are shown through a stable link (`…/files/<id>?inline=1`) that is
  turned into a fresh short-lived signed S3 link on every request. A wall left open for hours can
  still play an old voice note, and the bucket itself stays private.
- **Host keys** are an HMAC of the room code with a server secret: nothing is stored per room, and
  the key for one room is useless in another.
- **Captions** are cleaned to one line of at most 140 characters. In S3 they travel as object
  metadata and are read once per file, then remembered.
- **Hidden photo details** are taken out in `app/photos.py` by walking through the parts of a JPEG,
  PNG or WebP file and copying only what is needed to draw it, plus which way up it goes. In HEIC
  and AVIF files the place is overwritten with zeros instead.
- **Uploads can't run code on the site.** When files are served from the laptop, only pictures and
  sound are ever shown in the page, with the type taken from the file name, not from what the
  uploader claimed. Anything else (HTML, SVG, scripts) is always downloaded, with `nosniff` and a
  sandbox policy.

## Run it on AWS

![Architecture](docs/architecture.svg)

One EC2 instance (FastAPI behind Caddy, which gets a Let's Encrypt certificate), a private S3
bucket with a one-day lifecycle rule, a Route 53 record, and an IAM role that can only use
`rooms/` (and read the app's own code under `deploy/`) in that one bucket. All of it is Terraform.
[docs/cost-estimate.md](docs/cost-estimate.md) prices it at three traffic levels.

Prerequisites: an AWS account, the AWS CLI signed in, Terraform, and a domain whose nameservers
point at a Route 53 hosted zone.

```bash
cp infra/terraform.tfvars.example infra/terraform.tfvars   # set domain + email
terraform -chdir=infra init
terraform -chdir=infra apply
```

Terraform uploads the app to `deploy/` in the bucket; the instance copies it at first boot, makes
its own host-key secret, and starts. The site is ready about 3 minutes later. Changing the code and
running `apply` again replaces the instance with one running the new version.

```bash
terraform -chdir=infra destroy      # take it all down
```

The Route 53 hosted zone is made by hand; delete it in the console if you no longer need it.

## Tests

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
```

Every API test runs twice, against S3 (faked in memory with moto, so no AWS account is touched) and
against a folder on disk: 77 tests, covering host keys, hidden photo details, captions, voice notes, the 24-hour sweep,
newest-first listing, guests uploading while walls are open, and that uploaded web pages are never opened on the site.

## Limits

- The wall shows what fits on the screen; older items slide off the bottom rather than scrolling.
- Browsers that cannot draw iPhone HEIC photos (Chrome, for example) show a note instead of the photo.
- HEIC and AVIF photos lose their place, but keep the time and the camera model. Other files (videos,
  PDFs, voice notes, GIFs) are stored exactly as sent, with whatever is inside them. A photo's extra
  parts, such as a live clip or HDR layer stored behind the picture, are dropped too.
- Rooms have no password: anyone with the code can add to it (only the host can remove).
- If the server's secret changes (on AWS, when the instance is replaced), old host keys stop
  working. Rooms only live a day, so this is rarely noticed.
- The updated AWS setup passes `terraform fmt`, but it has not been applied to a live account since
  the course ended; the original version ran on AWS during the course.

## Layout

```
app/main.py       web service: rooms, uploads, host keys, the wall
app/photos.py     removes place, time and camera details from photos
app/storage.py    S3 store and on-disk store with the same methods
app/pages/        the home, room and wall pages (HTML, CSS, a little JavaScript)
render.yaml       free Render web service (no AWS)
Dockerfile        the same as one container
infra/            Terraform: EC2, security group, S3 + lifecycle, IAM role, Route 53
tests/            pytest suite
docs/             architecture diagram, cost estimate, screenshots
```

First built as project 1 of a cloud computing course (the first commit is that version);
the live wall, voice notes, captions, host keys and laptop mode came after.
