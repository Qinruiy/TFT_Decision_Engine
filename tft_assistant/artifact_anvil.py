"""Local 2D detector for TFT 4-choice Artifact Anvil (Ornn Armory) modals.

Pure 2D screenshot template matching against the 32 cached S19 Artifact icons
(zero game memory access). Fast (<4ms on normal gameplay frames because it
short-circuits immediately when no aligned horizontal row of 3-4 square armory
icon frames exists in the central modal band).
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import time

import cv2
import numpy as np
from PIL import Image

from .artifacts import is_artifact_item, is_component_item, is_radiant_item
from .data import assets_directory
from .item_intelligence import is_emblem_item
from .visual_attributes import item_directory


def _radiant_gold_ratios(patch_rgb: np.ndarray) -> tuple[float, float]:
    """Measure Radiant golden inner-ring & bottom-right golden emblem pixel ratios.

    Across all 36 S19 Radiant items vs 36 standard completed items (even inside a 2px gold card frame):
      - Radiant:  gold_ring ~ 0.15-0.25, gold_br ~ 0.29-0.36
      - Standard: gold_ring ~ 0.00-0.04, gold_br ~ 0.00-0.03
    """
    if patch_rgb is None or patch_rgb.size == 0:
        return 0.0, 0.0
    h, w = patch_rgb.shape[:2]
    if h < 16 or w < 16:
        return 0.0, 0.0
    # Trim outermost 4% so an external card frame outline cannot inflate the icon's own gold ring.
    t = max(1, round(min(h, w) * 0.04))
    sub = patch_rgb[t:h - t, t:w - t].astype(np.float32)
    sh, sw = sub.shape[:2]
    if sh < 12 or sw < 12:
        return 0.0, 0.0
    r, g, b = sub[:, :, 0], sub[:, :, 1], sub[:, :, 2]
    gold = (r > 180.0) & (g > 140.0) & (b < 140.0) & ((r - b) > 55.0)
    bw = max(2, round(min(sh, sw) * 0.15))
    ring_mask = np.zeros((sh, sw), dtype=bool)
    ring_mask[:bw, :] = True
    ring_mask[-bw:, :] = True
    ring_mask[:, :bw] = True
    ring_mask[:, -bw:] = True
    br_mask = np.zeros((sh, sw), dtype=bool)
    br_mask[int(sh * 0.68):, int(sw * 0.68):] = True
    return float(gold[ring_mask].mean()), float(gold[br_mask].mean())


def _rgb_features(patches: list[np.ndarray], trim: int = 3, *, mask_br: bool = True) -> np.ndarray:
    """Compute normalized RGB descriptors (optionally masking the bottom-right Ornn swirl badge)."""
    size = 32 - 2 * trim
    mask = np.ones((size, size), dtype=bool)
    if mask_br:
        br = max(0, 18 - trim)
        mask[br:, br:] = False
    vecs = []
    for p in patches:
        resized = cv2.resize(p, (32, 32), interpolation=cv2.INTER_AREA)
        sub = resized[trim:32 - trim, trim:32 - trim].astype(np.float32) if trim > 0 else resized.astype(np.float32)
        v = sub[mask].ravel()
        v = v - v.mean()
        v /= max(float(np.linalg.norm(v)), 1e-5)
        vecs.append(v)
    return np.stack(vecs)


def locate_anvil_icon_row(image: Image.Image) -> list[tuple[tuple[int, int, int, int], np.ndarray]]:
    """Detect the bottom-bar horizontal row of 3-5 equal-sized square Anvil / Radiant Armory icon frames."""
    w, h = image.size
    if w < 640 or h < 400 or (w / h) < 1.35:
        return []
    # Real in-game TFT Armory modals (Artifact / Component / Completed 4-choice, Radiant 5-choice)
    # replace the bottom shop strip (y ~ 0.76..0.94).
    rx0, ry0 = round(w * 0.12), round(h * 0.76)
    rx1, ry1 = round(w * 0.88), round(h * 0.94)
    roi = np.asarray(image.crop((rx0, ry0, rx1, ry1)).convert("RGB"))
    if roi.size == 0:
        return []

    gray = cv2.cvtColor(roi, cv2.COLOR_RGB2GRAY)
    edges = cv2.Canny(gray, 45, 130)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)

    min_s = max(24, round(h * 0.040))
    max_s = max(48, round(h * 0.105))
    cands = []
    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        if not (min_s <= bw <= max_s and min_s <= bh <= max_s):
            continue
        if not (0.86 <= bw / float(bh) <= 1.16):
            continue
        cands.append((x, y, bw, bh))
    if len(cands) < 3:
        return []

    # Deduplicate overlapping concentric contours (outer/inner frame of the same icon).
    cands.sort(key=lambda b: -(b[2] * b[3]))
    dedup = []
    for bx, by, bw, bh in cands:
        cx, cy = bx + bw * 0.5, by + bh * 0.5
        if any(abs(cx - (dx + dw * 0.5)) < max(bw, dw) * 0.45 and abs(cy - (dy + dh * 0.5)) < max(bh, dh) * 0.45
               for dx, dy, dw, dh in dedup):
            continue
        dedup.append((bx, by, bw, bh))
    if len(dedup) < 3:
        return []

    # Find the cleanest evenly spaced horizontal row of 3-5 equal-sized squares (ignoring noisy side borders).
    from itertools import combinations

    roi_h, roi_w = roi.shape[:2]
    best_group = []
    best_rank = (-1, -1, -1e9)
    for anchor in dedup:
        ax, ay, aw, ah = anchor
        acy = ay + ah * 0.5
        row = [
            b for b in dedup
            if abs((b[1] + b[3] * 0.5) - acy) <= max(10, ah * 0.22)
            and 0.85 <= (b[2] / float(aw)) <= 1.18
            and 0.85 <= (b[3] / float(ah)) <= 1.18
        ]
        row.sort(key=lambda b: b[0])
        if len(row) < 3 or len(row) > 9:
            continue
        # Pass 1: Strict contiguous equally spaced row of 5 / 4 / 3 icons.
        for k in (5, 4, 3):
            if len(row) < k:
                continue
            for combo in combinations(row, k):
                gaps = [combo[i + 1][0] - combo[i][0] for i in range(k - 1)]
                if not all(aw * 1.15 <= g <= aw * 5.8 for g in gaps):
                    continue
                g_min, g_max = min(gaps), max(gaps)
                if g_max > g_min * 1.22:
                    continue
                gap_spread = (g_max - g_min) / max(float(aw), 1.0)
                y_spread = (max(b[1] for b in combo) - min(b[1] for b in combo)) / max(float(ah), 1.0)
                rank = (k, k, -(gap_spread + y_spread))
                if rank > best_rank:
                    best_rank = rank
                    best_group = list(combo)

        # Pass 2: Integer-step gap interpolation (recovers 1 missing interior icon when an armory
        # icon's border blends with the card artwork or mouse cursor, e.g. 4-choice anvil seeing slots 0, 1, 3).
        for k in (4, 3):
            if len(row) < k:
                continue
            for combo in combinations(row, k):
                gaps = [combo[i + 1][0] - combo[i][0] for i in range(k - 1)]
                step = min(gaps)
                if not (aw * 1.5 <= step <= aw * 5.2):
                    continue
                mults = [int(round(g / float(step))) for g in gaps]
                if not all(m in (1, 2) for m in mults):
                    continue
                total_slots = 1 + sum(mults)
                if total_slots != k + 1 or total_slots not in (4, 5):
                    continue
                errs = [abs(g - m * step) / float(step) for g, m in zip(gaps, mults)]
                if max(errs) > 0.14:
                    continue
                # Refine step using total span so interpolated interior box stays pixel-accurate.
                refined_step = (combo[-1][0] - combo[0][0]) / float(total_slots - 1)
                med_y = int(round(float(np.median([b[1] for b in combo]))))
                med_w = int(round(float(np.median([b[2] for b in combo]))))
                med_h = int(round(float(np.median([b[3] for b in combo]))))
                if med_y < 0 or med_y + med_h > roi_h:
                    continue
                slot_map: dict[int, tuple[int, int, int, int]] = {}
                cur_idx = 0
                slot_map[0] = combo[0]
                for box_b, m in zip(combo[1:], mults):
                    cur_idx += m
                    slot_map[cur_idx] = box_b
                full_group: list[tuple[int, int, int, int]] = []
                valid_bounds = True
                for j in range(total_slots):
                    if j in slot_map:
                        full_group.append(slot_map[j])
                    else:
                        ix = int(round(combo[0][0] + j * refined_step))
                        if ix < 0 or ix + med_w > roi_w:
                            valid_bounds = False
                            break
                        full_group.append((ix, med_y, med_w, med_h))
                if not valid_bounds or len(full_group) != total_slots:
                    continue
                y_spread = (max(b[1] for b in combo) - min(b[1] for b in combo)) / max(float(ah), 1.0)
                rank = (total_slots, k, -(sum(errs) + y_spread + 0.15))
                if rank > best_rank:
                    best_rank = rank
                    best_group = full_group
    if len(best_group) < 3:
        return []

    return [
        ((rx0 + bx, ry0 + by, bw, bh), roi[by:by + bh, bx:bx + bw])
        for bx, by, bw, bh in best_group
    ]


class ArtifactAnvilRecognizer:
    """Pure 2D template matcher for S19 Armory modals (Artifact / Radiant / Completed / Component)."""

    def __init__(self, catalog, item_root=None):
        self.catalog = catalog
        self.item_root = Path(item_root) if item_root is not None else assets_directory() / "items"
        self.templates: list[dict] = []
        self._mat: np.ndarray | None = None
        self._banks: dict[str, dict] = {}
        self._loaded_dir: Path | None = None
        self.reload()

    def reload(self) -> int:
        folder = item_directory(self.catalog, self.item_root)
        self._loaded_dir = folder
        self.templates = []
        self._mat = None
        self._banks = {}
        if not folder.is_dir():
            return 0
        recipes = (self.catalog.pack.get("recipes") or {})
        raw_banks: dict[str, tuple[list[dict], list[np.ndarray]]] = {
            "artifact": ([], []),
            "radiant": ([], []),
            "completed": ([], []),
            "component": ([], []),
            "emblem": ([], []),
        }
        for iid, ent in (self.catalog.entities.get("items") or {}).items():
            kind = None
            if is_artifact_item(iid):
                kind = "artifact"
            elif is_radiant_item(iid):
                kind = "radiant"
            elif is_component_item(iid):
                kind = "component"
            elif is_emblem_item(iid, self.catalog) and ("19" in iid or iid in recipes):
                kind = "emblem"
            elif iid in recipes and "Emblem" not in iid and "Tactician" not in iid:
                kind = "completed"
            if not kind:
                continue
            path = folder / (hashlib.sha256(iid.encode()).hexdigest()[:20] + ".png")
            if not path.is_file():
                continue
            try:
                with Image.open(path) as img:
                    arr = np.asarray(img.convert("RGB"))
            except (OSError, ValueError):
                continue
            meta, patches = raw_banks[kind]
            meta.append({"id": iid, "name": ent.get("name") or self.catalog.name(iid)})
            patches.append(arr)

        for kind, (meta, patches) in raw_banks.items():
            if not patches:
                continue
            if kind == "artifact":
                mat_inner = _rgb_features(patches, trim=3, mask_br=True)
                mat_full = _rgb_features(patches, trim=0, mask_br=True)
            elif kind == "component":
                mat_inner = _rgb_features(patches, trim=2, mask_br=False)
                mat_full = _rgb_features(patches, trim=0, mask_br=False)
            else:
                mat_inner = _rgb_features(patches, trim=3, mask_br=False)
                mat_full = _rgb_features(patches, trim=0, mask_br=False)
            self._banks[kind] = {"templates": meta, "mat": mat_inner, "mat_full": mat_full}

        art = self._banks.get("artifact")
        if art:
            self.templates = art["templates"]
            self._mat = art["mat"]
        return len(self.templates)

    @property
    def ready(self) -> bool:
        return bool(self.templates and self._mat is not None)

    def _match_in_bank(self, patch_rgb: np.ndarray, kind: str) -> dict:
        bank = self._banks.get(kind)
        if not bank or patch_rgb is None or patch_rgb.size == 0:
            return {"status": "unready", "id": None, "name": None, "score": 0.0, "full_score": 0.0, "margin": 0.0}
        h, w = patch_rgb.shape[:2]
        crops = [patch_rgb]
        if h >= 24 and w >= 24:
            for frac in (0.06, 0.11):
                dy, dx = round(h * frac), round(w * frac)
                if h - 2 * dy >= 16 and w - 2 * dx >= 16:
                    crops.append(patch_rgb[dy:h - dy, dx:w - dx])
        trim = 2 if kind == "component" else 3
        mask_br = (kind == "artifact")
        vecs = _rgb_features(crops, trim=trim, mask_br=mask_br)
        sims = (vecs @ bank["mat"].T).max(axis=0)
        order = np.argsort(-sims)
        i0 = int(order[0])
        s0 = float(sims[i0])
        s1 = float(sims[int(order[1])]) if len(order) > 1 else 0.0
        margin = s0 - s1
        full_vec = _rgb_features([patch_rgb], trim=0, mask_br=mask_br)
        full_s0 = float((full_vec @ bank["mat_full"][i0:i0 + 1].T)[0, 0])
        min_s = 0.72 if kind == "artifact" else 0.75
        min_hi = 0.84 if kind == "artifact" else 0.86
        accepted = s0 >= min_s and (margin >= 0.055 or s0 >= min_hi)
        return {
            "status": "matched" if accepted else "unconfirmed",
            "id": bank["templates"][i0]["id"] if accepted else None,
            "name": bank["templates"][i0]["name"] if accepted else None,
            "score": round(s0, 4),
            "full_score": round(full_s0, 4),
            "margin": round(margin, 4),
        }

    def match_patch(self, patch_rgb: np.ndarray) -> dict:
        res = self._match_in_bank(patch_rgb, "artifact")
        res.pop("full_score", None)
        return res

    def read(self, image: Image.Image) -> dict:
        """Scan for a 3-5 choice Armory modal (Artifact / Radiant / Completed / Component)."""
        started = time.perf_counter()
        if not self.ready:
            if self._loaded_dir and self._loaded_dir.is_dir() and any(self._loaded_dir.glob("*.png")):
                self.reload()
        empty_res = {
            "armory_kind": None,
            "armory_choices": [],
            "artifact_choices": [],
            "slots": [],
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }
        if not self._banks:
            return empty_res
        row = locate_anvil_icon_row(image)
        if not row:
            return {**empty_res, "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}

        # Measure Radiant golden border + bottom-right golden emblem across the detected row.
        # Separates Radiant Armories (both 5-choice & 4-choice) from normal Completed Anvils with ~30x margin.
        gold_stats = [_radiant_gold_ratios(patch) for _, patch in row]
        med_gold_ring = float(np.median([g[0] for g in gold_stats])) if gold_stats else 0.0
        med_gold_br = float(np.median([g[1] for g in gold_stats])) if gold_stats else 0.0
        has_radiant_gold = (med_gold_ring >= 0.10 and med_gold_br >= 0.20)

        cand_kinds = ("artifact", "component", "emblem", "radiant" if has_radiant_gold else "completed")
        evals: dict[str, tuple[list[dict], list[str], int, float, float]] = {}
        for kind in cand_kinds:
            if kind not in self._banks:
                continue
            slots, matched = [], []
            for idx, (box, patch) in enumerate(row):
                r = self._match_in_bank(patch, kind)
                r["slot"] = idx
                r["bbox"] = list(box)
                slots.append(r)
                matched.append(r["id"] or "")
            distinct = len({m for m in matched if m})
            if distinct < 3:
                continue
            mean_s = float(np.mean([s["score"] for s in slots if s["id"]]))
            mean_full = float(np.mean([s["full_score"] for s in slots if s["id"]]))
            evals[kind] = (slots, matched, distinct, mean_s, mean_full)

        if not evals:
            return {**empty_res, "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}

        best_kind = max(evals.keys(), key=lambda k: (evals[k][2], evals[k][3]))
        slots, matched, _, _, _ = evals[best_kind]
        return {
            "armory_kind": best_kind,
            "armory_choices": matched,
            "artifact_choices": matched if best_kind == "artifact" else [],
            "slots": slots,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }
