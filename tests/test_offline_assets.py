"""Isolation tests: offline test fixtures must never touch production data/assets."""
from __future__ import annotations

import contextlib
import hashlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tft_assistant.data import DATA, DataStore, assets_directory


def _snapshot_tree(root: Path):
    if not root.exists():
        return ("absent", ())
    entries = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            entries.append((rel, path.stat().st_size, digest))
    return ("present", tuple(entries))


class OfflineAssetsIsolationTests(unittest.TestCase):
    def test_test_assets_use_temp_root_and_never_modify_production_or_tracked_snapshot(self):
        from scripts import offline_assets
        from tft_assistant.augment_pillar import augment_icon_directory
        from tft_assistant.unit_identity import reference_directory
        from tft_assistant.visual_attributes import ItemIcons, item_directory

        production_root = DATA / "assets"
        before_assets = _snapshot_tree(production_root)
        tracked_pointer = DATA / "current.json"
        before_pointer = tracked_pointer.read_bytes() if tracked_pointer.exists() else None
        old_env = os.environ.get("TDE_ASSETS_ROOT")
        try:
            os.environ.pop("TDE_ASSETS_ROOT", None)
            catalog = DataStore().load()
            # Without a test override production code still resolves to data/assets, while
            # the fixture root defaults to an isolated temp directory (never production).
            self.assertEqual(assets_directory().resolve(), production_root.resolve())
            self.assertNotEqual(offline_assets.offline_assets_root().resolve(), production_root.resolve())

            with tempfile.TemporaryDirectory(prefix="tde-offline-test-") as td:
                target = Path(td)
                resolved = offline_assets.ensure_test_assets(catalog, root=target)
                self.assertEqual(resolved, target.resolve())
                self.assertEqual(Path(os.environ["TDE_ASSETS_ROOT"]).resolve(), target.resolve())
                self.assertNotEqual(Path(os.environ["TDE_ASSETS_ROOT"]).resolve(), production_root.resolve())
                self.assertEqual(assets_directory().resolve(), target.resolve())
                self.assertEqual(offline_assets.validate_offline_assets(catalog), [])

                # All production readers resolve to the same isolated fixture directory.
                for folder in (item_directory(catalog), reference_directory(catalog),
                               augment_icon_directory(catalog)):
                    self.assertTrue(str(folder.resolve()).startswith(str(target.resolve())), str(folder))
                self.assertTrue(ItemIcons(catalog).templates)

            self.assertEqual(_snapshot_tree(production_root), before_assets)
            if before_pointer is not None:
                self.assertEqual(tracked_pointer.read_bytes(), before_pointer)
        finally:
            if old_env is None:
                os.environ.pop("TDE_ASSETS_ROOT", None)
            else:
                os.environ["TDE_ASSETS_ROOT"] = old_env

    def test_default_generator_uses_temp_dir_and_rejects_production_root(self):
        from scripts import offline_assets

        production_root = DATA / "assets"
        before_assets = _snapshot_tree(production_root)
        old_env = os.environ.get("TDE_ASSETS_ROOT")
        try:
            os.environ.pop("TDE_ASSETS_ROOT", None)
            catalog = DataStore().load()
            with self.assertRaises(ValueError):
                offline_assets.ensure_offline_assets(catalog, production_root)
            summary = offline_assets.ensure_offline_assets(catalog)
            self.assertTrue(summary)
            self.assertEqual(offline_assets.validate_offline_assets(catalog), [])
            for row in summary.values():
                folder = Path(row["dir"])
                self.assertFalse(str(folder.resolve()).startswith(str(production_root.resolve())), str(folder))
            self.assertEqual(_snapshot_tree(production_root), before_assets)
        finally:
            if old_env is None:
                os.environ.pop("TDE_ASSETS_ROOT", None)
            else:
                os.environ["TDE_ASSETS_ROOT"] = old_env

    def test_production_assets_subdirectories_rejected_for_root_arg_env_and_cli(self):
        from scripts import offline_assets

        production_root = DATA / "assets"
        before_assets = _snapshot_tree(production_root)
        old_env = os.environ.get("TDE_ASSETS_ROOT")
        try:
            os.environ.pop("TDE_ASSETS_ROOT", None)
            catalog = DataStore().load()
            for sub in (production_root / "champions", production_root / "nested" / "deep"):
                with self.subTest(sub=str(sub)):
                    with self.assertRaises(ValueError):
                        offline_assets.ensure_offline_assets(catalog, sub)
                    with self.assertRaises(ValueError):
                        offline_assets.ensure_test_assets(catalog, root=sub)
                    with patch.object(sys, "argv", ["offline_assets.py", "--root", str(sub)]), \
                         contextlib.redirect_stdout(io.StringIO()):
                        with self.assertRaises(ValueError):
                            offline_assets.main()
            os.environ["TDE_ASSETS_ROOT"] = str(production_root / "champions")
            with self.assertRaises(ValueError):
                offline_assets.ensure_test_assets(catalog)
            with self.assertRaises(ValueError):
                offline_assets.ensure_offline_assets(catalog)
        finally:
            if old_env is None:
                os.environ.pop("TDE_ASSETS_ROOT", None)
            else:
                os.environ["TDE_ASSETS_ROOT"] = old_env
        self.assertEqual(_snapshot_tree(production_root), before_assets)


if __name__ == "__main__":
    unittest.main()
