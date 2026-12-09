import io

import pytest
from PIL import Image, ImageDraw, ImageStat
from pydantic import ValidationError

import imaging
from imaging import Edits

SIZE = (160, 120)


def _photo(w=400, h=200, color=(200, 60, 40)) -> Image.Image:
    im = Image.new("RGB", (w, h), color)
    im.paste((0, 0, 255), (0, 0, w // 4, h))  # blue strip on the left
    return im


def _mean(im: Image.Image) -> float:
    return sum(ImageStat.Stat(im.convert("L")).mean)


def test_render_fills_panel_size():
    assert imaging.render(_photo(), Edits(), SIZE, "fill").size == SIZE


def test_fit_mode_pads_with_white():
    out = imaging.render(_photo(400, 100), Edits(fit="fit"), SIZE, "fill")
    assert out.getpixel((80, 2)) == (255, 255, 255)


def test_default_fit_used_when_photo_has_none():
    out = imaging.render(_photo(400, 100), Edits(), SIZE, "fit")
    assert out.getpixel((80, 2)) == (255, 255, 255)


def test_rotate_is_clockwise():
    # Blue strip on the left ends up on top after a clockwise quarter turn.
    out = imaging.render(_photo(200, 200), Edits(rotate=90, fit="fit"), (200, 200), "fill")
    assert out.getpixel((100, 10))[2] > 200
    assert out.getpixel((10, 100))[2] < 100


def test_brightness_changes_lightness():
    base = _mean(imaging.render(_photo(), Edits(), SIZE, "fill"))
    assert _mean(imaging.render(_photo(), Edits(brightness=40), SIZE, "fill")) > base
    assert _mean(imaging.render(_photo(), Edits(brightness=-40), SIZE, "fill")) < base


def test_black_and_white_removes_colour():
    r, g, b = imaging.render(_photo(), Edits(bw=True), SIZE, "fill").getpixel((120, 60))
    assert r == g == b


def test_focus_moves_the_crop():
    left = imaging.render(_photo(400, 100), Edits(focus_x=0), SIZE, "fill")
    right = imaging.render(_photo(400, 100), Edits(focus_x=1), SIZE, "fill")
    assert left.getpixel((5, 60))[2] > 200  # blue strip visible
    assert right.getpixel((5, 60))[2] < 100


@pytest.mark.parametrize("bad", [{"rotate": 45}, {"brightness": 500}, {"focus_x": 2}, {"fit": "zoom"}])
def test_edits_reject_out_of_range(bad):
    with pytest.raises(ValidationError):
        Edits(**bad)


def test_open_upload_rejects_garbage():
    with pytest.raises(ValueError, match="Geen geldige afbeelding"):
        imaging.open_upload(b"nope")


def test_open_upload_limits_size():
    buf = io.BytesIO()
    Image.new("RGB", (5000, 1000)).save(buf, "JPEG")
    assert max(imaging.open_upload(buf.getvalue()).size) == imaging.MAX_ORIGINAL_SIDE


def test_frame_jpeg_stays_under_limit():
    noisy = Image.effect_noise((800, 600), 100).convert("RGB")
    limit = len(imaging.to_jpeg(noisy, 70)) + 1
    assert len(imaging.frame_jpeg(noisy, limit)) <= limit


def test_frame_jpeg_fails_when_impossible():
    noisy = Image.effect_noise((800, 600), 100).convert("RGB")
    with pytest.raises(ValueError):
        imaging.frame_jpeg(noisy, 500)


def test_crop_box_portrait_on_landscape_panel_uses_full_width():
    # 2400x3200 portrait on a 4:3 panel: full width, 1800 high, centred.
    assert imaging.crop_box(2400, 3200, 4 / 3, Edits()) == (0, 700, 2400, 2500)


def test_crop_box_focus_moves_to_the_edges():
    assert imaging.crop_box(2400, 3200, 4 / 3, Edits(focus_y=0))[1] == 0
    assert imaging.crop_box(2400, 3200, 4 / 3, Edits(focus_y=1))[3] == 3200


def test_crop_box_zoom_shrinks_and_allows_sideways_moves():
    left, top, right, bottom = imaging.crop_box(2400, 3200, 4 / 3, Edits(zoom=2, focus_x=0, focus_y=0))
    assert (left, top, right - left, bottom - top) == (0, 0, 1200, 900)
    assert imaging.crop_box(2400, 3200, 4 / 3, Edits(zoom=2, focus_x=1))[2] == 2400


def test_crop_box_exact_ratio_has_no_slack_without_zoom():
    assert imaging.crop_box(1600, 1200, 4 / 3, Edits(focus_x=0, focus_y=1)) == (0, 0, 1600, 1200)


def test_zoom_out_of_range_rejected():
    with pytest.raises(ValidationError):
        Edits(zoom=0.5)


def test_zoomed_render_still_fills_panel():
    assert imaging.render(_photo(), Edits(zoom=3, focus_x=1), SIZE, "fill").size == SIZE


def test_render_whole_keeps_aspect_and_rotation():
    out = imaging.render_whole(_photo(400, 200), Edits(rotate=90, bw=True), 100)
    assert out.size == (50, 100)
    r, g, b = out.getpixel((25, 50))
    assert r == g == b


def test_inscribed_size_without_angle_is_unchanged():
    assert imaging.inscribed_size(1600, 1200, 0) == (1600, 1200)


def test_inscribed_size_shrinks_and_is_symmetric():
    w, h = imaging.inscribed_size(1600, 1200, 10)
    assert w < 1600 and h < 1200
    assert imaging.inscribed_size(1600, 1200, -10) == (w, h)


@pytest.mark.parametrize("angle", [-15, -7.5, 3, 15])
@pytest.mark.parametrize("shape", [(400, 300), (300, 400), (500, 120)])
def test_fine_rotation_leaves_no_empty_corners(angle, shape):
    white = Image.new("RGB", shape, "white")
    out = imaging.render_whole(white, Edits(angle=angle), 1000)
    w, h = out.size
    for x, y in [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]:
        assert min(out.getpixel((x, y))) > 230, (x, y, out.getpixel((x, y)))


def test_fine_rotation_turns_clockwise():
    # A horizontal black line through the middle: clockwise turn lowers its right end.
    im = Image.new("RGB", (400, 300), "white")
    ImageDraw.Draw(im).line((0, 150, 400, 150), fill="black", width=6)
    out = imaging.render_whole(im, Edits(angle=10), 1000)
    w, h = out.size

    def line_y(x):
        column = [out.getpixel((x, y))[0] for y in range(h)]
        return column.index(min(column))

    assert line_y(w - 20) > line_y(20)


def test_angle_limits():
    with pytest.raises(ValidationError):
        Edits(angle=20)
