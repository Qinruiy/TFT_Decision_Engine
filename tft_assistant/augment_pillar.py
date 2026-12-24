"""Local 2D icon & tier-color recognition for the left-side augment pedestal strip.

Pure 2D screenshot template matching (zero game memory access). Downloads season-scoped
official DataDragon augment icons and matches the 1-4 square sprites floating above
the left augment pedestal, using glyph color (Silver / Gold / Prismatic) to disambiguate
multi-tier siblings such as Drop / Drop II or Verticality I / II / III.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
from pathlib import Path
import re
import time
import urllib.request
from urllib.parse import quote

import cv2
import numpy as np
from PIL import Image

from .data import HTTP_HEADERS, assets_directory


def augment_icon_directory(catalog, root=None) -> Path:
    root = Path(root) if root is not None else assets_directory() / "augments"
    key = json.dumps([catalog.season, catalog.version, catalog.entities.get("augments") or {}], sort_keys=True)
    return Path(root) / hashlib.sha256(key.encode()).hexdigest()[:20]


def missing_augment_icons(catalog, folder):
    cached = {p.name for p in folder.glob('*.png')}
    return any(hashlib.sha256(uid.encode()).hexdigest()[:20] + '.png' not in cached
               for uid in catalog.entities.get('augments', {}))


def offered_matches(detected, choices, excluded=()):
    """Only alias verified identical art. Some other Plus variants have different icons."""
    twins = {'DA_AllThatShimmers', 'DA_AllThatShimmers+'}
    detected, choices, excluded = set(detected), set(choices), set(excluded)
    matches = (detected & choices) - excluded - twins
    versions = choices & twins
    if len(versions) == 1 and detected & twins and not excluded & twins:
        matches.update(versions)
    return matches


def fetch_augment_icons(catalog, root=None) -> int:
    """Download and cache season-scoped 64x64 augment icon PNGs from Riot DataDragon."""
    root = Path(root) if root is not None else assets_directory() / "augments"
    augments = catalog.entities.get("augments") or {}
    if not augments or not re.fullmatch(r"[0-9.]+", str(catalog.version or "")):
        return 0
    folder = augment_icon_directory(catalog, root)
    folder.mkdir(parents=True, exist_ok=True)

    def _fetch_one(pair):
        identifier, entry = pair
        filename = (entry.get("image") or {}).get("full", "")
        if not re.fullmatch(r"[A-Za-z0-9_.+-]+\.png", filename):
            return False
        path = folder / (hashlib.sha256(identifier.encode()).hexdigest()[:20] + ".png")
        try:
            if path.exists():
                with Image.open(path) as icon:
                    icon.verify()
                return True
            url = f"https://ddragon.leagueoflegends.com/cdn/{catalog.version}/img/tft-augment/{quote(filename, safe='')}"
            request = urllib.request.Request(url, headers=HTTP_HEADERS)
            with urllib.request.urlopen(request, timeout=15) as response:
                content = response.read(1_000_001)
            with Image.open(io.BytesIO(content)) as icon:
                rgba = icon.convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
                bg = Image.new("RGBA", (64, 64), (10, 11, 14, 255))
                bg.alpha_composite(rgba)
                bg.convert("RGB").save(path, "PNG")
            return True
        except (OSError, ValueError):
            return False

    with ThreadPoolExecutor(max_workers=8) as executor:
        return sum(executor.map(_fetch_one, augments.items()))


def _crop_glyph_square(patch_rgb: np.ndarray, inset_frac: float = 0.0) -> np.ndarray:
    """Optionally inset-crop a square patch (removes DataDragon ~12% transparent border)."""
    h, w = patch_rgb.shape[:2]
    if inset_frac > 0.0 and h >= 16 and w >= 16:
        dy = round(h * inset_frac)
        dx = round(w * inset_frac)
        if h - 2 * dy >= 12 and w - 2 * dx >= 12:
            return patch_rgb[dy:h - dy, dx:w - dx]
    return patch_rgb


def _icon_features(patches_rgb: list[np.ndarray], *, template_inset: float = 0.0) -> tuple[np.ndarray, np.ndarray]:
    """Compute unit-normalized 32x32 luminance and Sobel-edge feature vectors."""
    grays = []
    edges = []
    for patch in patches_rgb:
        sub = _crop_glyph_square(patch, template_inset) if template_inset > 0.0 else patch
        resized = cv2.resize(sub, (32, 32), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(resized, cv2.COLOR_RGB2GRAY).astype(np.float32)
        g_vec = gray.ravel()
        g_vec = g_vec - g_vec.mean()
        g_vec /= max(float(np.linalg.norm(g_vec)), 1e-5)
        grays.append(g_vec)

        gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
        mag = np.sqrt(gx * gx + gy * gy).ravel()
        mag = mag - mag.mean()
        mag /= max(float(np.linalg.norm(mag)), 1e-5)
        edges.append(mag)
    return np.stack(grays), np.stack(edges)


def classify_pillar_icon_tier(patch_rgb: np.ndarray) -> tuple[int | None, float]:
    """Classify an augment pedestal icon's tier color: 1=Silver, 2=Gold, 3=Prismatic."""
    if patch_rgb is None or patch_rgb.size == 0:
        return None, 0.0
    h, w = patch_rgb.shape[:2]
    inner = patch_rgb[max(0, h // 10):max(1, h - h // 10), max(0, w // 10):max(1, w - w // 10)]
    if inner.size == 0:
        return None, 0.0
    hsv = cv2.cvtColor(inner, cv2.COLOR_RGB2HSV)
    hue = hsv[:, :, 0]
    sat = hsv[:, :, 1]
    val = hsv[:, :, 2]
    glyph = val >= 95
    n_glyph = int(glyph.sum())
    if n_glyph < 12:
        return None, 0.0

    # Gold glyphs have strong warm yellow-amber saturation (H in 13..38, S >= 75)
    gold_ratio = float(np.sum(glyph & (sat >= 75) & (hue >= 13) & (hue <= 38))) / n_glyph
    # Prismatic glyphs have cool magenta/violet/cyan tint or pink-purple sheen (H in 82..172)
    prism_ratio = float(np.sum(glyph & (sat >= 38) & (hue >= 82) & (hue <= 172))) / n_glyph
    # Silver glyphs are low-saturation neutral white/grey
    silver_ratio = float(np.sum(glyph & (sat < 48))) / n_glyph

    if gold_ratio >= 0.42:
        return 2, round(min(1.0, gold_ratio), 3)
    if prism_ratio >= 0.16 and gold_ratio < 0.25:
        return 3, round(min(1.0, prism_ratio * 2.0), 3)
    if silver_ratio >= 0.65 and gold_ratio < 0.18:
        return 1, round(min(1.0, silver_ratio), 3)
    # Borderline tie-breaker between Prismatic (white-core + purple-edge) and Silver
    if prism_ratio >= 0.08 and gold_ratio < 0.15:
        return 3, round(min(1.0, prism_ratio * 2.5), 3)
    return None, 0.0


def _validate_strip(roi: np.ndarray, x: int, y: int, bw: int, bh: int, min_side: int, max_side: int, dark_thr: int):
    if not (min_side <= bh <= max_side):
        return None
    aspect = bw / float(bh)
    count = int(round(aspect))
    if count < 1 or count > 4 or abs(aspect - count) > 0.30:
        return None
    patch = roi[y:y + bh, x:x + bw]
    if patch.size == 0:
        return None
    p_max = patch.max(axis=2)
    dark_frac = float(np.mean(p_max < dark_thr + 10))
    bright_frac = float(np.mean(p_max > 110))
    if not (0.25 <= dark_frac <= 0.88 and 0.05 <= bright_frac <= 0.65):
        return None
    slot_w = bw / float(count)
    for i in range(count):
        sx0 = round(i * slot_w)
        sx1 = round((i + 1) * slot_w)
        sp = patch[:, sx0:sx1]
        if sp.size == 0 or float(np.mean(sp.max(axis=2) > 105)) < 0.04:
            return None
    return count, dark_frac, bright_frac


PILLAR_BOX = (.215, .185, .345, .325)


def locate_pillar_icons(image: Image.Image, *, client_size=None) -> list[tuple[tuple[int, int, int, int], np.ndarray]]:
    """Locate 1..4 horizontal black-backed 2D augment icons floating above the left pedestal.

    Works on both bright and dark arena skins by combining dark-box detection with
    glyph-guided dark-strip isolation (excluding empty arena shadows).
    Returns a list of ((x, y, w, h), rgb_patch) ordered left-to-right.
    """
    w, h = client_size or image.size
    if w < 640 or h < 400 or (w / h) < 1.35:
        return []
    box = tuple(round(f * s) for f, s in zip(PILLAR_BOX, (w, h, w, h)))
    rx0, ry0, rx1, ry1 = box
    if client_size and image.size != (rx1 - rx0, ry1 - ry0):
        return []
    roi = np.asarray((image if client_size else image.crop(box)).convert('RGB'))
    if roi.size == 0:
        return []

    max_ch = roi.max(axis=2)
    k = max(3, round(h * 0.008) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (k, k))
    min_side = max(14, round(h * 0.022))
    max_side = max(24, round(h * 0.048))

    best_strip = None
    best_quality = -1.0

    # Pass 1: Direct dark-box contour detection (sharpest on bright/medium arenas).
    for dark_thr in (34, 46, 58):
        dark = (max_ch < dark_thr).astype(np.uint8) * 255
        closed = cv2.morphologyEx(dark, cv2.MORPH_CLOSE, kernel)
        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in contours:
            x, y, bw, bh = cv2.boundingRect(cnt)
            val = _validate_strip(roi, x, y, bw, bh, min_side, max_side, dark_thr)
            if val is None:
                continue
            count, _, bright_frac = val
            fill_ratio = float(cv2.contourArea(cnt)) / float(max(1, bw * bh))
            if fill_ratio < 0.72:
                continue
            quality = fill_ratio + min(0.5, bright_frac * 2.0) + (0.15 * count) + (0.10 if dark_thr <= 46 else 0.0)
            if quality > best_quality:
                best_quality = quality
                best_strip = (x, y, bw, bh, count)

    # Pass 2: Glyph-guided fallback for dark arenas (e.g. Freljord) where arena shadows touch the black icon bar.
    if best_strip is None:
        glyph = (max_ch > 125).astype(np.uint8) * 255
        # Keep only bright glyph pixels whose local neighborhood has pure-black icon background (< 42).
        near_black = cv2.dilate((max_ch < 42).astype(np.uint8) * 255, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7)))
        g_on_dark = cv2.bitwise_and(glyph, near_black)
        # Bridge adjacent glyphs horizontally across the 1..4 icon strip.
        kw = max(9, round(h * 0.018) | 1)
        kh = max(5, round(h * 0.008) | 1)
        merged = cv2.morphologyEx(g_on_dark, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (kw, kh)))
        contours, _ = cv2.findContours(merged, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in contours:
            gx, gy, gbw, gbh = cv2.boundingRect(cnt)
            if gbh < max(8, round(h * 0.014)) or gbh > max_side:
                continue
            # Expand slightly around the glyphs to capture the full square black frame.
            pad = max(2, round(gbh * 0.16))
            x = max(0, gx - pad)
            y = max(0, gy - pad)
            x2 = min(roi.shape[1], gx + gbw + pad)
            y2 = min(roi.shape[0], gy + gbh + pad)
            bw, bh = x2 - x, y2 - y
            val = _validate_strip(roi, x, y, bw, bh, min_side, max_side, 50)
            if val is None:
                continue
            count, dark_frac, bright_frac = val
            quality = 0.75 + dark_frac * 0.4 + min(0.4, bright_frac * 1.5) + (0.15 * count)
            if quality > best_quality:
                best_quality = quality
                best_strip = (x, y, bw, bh, count)

    if best_strip is None:
        return []

    x, y, bw, bh, count = best_strip
    slot_w = bw / float(count)
    results = []
    for i in range(count):
        sx0 = round(i * slot_w)
        sx1 = round((i + 1) * slot_w)
        patch = roi[y:y + bh, x + sx0:x + sx1]
        if patch.shape[0] >= 12 and patch.shape[1] >= 12:
            results.append(((rx0 + x + sx0, ry0 + y, sx1 - sx0, bh), patch))
    return results


class AugmentPillarRecognizer:
    """Fast local 2D template + tier-color recognizer for owned augments on the left pedestal."""

    def __init__(self, catalog, icon_root=None):
        self.catalog = catalog
        self.icon_root = Path(icon_root) if icon_root is not None else assets_directory() / "augments"
        self.templates: list[dict] = []
        self._gray_mat: np.ndarray | None = None
        self._edge_mat: np.ndarray | None = None
        self._loaded_dir: Path | None = None
        self.reload()

    def reload(self) -> int:
        """Load cached augment icon PNGs into memory."""
        from .lookup import augment_rating

        folder = augment_icon_directory(self.catalog, self.icon_root)
        self._loaded_dir = folder
        self.templates = []
        self._gray_mat = None
        self._edge_mat = None
        if not folder.is_dir():
            return 0
        patches = []
        for aid, entry in (self.catalog.entities.get("augments") or {}).items():
            path = folder / (hashlib.sha256(aid.encode()).hexdigest()[:20] + ".png")
            if not path.is_file():
                continue
            try:
                with Image.open(path) as img:
                    arr = np.asarray(img.convert("RGB"))
            except (OSError, ValueError):
                continue
            rating = augment_rating(self.catalog, aid)
            cat_val = rating.get("category") if isinstance(rating, dict) else None
            self.templates.append({
                "id": aid,
                "name": entry.get("name") or self.catalog.name(aid),
                "category": int(cat_val) if cat_val in (1, 2, 3) else None,
            })
            patches.append(arr)
        if patches:
            # DataDragon augment icons have ~12% transparent outer padding, while in-game pedestal sprites are full-bleed.
            # Precompute two tight inset scales (10% and 14%) for fast, scale-invariant matching!
            g1, e1 = _icon_features(patches, template_inset=0.10)
            g2, e2 = _icon_features(patches, template_inset=0.14)
            self._gray_mats = (g1, g2)
            self._edge_mats = (e1, e2)
            # Extra scales only for pending TW picks. The pedestal detector can
            # include the entire frame or crop right up to the inner glyph.
            self._offer_scales = []
            if getattr(self.catalog, 'tw_names', None):
                self._offer_scales = [_icon_features(patches, template_inset=f) for f in (0, .05, .19)]
            self._gray_mat = g1
            self._edge_mat = e1
        return len(self.templates)

    @property
    def ready(self) -> bool:
        return bool(self.templates and self._gray_mat is not None)

    def match_patch(self, patch_rgb: np.ndarray, *, prefer_ids: set[str] | None = None, stage: str | None = None, slot_idx: int | None = None) -> dict:
        """Match a single cropped pedestal square against all cached augment icons."""
        tier_color, tier_conf = classify_pillar_icon_tier(patch_rgb)
        if not self.ready:
            return {"status": "unready", "id": None, "tier_color": tier_color, "tier_conf": tier_conf}

        # Evaluate small 1px center/inset crop shifts to absorb sub-pixel framing jitter.
        h, w = patch_rgb.shape[:2]
        crops = [patch_rgb]
        if h >= 20 and w >= 20:
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    y0 = max(0, 1 + dy)
                    x0 = max(0, 1 + dx)
                    y1 = min(h, h - 1 + dy)
                    x1 = min(w, w - 1 + dx)
                    if y1 - y0 >= 14 and x1 - x0 >= 14:
                        crops.append(patch_rgb[y0:y1, x0:x1])

        g_vecs, e_vecs = _icon_features(crops)
        raw_sim = np.full(len(self.templates), -1.0, dtype=np.float32)
        scales = list(zip(self._gray_mats, self._edge_mats))
        if prefer_ids:
            scales.extend(self._offer_scales)
        for g_mat, e_mat in scales:
            g_sim = (g_vecs @ g_mat.T).max(axis=0)
            e_sim = (e_vecs @ e_mat.T).max(axis=0)
            raw_sim = np.maximum(raw_sim, 0.68 * g_sim + 0.32 * e_sim)

        # Apply tier-color consistency & preference for siblings sharing identical artwork (e.g. Base vs Plus).
        adjusted = raw_sim.copy()
        prefer_set = set(prefer_ids or ())
        stage_major = None
        if stage and "-" in str(stage):
            p0 = str(stage).split("-")[0]
            if p0.isdigit():
                stage_major = int(p0)

        for idx, tmpl in enumerate(self.templates):
            tcat = tmpl["category"]
            if tier_color is not None and tcat is not None:
                if tcat == tier_color:
                    adjusted[idx] += 0.05
                else:
                    adjusted[idx] -= 0.14 if tier_conf >= 0.45 else 0.07
            if tmpl["id"] in prefer_set:
                adjusted[idx] += 0.04
            # Mild disambiguation for identical-art Base vs + / ++ siblings based on pedestal slot (0=2-1, 1=3-2, 2=4-2).
            eff_round = slot_idx if slot_idx is not None else (
                0 if (stage_major is not None and stage_major <= 2) else (
                    1 if stage_major == 3 else (2 if (stage_major is not None and stage_major >= 4) else None)
                )
            )
            if eff_round is not None:
                aid = tmpl["id"]
                is_pp = aid.endswith("PlusPlus")
                is_p = aid.endswith("Plus") and not is_pp
                if eff_round == 0 and (is_p or is_pp):
                    adjusted[idx] -= 0.014
                elif eff_round == 1 and is_p:
                    adjusted[idx] += 0.010
                elif eff_round >= 2 and is_pp:
                    adjusted[idx] += 0.012
                elif eff_round >= 2 and is_p:
                    adjusted[idx] += 0.006

        order = np.argsort(-adjusted)
        best_i = int(order[0])
        best_tmpl = self.templates[best_i]
        best_raw = float(raw_sim[best_i])
        best_adj = float(adjusted[best_i])

        # Compute margin against the best distinct-artwork candidate (ignoring Plus/Base twin with identical icon).
        best_base = re.sub(r"(?:PlusPlus|Plus|\+{1,2}|Gold|Prism|Silver|III|II|I)$", "", best_tmpl["id"])
        second_distinct_raw = 0.0
        second_distinct_adj = 0.0
        for idx in order[1:12]:
            cand_base = re.sub(r"(?:PlusPlus|Plus|\+{1,2}|Gold|Prism|Silver|III|II|I)$", "", self.templates[int(idx)]["id"])
            if cand_base != best_base:
                second_distinct_raw = float(raw_sim[int(idx)])
                second_distinct_adj = float(adjusted[int(idx)])
                break

        margin = best_adj - second_distinct_adj
        accepted = best_raw >= 0.64 and (margin >= 0.055 or best_raw >= 0.80)
        return {
            "status": "matched" if accepted else "unconfirmed",
            "id": best_tmpl["id"] if accepted else None,
            "name": best_tmpl["name"] if accepted else None,
            "score": round(best_raw, 4),
            "adj_score": round(best_adj, 4),
            "margin": round(margin, 4),
            "tier_color": tier_color,
            "tier_conf": tier_conf,
            "top_candidates": [
                {"id": self.templates[int(i)]["id"], "name": self.templates[int(i)]["name"],
                 "raw": round(float(raw_sim[int(i)]), 3), "adj": round(float(adjusted[int(i)]), 3),
                 "cat": self.templates[int(i)]["category"]}
                for i in order[:3]
            ],
        }

    def read(self, image: Image.Image, *, prefer_ids: set[str] | None = None, stage: str | None = None,
             client_size=None) -> dict:
        """Scan the left augment pedestal and return matched owned augment IDs and diagnostics."""
        started = time.perf_counter()
        if not self.ready:
            # Lazily pick up icons if background download finished after scanner init.
            if self._loaded_dir and self._loaded_dir.is_dir() and any(self._loaded_dir.glob("*.png")):
                self.reload()
        slots = locate_pillar_icons(image, client_size=client_size) if client_size else locate_pillar_icons(image)
        if not slots:
            return {"count": 0, "augments": [], "slots": [], "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}
        matched_ids = []
        slot_details = []
        for idx, (box, patch) in enumerate(slots):
            res = self.match_patch(patch, prefer_ids=prefer_ids, stage=stage, slot_idx=idx)
            res["slot"] = idx
            res["bbox"] = list(box)
            slot_details.append(res)
            if res["status"] == "matched" and res["id"]:
                matched_ids.append(res["id"])
        return {
            "count": len(slots),
            "augments": matched_ids,
            "slots": slot_details,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }
