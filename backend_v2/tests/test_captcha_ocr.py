"""The captcha reader, measured against the labelled fixtures.

These tests are the contract for the reader's *insides*: the decoys are not
ink, the specks are not glyphs, the six spans are six glyphs, and a case that
geometry decides is decided from a ratio rather than a pixel count. The end-to-
end accuracy test needs ddddocr and is skipped without it, so the base install
stays light.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from app.discovery.captcha_ocr import (
    CAP_RATIO,
    COMPONENT_FLOOR,
    DESCENDERS,
    EXPECTED_LENGTH,
    X_HEIGHT,
    X_RATIO,
    CaptchaReader,
    CaptchaUnavailable,
    GlyphBank,
    _decode,
    annotate,
    despeckle,
    extract_glyphs,
    geometry_case,
    ink_mask,
    segment,
)

FIXTURES = Path(__file__).parent / "fixtures" / "captcha"
LABELS: dict[str, str] = json.loads((FIXTURES / "labels.json").read_text(encoding="utf-8"))


def _image(name: str) -> Image.Image:
    return _decode((FIXTURES / name).read_bytes())


def _glyphs(name: str):
    return extract_glyphs(despeckle(ink_mask(_image(name))))


# --------------------------------------------------------------------------- #
# pixels: what is ink
# --------------------------------------------------------------------------- #


def test_coloured_decoys_are_not_ink():
    """Blue dots and the brown diagonal are decoys; only black is a glyph."""
    image = Image.new("RGB", (12, 4), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.point((1, 1), fill=(0, 0, 0))        # glyph ink
    draw.point((2, 1), fill=(0, 0, 255))      # blue speck
    draw.point((3, 1), fill=(92, 45, 5))      # brown stroke
    draw.point((4, 1), fill=(200, 200, 200))  # light grey
    mask = ink_mask(image)
    assert mask[1][1] == 1
    assert mask[1][2] == 0
    assert mask[1][3] == 0
    assert mask[1][4] == 0


def test_transparent_background_is_flattened_onto_white():
    """The portal's PNG is RGBA over black; a plain RGB conversion reads it all."""
    image = Image.new("RGBA", (10, 4), (0, 0, 0, 0))
    ImageDraw.Draw(image).point((5, 2), fill=(0, 0, 0, 255))
    import io

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    flattened = _decode(buffer.getvalue())
    assert flattened.getpixel((0, 0)) == (255, 255, 255)
    assert flattened.getpixel((5, 2)) == (0, 0, 0)
    assert sum(sum(row) for row in ink_mask(flattened)) == 1


def test_a_speck_is_dropped_and_a_glyph_is_kept():
    image = Image.new("RGB", (40, 20), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rectangle([2, 4, 14, 16], fill=(0, 0, 0))   # glyph: 143 px
    draw.point((30, 2), fill=(0, 0, 0))              # 1 px speck
    draw.rectangle([33, 10, 34, 11], fill=(0, 0, 0))  # 4 px speck
    mask = despeckle(ink_mask(image))
    assert mask[10][2] == 1
    assert mask[2][30] == 0
    assert mask[10][33] == 0


# --------------------------------------------------------------------------- #
# segmentation: exactly six spans, on real captchas
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", sorted(LABELS))
def test_segments_six_glyphs_from_a_real_captcha(name: str):
    glyphs = _glyphs(name)
    assert len(glyphs) == EXPECTED_LENGTH
    assert [g.left for g in glyphs] == sorted(g.left for g in glyphs)
    # Proportional widths: a fixed-pitch slice would produce equal ones.
    widths = {g.width for g in glyphs}
    assert len(widths) > 1
    for glyph in glyphs:
        assert glyph.width >= 1 and glyph.height >= 1
        assert glyph.ink > 0


def test_segment_repairs_too_many_and_too_few_spans():
    mask = [[0] * 30 for _ in range(10)]
    for start in (1, 6, 11, 16, 21, 26):
        for x in range(start, start + 3):
            for y in range(2, 8):
                mask[y][x] = 1
    assert len(segment(mask)) == 6
    merged = [[0] * 30 for _ in range(10)]
    for x in range(1, 29):
        for y in range(2, 8):
            merged[y][x] = 1
    assert len(segment(merged)) == 6


# --------------------------------------------------------------------------- #
# case: a ratio, not a pixel count
# --------------------------------------------------------------------------- #


def test_x_height_letters_are_lowercase_even_when_the_image_scales():
    """The same glyph at two scales must get the same verdict.

    This is the property that a pixel-count rule cannot have and the reason the
    rule divides by the image's own median height.
    """
    for name in ("3.png", "5.png"):
        glyphs = _glyphs(name)
        # every x-height letter in these two fixtures is lowercase
        for index, glyph in enumerate(glyphs):
            base = LABELS[name][index].lower()
            if base in X_HEIGHT:
                assert geometry_case(glyphs, index, base) == "lower", (name, index, base)


def test_descenders_are_lowercase_and_their_capitals_are_not():
    name = "6.png"  # yVRPBx: y descends, P sits on the baseline
    glyphs = _glyphs(name)
    assert LABELS[name] == "yVRPBx"
    assert geometry_case(glyphs, 0, "y") == "lower"
    assert geometry_case(glyphs, 3, "p") == "upper"


def test_ascender_letters_are_left_undecided():
    """``b``/``B`` are the same height; guessing would be worse than silence."""
    glyphs = _glyphs("2.png")  # Bek7uf: B, k and f are all full height
    for index, base in ((0, "b"), (2, "k"), (5, "f")):
        assert geometry_case(glyphs, index, base) is None


def test_digits_are_not_given_a_case():
    glyphs = _glyphs("4.png")  # 88x16Z
    assert geometry_case(glyphs, 0, "8") is None


def test_the_ratio_rule_survives_a_smaller_render():
    """The portal serves the captcha smaller than the captured fixtures.

    The fixtures were captured at ~46 px tall; the API hands over ~30 px. Both
    a descender and an x-height letter must survive the change of scale, which
    is the whole reason the rule is a ratio and the box floors are fractions.
    """
    expected = {
        "6.png": [(0, "y", "lower"), (1, "v", "upper"), (3, "p", "upper")],
        "7.png": [(1, "p", "lower")],
    }
    for name, checks in expected.items():
        image = _image(name)
        shrunk = image.resize(
            (round(image.width * 0.75), round(image.height * 0.75)), Image.LANCZOS
        )
        buffer = io.BytesIO()
        shrunk.save(buffer, format="PNG")
        glyphs = extract_glyphs(despeckle(ink_mask(_decode(buffer.getvalue()))))
        assert len(glyphs) == EXPECTED_LENGTH, name
        for index, base, verdict in checks:
            assert geometry_case(glyphs, index, base) == verdict, (name, index, base)


def test_the_ratio_thresholds_stay_ordered():
    """A mis-ordered pair of thresholds would silently invert every case call."""
    assert 0 <= X_RATIO < CAP_RATIO <= 1.3
    assert DESCENDERS and COMPONENT_FLOOR < 1
    assert EXPECTED_LENGTH == 6


# --------------------------------------------------------------------------- #
# the bank
# --------------------------------------------------------------------------- #


def test_bank_says_nothing_about_a_letter_it_has_never_seen():
    bank = GlyphBank()
    glyph = _glyphs("1.png")[0]
    letter, score = bank.case_for("s", glyph.vector)
    assert letter == "" and score < 0


def test_bank_answers_the_case_it_was_taught(tmp_path):
    bank = GlyphBank(tmp_path / "bank.json")
    learned = 0
    for name, truth in LABELS.items():
        glyphs = _glyphs(name)
        learned += bank.learn(truth, glyphs)
    bank.save()
    assert learned > 0
    assert bank.characters > 0

    reloaded = GlyphBank(tmp_path / "bank.json")
    assert reloaded.characters == bank.characters
    for char, rows in bank.entries.items():
        assert reloaded.entries[char], char
        for stored, _count in rows:
            assert len(stored) == 400

    # A glyph the bank was taught is recognised as itself.
    glyphs = _glyphs("1.png")
    assert bank.case_for("s", glyphs[0].vector)[0] == "S"
    assert bank.case_for("n", glyphs[2].vector)[0] == "N"


def test_learning_a_confirmed_answer_records_every_glyph(tmp_path):
    bank = GlyphBank(tmp_path / "bank.json")
    added = bank.learn("yS7nXE", _glyphs("9.png"))
    assert added == 6
    assert bank.path is not None and bank.path.exists()
    assert sorted(bank.entries) == sorted("yS7nXE")


def test_learning_rejects_an_answer_that_does_not_match_the_image(tmp_path):
    reader = CaptchaReader(bank=GlyphBank(tmp_path / "bank.json"))
    with pytest.raises(CaptchaUnavailable):
        reader.learn((FIXTURES / "9.png").read_bytes(), "abc")


# --------------------------------------------------------------------------- #
# the switches
# --------------------------------------------------------------------------- #


def test_autosubmit_needs_every_switch_and_a_non_production_build():
    """The blind path is gated three ways and refuses production outright."""
    from app.core.settings import Settings

    def build(**overrides: object) -> Settings:
        # ``_env_file=None`` so the assertion is about the *defaults* this code
        # ships, not about the switches a developer's ``.env`` happens to carry.
        return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]

    assert build().captcha_autosubmit_allowed is False
    assert build(captcha_ocr_enabled=True).captcha_autosubmit_allowed is False
    assert (
        build(captcha_ocr_enabled=True, captcha_ocr_autofill=True)
        .captcha_autosubmit_allowed
        is False
    )
    assert (
        build(
            captcha_ocr_enabled=True,
            captcha_ocr_autofill=True,
            captcha_ocr_autosubmit=True,
        ).captcha_autosubmit_allowed
        is True
    )
    assert (
        build(
            captcha_ocr_enabled=True,
            captcha_ocr_autofill=True,
            captcha_ocr_autosubmit=True,
            app_env="production",
        ).captcha_autosubmit_allowed
        is False
    )


# --------------------------------------------------------------------------- #
# the read (needs the optional engine)
# --------------------------------------------------------------------------- #


def _engine_or_skip():
    pytest.importorskip("ddddocr", reason="ddddocr is optional (requirements-ocr.txt)")
    return CaptchaReader()


def test_read_returns_six_characters_for_every_fixture():
    reader = _engine_or_skip()
    for name in sorted(LABELS):
        read = reader.read((FIXTURES / name).read_bytes())
        assert len(read.text) == EXPECTED_LENGTH, (name, read.text)
        assert read.length_ok, (name, read.text, read.engine_text)
        assert len(read.chars) == EXPECTED_LENGTH


def test_read_gets_the_characters_right_and_beats_the_engine_on_case():
    """The characters must be right; the case must be better than the engine alone.

    The engine on its own lands about half the letters, because it prefers
    lowercase. Geometry and the bank have to move that number, or the module
    has no reason to exist.
    """
    reader = _engine_or_skip()
    characters = cases = engines = letters = 0
    for name, truth in LABELS.items():
        read = reader.read((FIXTURES / name).read_bytes())
        characters += sum(1 for a, b in zip(read.text, truth) if a == b)
        cases += sum(1 for a, b in zip(read.text, truth) if b.isalpha() and a == b)
        engines += sum(1 for a, b in zip(read.engine_text, truth) if b.isalpha() and a == b)
        letters += sum(1 for b in truth if b.isalpha())
    assert characters >= 0.85 * len(LABELS) * EXPECTED_LENGTH
    assert cases > engines, (cases, engines, letters)
    assert cases >= 0.75 * letters


def test_annotate_draws_a_bigger_picture_with_the_labels():
    reader = _engine_or_skip()
    raw = (FIXTURES / "9.png").read_bytes()
    read = reader.read(raw)
    marked = Image.open(io.BytesIO(annotate(raw, read)))
    source = Image.open(io.BytesIO(raw))
    assert marked.width >= source.width * 2
    assert marked.height > source.height
