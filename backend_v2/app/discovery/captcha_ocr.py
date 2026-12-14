"""Reading the portal's six-character captcha, with a human still in the loop.

Why this exists at all: the GePNIC listing and document endpoints are behind a
captcha, and the portal draws it on *every* listing page. The rule that the
software never solves a challenge is not repealed here — it is narrowed. A
human still owns the answer; this module only produces a first guess so the
multi-page walk does not cost a person thirty readings a night. The guess is
filled into the box and a person confirms it (``captcha_autofill``), or it is
kept as a suggestion in the log. It is never submitted blind unless the reader
reports itself confident *and* the operator turned auto-submit on.

What the image actually contains (measured, not assumed):

* white background, black glyphs, and decoy marks in **two** colours: pure
  blue dots and a brown diagonal stroke. Both are chromatic, the glyphs are
  achromatic, so ``max(r,g,b) - min(r,g,b) > 40`` separates them. Thresholding
  on darkness alone keeps the brown stroke and then a "1" swallows its
  neighbour, which is how the first splitter failed.
* many small dark specks, 2-31 px, which are not glyphs. They are dropped by
  connected-component size, because a speck inside a column corrupts a glyph's
  height and therefore its case.
* glyphs of **proportional** width (12-30 px) and random vertical offset and
  scale. So there is no fixed pitch to slice on, and absolute rows mean
  nothing: the same ``S`` spans 18 px in one place and 21 px in another.

That last point is why case is decided by a template bank first and geometry
second, and why the two are reported separately: a bank of human-confirmed
glyphs answers "is this the capital or the small one" exactly, while geometry
can only answer it for the letters whose two cases differ in height (the
x-height letters and the descenders). For ``b``/``B`` and friends no amount of
measurement helps — they are the same height — and there the engine's own
opinion is used and the read is marked as not confident.
"""

from __future__ import annotations

import base64
import io
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from PIL import Image

EXPECTED_LENGTH = 6

# A pixel is a decoy when one channel dominates: the blue dots and the brown
# stroke are both strongly chromatic, the glyphs are pure black.
CHROMA_MARGIN = 40
DARK_LUMA = 100
# Components smaller than this are specks. Glyphs are 50-170 px; the detached
# parts of a glyph (the dot of an i, the bar of a t) are 10-30 px, so the floor
# stays low and the column test below removes the rest.
MIN_COMPONENT_PIXELS = 8
# A component is a glyph, not a speck, once it reaches this fraction of the
# smallest of the six largest components in the image.
COMPONENT_FLOOR = 0.5
# A column belongs to a glyph only if it carries this fraction of the glyph's
# own width as ink, which also ignores a hairline left by a speck that survived
# the size filter. A fraction, not a count, because the same captcha is served
# ~30 px tall through the API and ~46 px tall when rendered.
MIN_INK_COLUMN_RATIO = 0.12
# The segmenter's coarser test: this many dark pixels make a column "filled"
# when it is splitting a joined pair, where a stray hairline must not create a
# gap of its own.
MIN_INK_COLUMN = 2

GLYPH_GRID = 20
BANK_TRUST = 0.80

# Lowercase letters that hang below the baseline, and the ones that reach the
# cap line and below, and the ones that sit between the baseline and the
# x-height. The first two sets are what geometry can decide; the ascenders are
# the same height in both cases and are left to the bank.
DESCENDERS = frozenset("gpqy")
ASCENDERS = frozenset("bdfhiklt")
X_HEIGHT = frozenset("acemnorsuvwxz")

# A glyph must hang this fraction of the image's median glyph height below the
# baseline to count as a descender, and its height must be this fraction of the
# median to count as a cap. Both are fractions, never pixel counts: the portal
# serves the same captcha at ~30 px tall through the API and ~46 px tall when
# rendered, and a fixed 3 px tolerance would swallow a lowercase `g` on the
# small render while flagging a capital `B` on the large one.
DESCENT_RATIO = 0.15
CAP_RATIO = 0.97
X_RATIO = 0.85


class CaptchaUnavailable(RuntimeError):
    """Raised when the OCR engine is not installed or the image is unreadable."""


# --------------------------------------------------------------------------- #
# pixels
# --------------------------------------------------------------------------- #


def _decode(image_bytes: bytes) -> Image.Image:
    try:
        image = Image.open(io.BytesIO(image_bytes))
        image.load()
    except Exception as exc:  # noqa: BLE001 - any decoder failure is the same
        raise CaptchaUnavailable(f"not a readable image: {exc}") from exc
    # Alpha trap: the portal's captcha is RGBA with a transparent background and
    # black under the transparency, so a plain convert("RGB") paints the whole
    # image black and the read is nonsense. Flatten onto white first.
    if image.mode in {"RGBA", "LA", "PA"} or "transparency" in image.info:
        rgba = image.convert("RGBA")
        return Image.alpha_composite(
            Image.new("RGBA", rgba.size, (255, 255, 255, 255)), rgba
        ).convert("RGB")
    return image.convert("RGB")


def ink_mask(image: Image.Image) -> list[list[int]]:
    """1 where the pixel is glyph ink, 0 for background and coloured decoys."""
    width, height = image.size
    pixels = image.load()
    mask = [[0] * width for _ in range(height)]
    for y in range(height):
        row = mask[y]
        for x in range(width):
            r, g, b = pixels[x, y]
            if max(r, g, b) - min(r, g, b) > CHROMA_MARGIN:
                continue
            if (r + g + b) / 3 < DARK_LUMA:
                row[x] = 1
    return mask


def _components(mask: list[list[int]]) -> list[list[tuple[int, int]]]:
    height = len(mask)
    width = len(mask[0]) if height else 0
    seen = [[0] * width for _ in range(height)]
    found: list[list[tuple[int, int]]] = []
    for sy in range(height):
        for sx in range(width):
            if not mask[sy][sx] or seen[sy][sx]:
                continue
            stack = [(sx, sy)]
            seen[sy][sx] = 1
            points: list[tuple[int, int]] = []
            while stack:
                cx, cy = stack.pop()
                points.append((cx, cy))
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        nx, ny = cx + dx, cy + dy
                        if 0 <= nx < width and 0 <= ny < height and mask[ny][nx] and not seen[ny][nx]:
                            seen[ny][nx] = 1
                            stack.append((nx, ny))
            found.append(points)
    return found


def despeckle(mask: list[list[int]]) -> list[list[int]]:
    """Drop the specks, keeping the six glyphs and their detached parts.

    The generator scatters dark specks of 2-31 px around the glyphs, and a
    speck inside a glyph's column changes that glyph's height, which is what
    the case rule measures. The floor is therefore relative to the glyphs' own
    size, not an absolute pixel count: the six largest components are the
    glyphs, and anything under a third of the smallest of those is noise.
    """
    parts = _components(mask)
    if not parts:
        return mask
    sizes = sorted((len(part) for part in parts), reverse=True)
    reference = sizes[:EXPECTED_LENGTH][-1] if sizes else 0
    floor = max(MIN_COMPONENT_PIXELS, reference * COMPONENT_FLOOR)
    clean = [[0] * len(mask[0]) for _ in range(len(mask))]
    for part in parts:
        if len(part) >= floor:
            for x, y in part:
                clean[y][x] = 1
    return clean


def _column_counts(mask: list[list[int]]) -> list[int]:
    height = len(mask)
    width = len(mask[0]) if height else 0
    return [sum(mask[y][x] for y in range(height)) for x in range(width)]


def segment(
    mask: list[list[int]], want: int = EXPECTED_LENGTH
) -> list[tuple[int, int]]:
    """Split the ink into exactly ``want`` horizontal spans.

    The glyphs are proportional and sometimes touch, so the split is repaired
    rather than assumed: too many spans are merged at the narrowest gap (a
    speck or the detached dot of an ``i``), too few are split at the emptiest
    interior column (two touching glyphs). Both repairs are deterministic and
    reported nowhere, because they are how the image is read, not a decision
    about the portal.
    """
    counts = _column_counts(mask)
    width = len(counts)
    filled = [count >= MIN_INK_COLUMN for count in counts]

    spans: list[list[int]] = []
    start: int | None = None
    for x in range(width + 1):
        on = filled[x] if x < width else False
        if on and start is None:
            start = x
        elif not on and start is not None:
            spans.append([start, x - 1])
            start = None

    while len(spans) > want:
        gaps = sorted((spans[i + 1][0] - spans[i][1], i) for i in range(len(spans) - 1))
        _, index = gaps[0]
        spans[index] = [spans[index][0], spans[index + 1][1]]
        del spans[index + 1]

    while 0 < len(spans) < want:
        index = max(range(len(spans)), key=lambda i: spans[i][1] - spans[i][0])
        left, right = spans[index]
        interior = [(counts[x], x) for x in range(left + 1, right)]
        if not interior:
            break
        _, cut = min(interior)
        spans[index:index + 1] = [[left, cut - 1], [cut + 1, right]]

    return [(a, b) for a, b in spans if b >= a]


def _ink_box(
    mask: list[list[int]],
    left: int,
    right: int,
    minimum: int = 1,
) -> tuple[int, int, int, int] | None:
    """The glyph's box, ignoring rows and columns that only a speck touches.

    The row floor is one pixel: specks are already gone by the time a box is
    measured, and a 2 px floor cut the tail off a lowercase ``p`` once the
    captcha was rendered smaller (22/23 decided correctly instead of 20/22 at
    three-quarter scale). The column floor stays a fraction of the glyph's own
    width, which is what makes the box the same at 30 px and at 46 px tall.
    """
    height = len(mask)
    rows = [y for y in range(height) if sum(mask[y][x] for x in range(left, right + 1)) >= minimum]
    if not rows:
        return None
    top, bottom = min(rows), max(rows)
    column_floor = max(1, round((right - left + 1) * MIN_INK_COLUMN_RATIO))
    columns = [
        x for x in range(left, right + 1)
        if sum(mask[y][x] for y in range(top, bottom + 1)) >= column_floor
    ]
    if not columns:
        return None
    return min(columns), top, max(columns), bottom


def normalise(mask: list[list[int]], box: tuple[int, int, int, int]) -> tuple[float, ...]:
    """A scale- and position-free signature of one glyph.

    The glyph is fitted inside the grid **without stretching it**, because the
    generator jitters each glyph's width and height independently: a stretched
    ``e`` from a wide render only matches a stretched ``e`` from a wide render.
    Preserving the aspect ratio and centring the result took same-letter
    matching from 26/40 to 27/40 in the normalisation sweep, and it is the only
    setting in that sweep that did not lose ground, so the box's shape stays
    meaningful instead of being flattened into a square.
    """
    x0, y0, x1, y1 = box
    source = Image.new("L", (x1 - x0 + 1, y1 - y0 + 1), 0)
    pixels = source.load()
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            if mask[y][x]:
                pixels[x - x0, y - y0] = 255
    scale = GLYPH_GRID / max(source.width, source.height)
    width = max(1, min(GLYPH_GRID, round(source.width * scale)))
    height = max(1, min(GLYPH_GRID, round(source.height * scale)))
    fitted = source.resize((width, height), Image.BILINEAR)
    canvas = Image.new("L", (GLYPH_GRID, GLYPH_GRID), 0)
    canvas.paste(fitted, ((GLYPH_GRID - width) // 2, (GLYPH_GRID - height) // 2))
    values = list(canvas.getdata())
    mean = sum(values) / len(values)
    return tuple(value - mean for value in values)


def cosine(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    dot = sum(u * v for u, v in zip(a, b))
    na = sum(u * u for u in a) ** 0.5
    nb = sum(v * v for v in b) ** 0.5
    if not na or not nb:
        return -1.0
    return dot / (na * nb)


# --------------------------------------------------------------------------- #
# one glyph
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class Glyph:
    left: int
    right: int
    top: int
    bottom: int
    ink: int
    vector: tuple[float, ...]

    @property
    def height(self) -> int:
        return self.bottom - self.top + 1

    @property
    def width(self) -> int:
        return self.right - self.left + 1


def extract_glyphs(mask: list[list[int]], want: int = EXPECTED_LENGTH) -> list[Glyph]:
    glyphs: list[Glyph] = []
    for left, right in segment(mask, want):
        box = _ink_box(mask, left, right)
        if box is None:
            continue
        x0, y0, x1, y1 = box
        ink = sum(
            1
            for y in range(y0, y1 + 1)
            for x in range(x0, x1 + 1)
            if mask[y][x]
        )
        glyphs.append(Glyph(left=x0, right=x1, top=y0, bottom=y1, ink=ink,
                            vector=normalise(mask, box)))
    return glyphs


# --------------------------------------------------------------------------- #
# case, from the glyph's own shape
# --------------------------------------------------------------------------- #


def geometry_case(glyphs: list[Glyph], index: int, base: str) -> str | None:
    """``"upper"``/``"lower"`` when the shape decides it, else ``None``.

    The measure is a *ratio*, never a pixel count, because the generator jitters
    each glyph's scale: the same ``S`` is 18 px in one image and 21 px in the
    next. What does not change is where a glyph starts relative to the image's
    own baseline. Every glyph sits on that baseline, so ``baseline - top`` is
    the glyph's height with the jitter removed, and dividing by the image's
    median height gives the font's own ``x-height : cap-height`` ratio, about
    0.78 for this portal's font.

    That ratio answers the twenty x-height letters outright: ``n s u v x z``
    cannot reach the cap line, so a short glyph is lowercase and a tall one is
    uppercase. It cannot answer the ascender letters (``b d f h i k l t``),
    which are the same height in both cases; those return ``None`` and are left
    to the template bank or the engine. Only the bottom edge is used for the
    descenders, and only when the glyph hangs clearly below the baseline.
    """
    if not (0 <= index < len(glyphs)) or not base.isalpha():
        return None
    glyph = glyphs[index]
    baseline = Counter(g.bottom for g in glyphs).most_common(1)[0][0]
    heights = sorted(baseline - g.top for g in glyphs)
    median = heights[len(heights) // 2] if heights else 0
    if median <= 0:
        return None

    descends = glyph.bottom > baseline + max(1, round(median * DESCENT_RATIO))
    if base in DESCENDERS:
        return "lower" if descends else "upper"
    if base in ASCENDERS or base not in X_HEIGHT:
        return None
    # No shortcut on `descends` here: a capital ``R`` in this font hooks below
    # the baseline, and reading that as lowercase is how ``tpU5R8`` became
    # ``tpU5r8``.
    ratio = (baseline - glyph.top) / median
    if ratio >= CAP_RATIO:
        return "upper"
    if ratio <= X_RATIO:
        return "lower"
    return None


# --------------------------------------------------------------------------- #
# the template bank
# --------------------------------------------------------------------------- #


class GlyphBank:
    """Human-confirmed glyphs, keyed by the character they were confirmed to be.

    The bank is the only part of this module that learns. It is written by a
    person's answer and read only to choose between the two cases of a letter
    the engine already identified, so a bad entry can cost one character, never
    a wrong character.
    """

    version = 1

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self.entries: dict[str, list[tuple[tuple[float, ...], int]]] = {}
        if self.path is not None:
            self.load()

    # -- persistence ------------------------------------------------------ #

    def load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if payload.get("version") != self.version:
            return
        entries: dict[str, list[tuple[tuple[float, ...], int]]] = {}
        for char, rows in (payload.get("glyphs") or {}).items():
            restored = []
            for row in rows:
                raw = base64.b64decode(row["v"])
                if len(raw) != GLYPH_GRID * GLYPH_GRID:
                    continue
                vector = tuple((byte - 128) / 8.0 for byte in raw)
                restored.append((vector, int(row.get("n", 1))))
            if restored:
                entries[char] = restored
        self.entries = entries

    def save(self, path: Path | str | None = None) -> None:
        if path is not None:
            self.path = Path(path)
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.version,
            "glyphs": {
                char: [
                    {"v": base64.b64encode(
                        bytes(max(0, min(255, round(value * 8 + 128))) for value in vector)
                    ).decode("ascii"), "n": count}
                    for vector, count in rows
                ]
                for char, rows in sorted(self.entries.items())
            },
        }
        self.path.write_text(json.dumps(payload, indent=1), encoding="utf-8")

    # -- use -------------------------------------------------------------- #

    def case_for(self, base: str, vector: tuple[float, ...]) -> tuple[str, float]:
        """The closest confirmed glyph for this letter, whatever its case."""
        best = ("", -1.0)
        for char, rows in self.entries.items():
            if char.lower() != base.lower():
                continue
            for stored, _count in rows:
                score = cosine(vector, stored)
                if score > best[1]:
                    best = (char, score)
        return best

    def learn(self, text: str, glyphs: list[Glyph]) -> int:
        """Record confirmed glyphs. Returns how many were added.

        A bank that knows where it lives saves itself, because the only reason
        to learn is so the next read is better: a confirmation that lives in
        memory until some later call would be lost on the next process.
        """
        added = 0
        for index, char in enumerate(text):
            if index >= len(glyphs) or not char.isalnum():
                continue
            rows = self.entries.setdefault(char, [])
            vector = glyphs[index].vector
            for position, (stored, count) in enumerate(rows):
                if cosine(vector, stored) > 0.97:
                    rows[position] = (stored, count + 1)
                    break
            else:
                rows.append((vector, 1))
                added += 1
        if self.path is not None:
            self.save()
        return added

    @property
    def characters(self) -> int:
        return len(self.entries)


# --------------------------------------------------------------------------- #
# the character engine
# --------------------------------------------------------------------------- #


class CharacterEngine(Protocol):
    def read(self, image: Image.Image) -> str: ...

    def read_glyph(self, image: Image.Image, glyph: "Glyph") -> str: ...


def _prepare_png(image: Image.Image, scale: int, cleaned: bool, invert: bool) -> bytes:
    """One input variant: decoys gone (or not), upscaled, optionally inverted."""
    if cleaned:
        mask = despeckle(ink_mask(image))
        height = len(mask)
        width = len(mask[0]) if height else 0
        base = Image.new("RGB", (width, height), (255, 255, 255))
        pixels = base.load()
        for y in range(height):
            for x in range(width):
                if mask[y][x]:
                    pixels[x, y] = (0, 0, 0)
    else:
        # Alpha trap: compositing onto black reads the whole image as ink.
        base = Image.alpha_composite(
            Image.new("RGBA", image.size, (255, 255, 255, 255)), image.convert("RGBA")
        ).convert("RGB")
    if invert:
        base = Image.eval(base, lambda value: 255 - value)
    if scale > 1:
        base = base.resize((base.width * scale, base.height * scale), Image.NEAREST)
    buffer = io.BytesIO()
    base.save(buffer, format="PNG")
    return buffer.getvalue()


class DdddOcrEngine:
    """ddddocr, asked several times and voted, because one pass is ~50% on case.

    The engine is good at *what* the character is (7/8 of the benchmark strings
    are read correctly once case is ignored) and poor at case, which is exactly
    the split of duties this module is built around. Several scalings are read
    and voted per position; a pass that does not return six characters does not
    vote, and when no pass is that clean the most common read is returned as-is
    rather than an empty string, because a short guess is still a guess.
    """

    def __init__(self) -> None:
        try:
            import ddddocr  # noqa: PLC0415 - optional, imported where used
        except Exception as exc:  # noqa: BLE001
            raise CaptchaUnavailable(
                "ddddocr is not installed (pip install -r requirements-ocr.txt)"
            ) from exc
        self._engine = ddddocr.DdddOcr(show_ad=False)

    def read(self, image: Image.Image) -> str:
        reads: list[str] = []
        for scale in (1, 2, 3, 4):
            for cleaned in (True, False):
                for invert in (False, True):
                    try:
                        reads.append(
                            self._engine.classification(
                                _prepare_png(image, scale, cleaned, invert)
                            )
                        )
                    except Exception:  # noqa: BLE001 - one bad pass must not sink the read
                        continue
        whole = [text for text in reads if len(text) == EXPECTED_LENGTH]
        if whole:
            votes: list[Counter[str]] = [Counter() for _ in range(EXPECTED_LENGTH)]
            for text in whole:
                for index, char in enumerate(text):
                    votes[index][char] += 1
            return "".join(
                sorted(vote.items(), key=lambda item: (-item[1], item[0]))[0][0]
                for vote in votes
            )
        if not reads:
            return ""
        return Counter(reads).most_common(1)[0][0]

    def read_glyph(self, image: Image.Image, glyph: Glyph) -> str:
        """Read one glyph alone, for when the whole-string read is short.

        A whole read is better than six single ones because the model has
        context, but a whole read that drops a character (``Bek7uf`` came back
        as ``bek7u``) loses text that no amount of case logic can recover.
        """
        mask = despeckle(ink_mask(image))
        pad = 2
        x0 = max(0, glyph.left - pad)
        x1 = min(len(mask[0]) - 1, glyph.right + pad)
        y0 = max(0, glyph.top - pad)
        y1 = min(len(mask) - 1, glyph.bottom + pad)
        patch = Image.new("RGB", (x1 - x0 + 1, y1 - y0 + 1), (255, 255, 255))
        pixels = patch.load()
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                if mask[y][x]:
                    pixels[x - x0, y - y0] = (0, 0, 0)
        patch = patch.resize((patch.width * 4, patch.height * 4), Image.NEAREST)
        buffer = io.BytesIO()
        patch.save(buffer, format="PNG")
        try:
            return self._engine.classification(buffer.getvalue())
        except Exception:  # noqa: BLE001
            return ""


# --------------------------------------------------------------------------- #
# the read
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class CharRead:
    char: str
    identity: str
    case: str
    case_source: str  # "digit" | "bank" | "geometry" | "engine" | "unknown"
    similarity: float = 0.0
    geometry: str | None = None
    agrees: bool = False


@dataclass(slots=True)
class CaptchaRead:
    text: str
    engine_text: str
    chars: list[CharRead] = field(default_factory=list)
    glyphs: list[Glyph] = field(default_factory=list)
    length_ok: bool = False

    @property
    def confident(self) -> bool:
        """Every character was decided by evidence, not by the engine's mood.

        This is the only property an auto-submit may consult, and it says
        nothing about the portal's answer: a confident read is still a guess.
        """
        if not self.length_ok:
            return False
        return all(
            char.case_source in {"digit", "bank", "geometry"} and char.agrees
            for char in self.chars
        )

    def cases(self) -> str:
        return "".join(char.case_source for char in self.chars)

    def explaining(self) -> str:
        return " ".join(
            f"{c.char}[{c.case_source}{'' if c.agrees else '?'}]" for c in self.chars
        )


class CaptchaReader:
    def __init__(self, engine: CharacterEngine | None = None, bank: GlyphBank | None = None) -> None:
        self._engine = engine
        self.bank = bank

    @property
    def engine(self) -> CharacterEngine:
        if self._engine is None:
            self._engine = DdddOcrEngine()
        return self._engine

    def read(self, image_bytes: bytes) -> CaptchaRead:
        image = _decode(image_bytes)
        glyphs = extract_glyphs(despeckle(ink_mask(image)))
        engine_text = self.engine.read(image)

        # The whole-string read is preferred, but when it comes back short or
        # with a gap every glyph is also offered to the engine on its own. A
        # single glyph read is weaker, so it only ever fills a hole.
        identities = list(engine_text[:EXPECTED_LENGTH])
        identities += ["?"] * (EXPECTED_LENGTH - len(identities))
        if "" in identities or "?" in identities:
            for index, glyph in enumerate(glyphs[:EXPECTED_LENGTH]):
                if identities[index] not in {"", "?"}:
                    continue
                alone = self.engine.read_glyph(image, glyph)
                if len(alone) == 1:
                    identities[index] = alone
        engine_text = "".join(identities)
        length_ok = len(glyphs) == EXPECTED_LENGTH and all(c not in {"", "?"} for c in identities)

        chars: list[CharRead] = []
        for index in range(EXPECTED_LENGTH):
            identity = identities[index] if index < len(identities) else "?"
            base = identity.lower()
            if index >= len(glyphs) or not base.isalpha():
                case = "digit" if base.isdigit() else "unknown"
                chars.append(CharRead(identity, identity, case,
                                      "digit" if base.isdigit() else "unknown"))
                continue
            decided, similarity = (self.bank.case_for(base, glyphs[index].vector)
                                   if self.bank is not None else ("", -1.0))
            geometric = geometry_case(glyphs, index, base)
            engine_case = "upper" if identity.isupper() else "lower"

            if decided and similarity >= BANK_TRUST:
                source, char = "bank", decided
                agrees = (geometric is None or geometric == ("upper" if char.isupper() else "lower"))
            elif geometric is not None:
                source = "geometry"
                char = base.upper() if geometric == "upper" else base
                agrees = not decided or decided == char
            else:
                source = "engine"
                char = identity
                agrees = False
            chars.append(CharRead(char, identity,
                                  "upper" if char.isupper() else "lower", source,
                                  similarity, geometric, agrees))

        return CaptchaRead(
            text="".join(char.char for char in chars),
            engine_text=engine_text,
            chars=chars,
            glyphs=glyphs,
            length_ok=length_ok,
        )

    def learn(self, image_bytes: bytes, confirmed: str) -> int:
        """Feed a human-confirmed answer back into the bank."""
        if self.bank is None:
            raise CaptchaUnavailable("no glyph bank configured")
        image = _decode(image_bytes)
        glyphs = extract_glyphs(despeckle(ink_mask(image)))
        if len(glyphs) != len(confirmed):
            raise CaptchaUnavailable(
                f"the image yields {len(glyphs)} glyphs but {len(confirmed)} characters were confirmed"
            )
        added = self.bank.learn(confirmed, glyphs)
        return added


def annotate(image_bytes: bytes, read: CaptchaRead, scale: int = 3) -> bytes:
    """The read, drawn over the captcha so a person can check it at a glance."""
    from PIL import ImageDraw  # noqa: PLC0415 - only the debug path needs it

    image = _decode(image_bytes)
    wide = image.width * scale
    tall = image.height * scale + 14
    canvas = Image.new("RGB", (wide, tall), (255, 255, 255))
    canvas.paste(image.resize((image.width * scale, image.height * scale), Image.NEAREST), (0, 0))
    draw = ImageDraw.Draw(canvas)
    for index, glyph in enumerate(read.glyphs):
        colour = (0, 128, 0) if index < len(read.chars) and read.chars[index].case_source != "engine" else (200, 100, 0)
        draw.rectangle(
            [glyph.left * scale, glyph.top * scale, (glyph.right + 1) * scale - 1, (glyph.bottom + 1) * scale - 1],
            outline=colour,
        )
        label = read.chars[index].char if index < len(read.chars) else "?"
        draw.text((glyph.left * scale + 1, image.height * scale), label, fill=colour)
    buffer = io.BytesIO()
    canvas.save(buffer, format="PNG")
    return buffer.getvalue()
