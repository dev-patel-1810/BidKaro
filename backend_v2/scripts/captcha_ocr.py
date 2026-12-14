"""Read a captcha image, score the reader, or teach it a confirmed answer.

Run from ``backend_v2``:

    # read one image and draw what the reader saw
    python scripts/captcha_ocr.py read shot.png --annotate shot.marked.png

    # read every image in a folder
    python scripts/captcha_ocr.py read storage/captures --annotate out/

    # score against the labelled fixtures, with and without the glyph bank
    python scripts/captcha_ocr.py bench

    # teach the bank a human-confirmed answer (this is the whole learning loop)
    python scripts/captcha_ocr.py learn shot.png --text yS7nXE

The reader never submits anything and never writes an answer to the portal. It
answers "what do these six characters most likely say, and which part of that
answer is evidence versus a guess".
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in {None, ""}:  # allow `python scripts/captcha_ocr.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.settings import get_settings  # noqa: E402
from app.discovery.captcha_ocr import (  # noqa: E402
    EXPECTED_LENGTH,
    CaptchaReader,
    CaptchaRead,
    CaptchaUnavailable,
    GlyphBank,
    _decode,
    annotate,
    despeckle,
    extract_glyphs,
    ink_mask,
)

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp"}
LABELS = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "captcha" / "labels.json"


def _bank(path: str | None) -> GlyphBank:
    settings = get_settings()
    return GlyphBank(Path(path) if path else settings.captcha_ocr_bank_path)


def _report(name: str, read: CaptchaRead) -> None:
    flag = "confident" if read.confident else "not confident"
    print(f"{name}: {read.text!r}  (engine {read.engine_text!r}, {flag})")
    print(f"    {read.explaining()}")
    if not read.confident:
        guesses = [c.char for c in read.chars if c.case_source in {"engine", "unknown"}]
        if guesses:
            print(f"    check by eye: {''.join(guesses)} (case came from the engine, not evidence)")


def _images(target: Path) -> list[Path]:
    if target.is_dir():
        return sorted(p for p in target.rglob("*") if p.suffix.lower() in IMAGE_SUFFIXES)
    return [target]


def command_read(args: argparse.Namespace) -> int:
    reader = CaptchaReader(bank=_bank(args.bank))
    target = Path(args.image)
    images = _images(target)
    if not images:
        print(f"no images under {target}", file=sys.stderr)
        return 2

    out_dir = Path(args.annotate) if args.annotate and len(images) > 1 else None
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)

    failures = 0
    results = []
    for path in images:
        raw = path.read_bytes()
        try:
            read = reader.read(raw)
        except CaptchaUnavailable as exc:
            print(f"{path.name}: {exc}", file=sys.stderr)
            failures += 1
            continue
        _report(str(path.relative_to(target) if path.is_dir() else path.name), read)
        results.append({"image": str(path), "text": read.text, "engine": read.engine_text,
                        "confident": read.confident, "chars": read.explaining()})
        if args.annotate:
            destination = (out_dir / f"{path.stem}.marked.png") if out_dir else Path(args.annotate)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(annotate(raw, read))
            print(f"    marked image: {destination}")

    if args.json:
        print(json.dumps(results, indent=1))
    print(f"\n{len(results)} read, {failures} unreadable, bank holds {reader.bank.characters} characters")
    return 0 if not failures else 1


def command_learn(args: argparse.Namespace) -> int:
    bank = _bank(args.bank)
    reader = CaptchaReader(bank=bank)
    path = Path(args.image)
    added = reader.learn(path.read_bytes(), args.text)
    print(f"learned {added} new glyphs from {path.name!r} as {args.text!r}; "
          f"bank holds {bank.characters} characters at {bank.path}")
    return 0


def _score(truth: str, text: str) -> tuple[bool, bool, int, int, int]:
    exact = text == truth
    insensitive = text.lower() == truth.lower()
    characters = sum(1 for a, b in zip(text, truth) if a == b) + abs(len(text) - len(truth))
    letters = sum(1 for b in truth if b.isalpha())
    cases = sum(1 for a, b in zip(text, truth) if b.isalpha() and a == b)
    return exact, insensitive, characters, cases, letters


def command_bench(args: argparse.Namespace) -> int:
    fixtures = Path(args.fixtures)
    labels = json.loads((fixtures / "labels.json").read_text(encoding="utf-8"))
    reader = CaptchaReader(bank=_bank(args.bank))

    print(f"fixtures: {len(labels)} labelled captchas in {fixtures}")
    for with_bank in (False, True):
        header = "with the glyph bank (leave-one-out)" if with_bank else "without a bank (first run)"
        totals = [0, 0, 0, 0, 0]
        for name, truth in labels.items():
            if with_bank:
                held_out = GlyphBank()
                for other, label in labels.items():
                    if other == name:
                        continue
                    glyphs = extract_glyphs(despeckle(ink_mask(_decode((fixtures / other).read_bytes()))))
                    held_out.learn(label, glyphs)
                read = CaptchaReader(bank=held_out).read((fixtures / name).read_bytes())
            else:
                read = reader.read((fixtures / name).read_bytes())
            exact, insensitive, characters, cases, letters = _score(truth, read.text)
            totals = [totals[0] + exact, totals[1] + insensitive, totals[2] + characters,
                      totals[3] + cases, totals[4] + letters]
            mark = "" if exact else (" (case only)" if insensitive else "")
            print(f"  {truth:8} -> {read.text:8}{mark}")
        count = len(labels)
        print(f"  {header}")
        print(f"    exact {totals[0]}/{count}  case-insensitive {totals[1]}/{count}  "
              f"characters {totals[2]}/{count * EXPECTED_LENGTH}  case {totals[3]}/{totals[4]}")
        print()
    return 0


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bank", help=f"glyph bank path (default {settings.captcha_ocr_bank_path})")
    sub = parser.add_subparsers(dest="command", required=True)

    read = sub.add_parser("read", help="read one image or a folder of images")
    read.add_argument("image")
    read.add_argument("--annotate", help="write a marked-up copy here (file or folder)")
    read.add_argument("--json", action="store_true", help="also print machine-readable results")
    read.set_defaults(handler=command_read)

    bench = sub.add_parser("bench", help="score the reader against the labelled fixtures")
    bench.add_argument("--fixtures", default=str(LABELS.parent))
    bench.set_defaults(handler=command_bench)

    learn = sub.add_parser("learn", help="record a human-confirmed answer in the glyph bank")
    learn.add_argument("image")
    learn.add_argument("--text", required=True, help="the answer the portal accepted, case-sensitive")
    learn.set_defaults(handler=command_learn)

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except CaptchaUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
