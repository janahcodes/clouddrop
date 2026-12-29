"""Hidden details must be gone from shared photos, and the picture must not change.
All pictures here are made up; the place is the Eiffel Tower."""

import io

import pytest
from PIL import Image, ImageChops
from PIL.PngImagePlugin import PngInfo

from app.photos import blank_place, clean_photo

PLACE = {1: "N", 2: (48.0, 51.0, 29.6), 3: "E", 4: (2.0, 17.0, 40.2), 29: "2026:12:29"}
XMP = b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><a exif:GPSLatitude="48,51.49N"/></x:xmpmeta>'
SECRETS = [b"SecretPhone", b"2026:12:29", b"GPSLatitude", b"at home"]


def picture():
    base = Image.linear_gradient("L").resize((96, 64))
    return Image.merge("RGB", (base, base.rotate(180), base))


def photo(kind, turn=6, **extra):
    img = picture()
    exif = Image.Exif()
    exif[0x0110] = "SecretPhone 9"
    exif[0x0132] = "2026:12:29 07:00:00"
    if turn:
        exif[0x0112] = turn
    exif[0x8825] = PLACE
    out = io.BytesIO()
    if kind == "PNG":
        extra["pnginfo"] = PngInfo()
        extra["pnginfo"].add_text("Comment", "at home")
    else:
        extra["xmp"] = XMP
    if kind == "JPEG":
        extra["comment"] = b"at home"
    img.save(out, kind, exif=exif, **extra)
    return out.getvalue()


def opened(data):
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


def same_picture(a, b):
    return ImageChops.difference(opened(a).convert("RGB"), opened(b).convert("RGB")).getbbox() is None


CASES = [("JPEG", {}), ("JPEG", {"progressive": True}), ("PNG", {}), ("WEBP", {})]


@pytest.mark.parametrize("kind, extra", CASES)
def test_details_go_and_the_picture_stays(kind, extra):
    before = photo(kind, **extra)
    assert opened(before).getexif().get_ifd(0x8825)[2] == PLACE[2]     # the place really was in there
    after = clean_photo(before)
    exif = opened(after).getexif()
    assert dict(exif.get_ifd(0x8825)) == {}
    assert dict(exif) == {0x0112: 6}                                   # only which way up it goes
    assert not [s for s in SECRETS if s in after]
    assert same_picture(before, after)
    assert clean_photo(after) == after


@pytest.mark.parametrize("kind", ["JPEG", "PNG", "WEBP"])
def test_upright_photo_keeps_no_details_at_all(kind):
    assert dict(opened(clean_photo(photo(kind, turn=None))).getexif()) == {}


def test_colour_profile_is_kept():
    before = photo("JPEG", icc_profile=b"made-up profile")
    assert opened(clean_photo(before)).info["icc_profile"] == b"made-up profile"


def test_a_second_photo_behind_the_first_is_dropped():
    before = photo("JPEG")
    after = clean_photo(before + photo("JPEG"))
    assert after == clean_photo(before)


@pytest.mark.parametrize("order", [b"II", b"MM"])
def test_heic_place_is_blanked_without_moving_anything(order):
    # Not a real HEIC picture: only its first bytes and a details block, which is all this step reads.
    exif = Image.Exif()
    exif.endian = "<" if order == b"II" else ">"
    exif[0x0110] = "SecretPhone 9"
    exif[0x8825] = PLACE
    details = exif.tobytes()
    before = b"\0\0\0\x18ftypheic" + b"\0" * 12 + b"\0\0\0\x06" + details + XMP + b"picture data"
    after = clean_photo(before)
    assert len(after) == len(before) and after.endswith(b"picture data")
    assert b"2026:12:29" in before and b"2026:12:29" not in after
    assert b"GPSLatitude" not in after
    left = Image.Exif()
    left.load(after[after.index(b"Exif\0\0") :])
    assert dict(left.get_ifd(0x8825)) == {} and left[0x0110] == "SecretPhone 9"


def test_other_files_are_untouched():
    for data in (b"", b"hello", b"GIF89a....", b"%PDF-1.7", b"RIFF1234WAVEfmt "):
        assert clean_photo(data) == data


@pytest.mark.parametrize("kind", ["JPEG", "PNG", "WEBP"])
def test_damaged_photos_never_crash_the_upload(kind):
    whole = photo(kind)
    for cut in range(0, len(whole), 7):
        clean_photo(whole[:cut])
        flipped = bytearray(whole)
        flipped[cut] ^= 0xFF
        clean_photo(bytes(flipped))
        blank_place(bytes(flipped))
