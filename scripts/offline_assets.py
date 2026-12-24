"""Deterministically generate and validate local offline icon fixtures for tests.

The generated PNGs are synthetic placeholders that exercise the real icon/template matching
pipelines without any external DataDragon download. They are ALWAYS written to an isolated
test/temp directory (or an explicit --root), never to the production data/assets cache, so
synthetic fixtures can never overwrite or block real Riot icon downloads.
"""
from __future__ import annotations

import argparse
import atexit
import hashlib
import os
from pathlib import Path
import shutil
import sys
import tempfile

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tft_assistant.artifacts import is_radiant_item  # noqa: E402
from tft_assistant.augment_pillar import augment_icon_directory  # noqa: E402
from tft_assistant.data import DATA, DataStore  # noqa: E402
from tft_assistant.unit_identity import reference_directory  # noqa: E402
from tft_assistant.visual_attributes import item_directory  # noqa: E402

# Saturated blue/cyan/purple/red/green colors that avoid the gold mask used to detect Radiant items.
_PALETTE = (
    (20, 30, 50), (40, 100, 180), (60, 170, 190), (30, 140, 90),
    (90, 190, 120), (110, 70, 160), (150, 60, 130), (190, 50, 90),
    (220, 90, 70), (80, 80, 90), (140, 120, 60), (240, 240, 248),
)
_GOLD = (245, 205, 70)
_PRODUCTION_ASSETS_ROOT = (DATA / "assets").resolve()
_SESSION_ROOT: Path | None = None
_CREATED_ROOTS: list[Path] = []


def _cleanup_roots():
    for path in list(_CREATED_ROOTS):
        shutil.rmtree(path, ignore_errors=True)
    _CREATED_ROOTS.clear()


atexit.register(_cleanup_roots)


def offline_assets_root() -> Path:
    """Return the test fixture root (env override or a fresh temp directory), never data/assets."""
    global _SESSION_ROOT
    env = os.environ.get("TDE_ASSETS_ROOT", "").strip()
    if env:
        return Path(env)
    if _SESSION_ROOT is None:
        _SESSION_ROOT = Path(tempfile.mkdtemp(prefix="tde-offline-assets-"))
        _CREATED_ROOTS.append(_SESSION_ROOT)
    return _SESSION_ROOT


def _guard_not_production(root: Path) -> Path:
    resolved = Path(root).resolve()
    if resolved == _PRODUCTION_ASSETS_ROOT or resolved.is_relative_to(_PRODUCTION_ASSETS_ROOT):
        raise ValueError("offline fixtures must never be written into production data/assets or its subdirectories")
    return resolved


def _seed_bytes(key: str, count: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < count:
        out.extend(hashlib.sha256(key.encode("utf-8") + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(out[:count])


def _pattern(identifier: str, kind: str, size: int, grid: int) -> Image.Image:
    cells = _seed_bytes(f"tde-offline-fixture:{kind}:{identifier}", grid * grid)
    image = Image.new("RGB", (grid, grid))
    for index, value in enumerate(cells):
        image.putpixel((index % grid, index // grid), _PALETTE[value % len(_PALETTE)])
    return image.resize((size, size), Image.Resampling.NEAREST)


def _icon_path(folder: Path, identifier: str) -> Path:
    return folder / (hashlib.sha256(identifier.encode()).hexdigest()[:20] + ".png")


def _asset_specs(catalog, root: Path):
    champions = reference_directory(catalog, root / "champions")
    items = item_directory(catalog, root / "items")
    augments = augment_icon_directory(catalog, root / "augments")
    return (
        ("champions", champions, tuple(catalog.entities.get("champions") or {})),
        ("items", items, tuple(catalog.entities.get("items") or {})),
        ("augments", augments, tuple(catalog.entities.get("augments") or {})),
    )


def _make_icon(kind: str, identifier: str) -> Image.Image:
    if kind == "champions":
        return _pattern(identifier, kind, 96, 6)
    if kind == "augments":
        return _pattern(identifier, kind, 64, 8)
    image = _pattern(identifier, kind, 96, 8)
    if is_radiant_item(identifier):
        draw = ImageDraw.Draw(image)
        # Radiant Armory detection keys on a gold ring plus bottom-right golden emblem.
        draw.rectangle((0, 0, 95, 95), outline=_GOLD, width=12)
        draw.rectangle((64, 64, 95, 95), fill=_GOLD)
    return image


def _valid_image(path: Path) -> bool:
    try:
        with Image.open(path) as image:
            image.verify()
        return path.stat().st_size > 0
    except (OSError, ValueError):
        return False


def ensure_offline_assets(catalog, root: Path | None = None, *, force: bool = False) -> dict:
    """Create any missing deterministic fixture icons under an isolated root without network access."""
    base = _guard_not_production(Path(root) if root is not None else offline_assets_root())
    summary = {}
    for kind, folder, identifiers in _asset_specs(catalog, base):
        folder.mkdir(parents=True, exist_ok=True)
        created = 0
        for identifier in identifiers:
            path = _icon_path(folder, identifier)
            if not force and path.is_file() and _valid_image(path):
                continue
            _make_icon(kind, identifier).save(path, "PNG")
            created += 1
        summary[kind] = {"total": len(identifiers), "created": created, "dir": str(folder)}
    return summary


def validate_offline_assets(catalog, root: Path | None = None) -> list[str]:
    """Return a list of missing/corrupt icon problems (empty means complete)."""
    base = Path(root) if root is not None else offline_assets_root()
    failures = []
    for kind, folder, identifiers in _asset_specs(catalog, base):
        missing = [identifier for identifier in identifiers if not _valid_image(_icon_path(folder, identifier))]
        if missing:
            failures.append(f"{kind}: missing {len(missing)}/{len(identifiers)} (first={missing[0]})")
    return failures


def ensure_test_assets(catalog, root: Path | None = None, *, force: bool = False) -> Path:
    """Provision deterministic fixtures in a test-isolated directory and point readers at it.

    Sets ``TDE_ASSETS_ROOT`` so both the generator and all production readers (item_directory,
    reference_directory, augment_icon_directory, ItemIcons, RecapRecognizer, ...) resolve to
    the same temporary test root. The production ``data/assets`` directory is never touched.
    """
    target = Path(root) if root is not None else offline_assets_root()
    target = _guard_not_production(target)
    os.environ["TDE_ASSETS_ROOT"] = str(target)
    ensure_offline_assets(catalog, target, force=force)
    failures = validate_offline_assets(catalog, target)
    if failures:
        raise RuntimeError("Offline test fixtures incomplete: " + "; ".join(failures))
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=None, help="Isolated fixture root (default: temp dir)")
    parser.add_argument("--force", action="store_true", help="Regenerate all fixture icons")
    parser.add_argument("--validate-only", action="store_true", help="Only validate existing fixtures")
    args = parser.parse_args()
    catalog = DataStore().load()
    print(f"Loaded catalog: S{catalog.season} patch={catalog.patch} ddragon={catalog.version}")
    if not args.validate_only:
        summary = ensure_offline_assets(catalog, args.root, force=args.force)
        for kind, row in summary.items():
            print(f"Offline fixtures {kind}: created={row['created']} total={row['total']} dir={row['dir']}")
    failures = validate_offline_assets(catalog, args.root)
    if failures:
        raise SystemExit("Offline icon fixtures incomplete: " + "; ".join(failures))
    print("Offline icon fixtures validated: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
