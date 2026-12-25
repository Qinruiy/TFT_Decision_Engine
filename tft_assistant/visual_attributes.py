"""Local attribute evidence: recap star marks and season-scoped item icons."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
from pathlib import Path
import re
import urllib.request

import cv2
import numpy as np
from PIL import Image

from .data import HTTP_HEADERS, assets_directory


def is_consumable(identifier):
    return any(tag in identifier.casefold() for tag in ("consumable", "reforger", "itemremover", "duplicator", "salvager", "uniqueitem"))


def base_item_id(identifier):
    """Map Radiant / PrismaticQuest twin item IDs to their base item family."""
    text = str(identifier or "")
    if text.endswith("_PrismaticQuestItem"):
        return text[:-len("_PrismaticQuestItem")] + "_Emblem"
    if text.endswith("PrismaticQuestItem"):
        return text[:-len("PrismaticQuestItem")] + "_Emblem"
    if text.endswith("_Radiant"):
        return text[:-len("_Radiant")]
    if text.endswith("Radiant"):
        return text[:-len("Radiant")]
    if "RadiantLuckyItemChest" in text:
        return text.replace("RadiantLuckyItemChest", "LuckyItemChest")
    return text


def item_directory(catalog, root=None):
    root = Path(root) if root is not None else assets_directory() / "items"
    # Keep cache directory hash stable when local supplemental emblems are merged into catalog.entities["items"].
    base_items = {
        k: v for k, v in (catalog.entities.get("items") or {}).items()
        if not (isinstance(v, dict) and v.get("_supplemental"))
    }
    key = json.dumps([catalog.season, catalog.version, base_items], sort_keys=True)
    return Path(root) / hashlib.sha256(key.encode()).hexdigest()[:20]


def fetch_items(catalog, root=None):
    root = Path(root) if root is not None else assets_directory() / "items"
    folder = item_directory(catalog, root)
    folder.mkdir(parents=True, exist_ok=True)
    def fetch(pair):
        identifier, entry = pair
        filename = entry.get("image", {}).get("full", "")
        cdn_url = entry.get("cdn_url")
        if not cdn_url and (not re.fullmatch(r"[A-Za-z0-9_.-]+\.png", filename) or not re.fullmatch(r"[0-9.]+", catalog.version)):
            return False
        path = folder / (hashlib.sha256(identifier.encode()).hexdigest()[:20] + ".png")
        try:
            if path.exists():
                with Image.open(path) as icon:
                    icon.verify()
                return True
            url = cdn_url or f"https://ddragon.leagueoflegends.com/cdn/{catalog.version}/img/tft-item/{filename}"
            request = urllib.request.Request(url, headers=HTTP_HEADERS)
            with urllib.request.urlopen(request, timeout=15) as response:
                content = response.read(1_000_001)
            with Image.open(io.BytesIO(content)) as icon:
                icon.convert("RGB").resize((96, 96)).save(path, "PNG")
            return True
        except (OSError, ValueError):
            return False
    with ThreadPoolExecutor(max_workers=8) as executor:
        return sum(executor.map(fetch, catalog.entities["items"].items()))


def pixel_box(box, image):
    if not isinstance(box, list) or len(box) != 4 or any(type(v) not in (int, float) or not np.isfinite(v) or not 0 <= v <= 1000 for v in box):
        return None
    x0, y0, x1, y1 = box
    if x1 <= x0 or y1 <= y0:
        return None
    return tuple(round(v * size / 1000) for v, size in zip(box, [image.width, image.height, image.width, image.height]))


def read_recap_stars(image, box):
    """Read marks actually drawn below a recap portrait; never infer from identity."""
    x, y, w, h = box
    left, right = max(0, round(x + w*.13)), min(image.width, round(x + w*.87))
    top, bottom = max(0, round(y + h*.77)), min(image.height, round(y + h*1.08))
    if left >= right or top >= bottom:
        return None
    patch = np.asarray(image.crop((left, top, right, bottom)).convert("RGB"), dtype=np.int16)
    r, g, b = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
    white = (np.minimum(np.minimum(r, g), b) > 130) & (b >= r*.9) & (g >= r*.9)
    gold = (r > 125) & (g > 65) & (g < r*.95) & (b < g*.8)
    groups = []
    for mask in (white, gold):
        _, _, stats, centers = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
        marks = [(center, rect) for rect, center in zip(stats[1:], centers[1:])
                 if w*.10 <= rect[2] <= w*.34 and h*.09 <= rect[3] <= h*.30
                 and w*h*.0075 <= rect[4] <= w*h*.065
                 and .25 <= rect[4] / max(1, rect[2]*rect[3]) <= .65
                 and rect[0] > 0 and rect[0]+rect[2] < patch.shape[1]]
        groups.append(marks)
    silver, golden = groups
    if len(silver) == 2:
        centers = sorted((mark[0] for mark in silver), key=lambda center: center[0])
        if abs(centers[0][1] - centers[1][1]) < h*.08 and w*.18 <= centers[1][0] - centers[0][0] <= w*.40:
            return 2
    if len(golden) == 1 and np.count_nonzero(white) < w*h*.012:
        center = golden[0][0]
        if abs(center[0] - patch.shape[1]/2) < w*.12:
            return 1
    if len(golden) == 3:
        centers = sorted((mark[0] for mark in golden), key=lambda center: center[0])
        if max(c[1] for c in centers) - min(c[1] for c in centers) < h*.08:
            return 3
    return None


class ItemIcons:
    def __init__(self, catalog, root=None):
        self.catalog = catalog
        self.root = Path(root) if root is not None else assets_directory() / "items"
        self.templates = []
        folder = item_directory(catalog, self.root)
        for identifier in catalog.entities["items"]:
            path = folder / (hashlib.sha256(identifier.encode()).hexdigest()[:20] + ".png")
            try:
                with Image.open(path) as source:
                    self.templates.append((identifier, np.asarray(source.convert("RGB").resize((32, 32)))))
            except (OSError, ValueError):
                pass
        self.rageblade_templates = []
        if getattr(catalog, 'tw_names', None):
            self.rageblade_templates = [pixels for key, pixels in self.templates
                                        if base_item_id(key) == 'DA_GuinsoosRageblade']
        self.matrices = {}
        for trim in (0, 3, 4):
            if self.templates:
                values = np.stack([pixels[trim:32-trim, trim:32-trim].astype(np.float32).ravel() for _, pixels in self.templates])
                values -= values.mean(axis=1, keepdims=True)
                self.matrices[trim] = values / np.maximum(np.linalg.norm(values, axis=1, keepdims=True), 1e-5)

    def locate_rageblade(self, region, size, step):
        """Find displaced icons in the three slots, even when slot one is obscured."""
        if not self.rageblade_templates:
            return []
        candidates = []
        for side in sorted({round(size * scale) for scale in (.78, .89, 1.0)}):
            if side < 8 or min(region.shape[:2]) < side:
                continue
            for template in self.rageblade_templates:
                scaled = cv2.resize(template, (side, side), interpolation=cv2.INTER_AREA)
                scores = cv2.matchTemplate(region, scaled, cv2.TM_CCOEFF_NORMED)
                for index in range(3):
                    x0 = max(0, round(5 + (index - .35) * step))
                    x1 = min(scores.shape[1], round(5 + (index + .5) * step))
                    if x1 <= x0:
                        continue
                    _, peak, _, (x, y) = cv2.minMaxLoc(scores[:, x0:x1])
                    if peak >= .67:
                        candidates.append((peak, x+x0, y, side))
        return sorted(candidates, reverse=True)

    def identify(self, image, box):
        rect = pixel_box(box, image)
        if not rect or not self.templates:
            return {"status": "unconfirmed", "reason": "无有效图标位置或装备模板未缓存"}
        x0, y0, x1, y1 = rect
        if min(x1-x0, y1-y0) < 8 or not .55 <= (x1-x0) / (y1-y0) <= 1.8 or (x1-x0)*(y1-y0) > image.width*image.height*.012:
            return {"status": "unconfirmed", "reason": "装备图标位置尺寸异常"}
        crop = image.crop(rect).convert("RGB")
        patches = []
        for inset in (0, .08, .16):
            dx, dy = round(crop.width*inset), round(crop.height*inset)
            patch = np.asarray(crop.crop((dx, dy, crop.width-dx, crop.height-dy)).resize((32, 32)))
            patches.append(patch)
        best = np.full(len(self.templates), -1, dtype=np.float32)
        full_best = np.full(len(self.templates), -1, dtype=np.float32)
        for patch in patches:
            for trim, matrix in self.matrices.items():
                value = patch[trim:32-trim, trim:32-trim].astype(np.float32).ravel()
                value -= value.mean()
                value /= max(float(np.linalg.norm(value)), 1e-5)
                sim = np.einsum("ij,j->i", matrix, value, optimize=False)
                best = np.maximum(best, sim)
                if trim == 0:
                    full_best = np.maximum(full_best, sim)
        if float(best.max()) < .96:
            variants = np.stack([patch[y:y+24, x:x+24].astype(np.float32).ravel()
                                 for patch in patches[:2] for y in range(1, 8) for x in range(1, 8)])
            variants -= variants.mean(axis=1, keepdims=True)
            variants /= np.maximum(np.linalg.norm(variants, axis=1, keepdims=True), 1e-5)
            best = np.maximum(best, (self.matrices[4] @ variants.T).max(axis=1))
        scores = [(float(score), float(fscore), identifier)
                  for score, fscore, (identifier, _) in zip(best, full_best, self.templates)]
        scores.sort(reverse=True)
        top_score, _, top_id = scores[0]
        top_family = base_item_id(top_id)
        # Sibling normal/Radiant/PrismaticQuest icons share the exact same inner artwork;
        # resolve sibling ties with untrimmed outer-border score and compute margin against distinct item families.
        siblings = [row for row in scores if base_item_id(row[2]) == top_family and row[0] >= top_score - 0.06]
        if len(siblings) > 1:
            siblings.sort(key=lambda row: (
                row[1] + (0.015 if row[2] == top_family else 0.0),
                "PrismaticQuest" not in row[2],
                row[0],
            ), reverse=True)
            score, _, identifier = siblings[0]
            score = max(score, top_score)
        else:
            score, identifier = top_score, top_id
        second_distinct = next((row[0] for row in scores if base_item_id(row[2]) != top_family), 0.0)
        margin = score - second_distinct
        accepted = score >= .76 and margin >= .055
        return {"status": "matched" if accepted else "unconfirmed", "id": identifier if accepted else None,
                "name": self.catalog.name(identifier), "score": round(score, 4), "margin": round(margin, 4),
                "bbox": box, "method": "local_item_icon", "reason": "图标匹配分数或差距不足" if not accepted else "本地图标匹配，分数不是正确概率"}


def normalized_box(rect, image):
    return [float(round(float(value)/size*1000, 2)) for value, size in zip(rect, [image.width, image.height, image.width, image.height])]


def scan_inventory(image, icons):
    width, height = image.size
    top, bottom, right = round(height*.20), round(height*.82), round(height*.06)
    region = np.asarray(image.crop((0, top, right, bottom)).convert("RGB"))
    contours, _ = cv2.findContours(cv2.Canny(cv2.cvtColor(region, cv2.COLOR_RGB2GRAY), 30, 100), cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if height*.018 <= w <= height*.05 and height*.018 <= h <= height*.05 and .8 < w/h < 1.25:
            boxes.append((x, y+top, x+w, y+top+h))
    boxes.sort(key=lambda box: -(box[2]-box[0])*(box[3]-box[1]))
    selected = []
    for box in boxes:
        if any(abs((box[0]+box[2]-old[0]-old[2])/2) < height*.012 and abs((box[1]+box[3]-old[1]-old[3])/2) < height*.014 for old in selected):
            continue
        selected.append(box)
    output = []
    for box in sorted(selected, key=lambda box: box[1]):
        x0, y0, x1, y1 = box
        inset = max(2, round((x1-x0)*.2))
        patch = region[y0-top+inset:y1-top-inset, x0+inset:x1-inset]
        if patch.size and float(np.mean(patch)) < 35 and float(np.std(patch)) < 18:
            output.append({"status": "empty", "bbox": normalized_box(box, image)})
        else:
            output.append(icons.identify(image, normalized_box(box, image)))
    return {"visible": len(selected) >= 3 or any(x["status"] == "matched" for x in output),
            "complete": len(selected) == 10 and all(x["status"] in ("empty", "matched") for x in output),
            "items": [x["id"] for x in output if x["status"] == "matched"], "evidence": output}


def scan_unit_slots(image, icons):
    """Locate own-color health bars, then verify the three equipment positions."""
    width, height = image.size
    # Apply the channel ratios only to possible bar pixels, keeping the board in uint8.
    x0, y0 = round(width*.13), round(height*.18)
    board = image.crop((x0, y0, round(width*.885), round(height*.80)))
    frame = np.asarray(board if board.mode == "RGB" else board.convert("RGB"))
    mask = cv2.inRange(frame, (0, 151, 0), (139, 255, 154))
    pixels = cv2.findNonZero(mask)
    if pixels is None:
        return []
    cols, rows = pixels.reshape(-1, 2).T
    r, g, b = frame[rows, cols].T
    mask[rows, cols] = (g > r*1.4) & (g > b*1.25)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((1, max(10, round(height*.012))), np.uint8),
                            borderType=cv2.BORDER_CONSTANT, borderValue=0)
    _, _, components, _ = cv2.connectedComponentsWithStats(mask)
    bars = sorted([(x0+int(x), y0+int(y), int(w), int(h)) for x, y, w, h, _ in components[1:]
                   if height*.015 <= w <= height*.10 and 2 <= h <= height*.012 and w/max(1, h) > 3], key=lambda rect: (rect[1], rect[0]))
    merged = []
    for bar in bars:
        if merged and abs(bar[1]-merged[-1][1]) <= height*.003 and 0 <= bar[0]-(merged[-1][0]+merged[-1][2]) <= height*.008:
            old = merged[-1]
            merged[-1] = (old[0], min(old[1], bar[1]), bar[0]+bar[2]-old[0], max(old[3], bar[3]))
        else:
            merged.append(bar)
    output = []
    for x, y, w, h in merged[:23]:
        size = round(height*.0250)
        step = round(height*.0232)
        start_x, start_y = x-round(height*.0116), y+round(height*.0098)
        equipment = []
        left, top = max(0, start_x-5), max(0, start_y-5)
        region = np.asarray(image.crop((left, top, min(width, start_x+size*3+6), min(height, start_y+size+6))).convert("RGB"))
        contours, _ = cv2.findContours(cv2.Canny(cv2.cvtColor(region, cv2.COLOR_RGB2GRAY), 35, 100), cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        frames = []
        for contour in contours:
            xx, yy, ww, hh = cv2.boundingRect(contour)
            polygon = cv2.approxPolyDP(contour, .025*cv2.arcLength(contour, True), True)
            if (size*.65 <= ww <= size*1.3 and size*.65 <= hh <= size*1.3 and .8 <= ww/hh <= 1.25
                    and len(polygon) == 4 and cv2.isContourConvex(polygon) and cv2.contourArea(contour)/(ww*hh) > .7):
                frames.append((left+xx, top+yy, left+xx+ww, top+yy+hh))
        dark = (np.max(region, axis=2) < 65).astype(np.uint8)
        dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN, np.ones((1, max(12, round(size*.7))), np.uint8))
        _, _, lines, _ = cv2.connectedComponentsWithStats(dark)
        for xx, yy, ww, hh, _ in lines[1:]:
            count = round(ww/step)
            if 1 <= count <= 3 and yy >= size*.78 and hh <= size*.22 and abs(xx+left-start_x) <= size*.35 and abs(ww/count-step) < size*.22:
                seg = ww/count
                for index in range(count):
                    frames.append((round(left+xx+index*seg), round(top+yy-seg+1), round(left+xx+(index+1)*seg), top+yy+1))
        detected_count = 0
        # Pad both ends of every row so each start has an end on that same row.
        changes = np.diff(np.pad(dark[round(size*.80):], ((0, 0), (1, 1))), axis=1)
        for begin, end in zip(np.where(changes == 1)[1], np.where(changes == 255)[1]):
            count = round((end-begin)/step)
            if 1 <= count <= 3 and abs(begin+left-start_x) <= size*.35 and abs((end-begin)/count-step) < size*.22:
                detected_count = max(detected_count, count)
        # Always probe slot 0 directly even when arena brightness hides the dark bottom edge,
        # then follow confirmed slots sequentially across the 3 adjacent equipment positions.
        def _accept_unit_match(m, *, strict_first: bool = False) -> bool:
            if m.get("status") != "matched" or is_consumable(m.get("id")):
                return False
            sc = float(m.get("score") or 0.0)
            mg = float(m.get("margin") or 0.0)
            if strict_first:
                # Without a confirmed dark item border, keep strict score gating so solid-blue arena floor
                # tiles under unequipped units never false-match Tear of the Goddess.
                return sc >= .82
            return sc >= .80 or mg >= .16

        matches = []
        previous_matched = False
        for index in range(3):
            if index > 0 and index >= detected_count and not previous_matched:
                break
            xx = start_x + index*step
            box = (xx, start_y, xx+size, start_y+size)
            match = icons.identify(image, normalized_box(box, image))
            previous_matched = _accept_unit_match(match, strict_first=(detected_count == 0 and index == 0))
            if previous_matched:
                matches.append(match)
                detected_count = max(detected_count, index+1)
        for index in range(detected_count):
            frames.append((start_x+index*step, start_y, start_x+index*step+size, start_y+size))
        confirmed_x = [match["bbox"][0]*width/1000 for match in matches]
        for rect in dict.fromkeys(frames):
            if any(abs(rect[0] - coord) < size*.5 for coord in confirmed_x):
                continue
            match = icons.identify(image, normalized_box(rect, image))
            if _accept_unit_match(match, strict_first=False):
                matches.append(match)
        # Re-check local template peaks against the entire catalog and its
        # distinct-family margin before accepting any additional equipment.
        if getattr(icons, 'rageblade_templates', None) and len(matches) < 3:
            for _, dx, dy, side in icons.locate_rageblade(region, size, step):
                sx, sy = left + dx, top + dy
                if any(abs(sx - coord) < size * .5 for coord in confirmed_x):
                    continue
                box = normalized_box((sx, sy, sx + side, sy + side), image)
                match = icons.identify(image, box)
                if (match.get('status') == 'matched' and match['score'] >= .80
                        and base_item_id(match['id']) == 'DA_GuinsoosRageblade'):
                    matches.append(match)
                    confirmed_x.append(sx)
                    if len(matches) >= 3:
                        break
        for match in sorted(matches, key=lambda item: -item["score"]):
            if not any(abs(match["bbox"][0]-old["bbox"][0])*width/1000 < size*.5 for old in equipment):
                equipment.append(match)
        equipment.sort(key=lambda item: item["bbox"][0])
        # A champion wearing Thief's Gloves cannot hold any other permanent items;
        # its remaining 2 slots are temporary 1-round random rolls and must not pollute
        # match-level equipped tracking or craft/carousel calculations.
        tg_entries = [item for item in equipment if str(item.get("id") or "").endswith("ThiefsGloves")]
        if tg_entries:
            equipment = tg_entries[:1]
        # In TFT, a real champion can never wear >= 2 uncombined loose components simultaneously
        # (any 2 loose components on a champion immediately merge into a completed item).
        # Multiple loose components on one bar belong to non-craftable dummies (e.g. Pinata's 3 Belts).
        if sum(1 for item in equipment if "Component_" in str(item.get("id") or "")) >= 2:
            equipment = [item for item in equipment if "Component_" not in str(item.get("id") or "")]
        body = (max(0, x-round(height*.035)), max(0, y-round(height*.035)),
                min(width, x+max(w, round(height*.064))+round(height*.035)), min(round(height*.82), y+round(height*.13)))
        output.append({"slot": len(output), "location": "bench" if y > height*.66 else "board", "bbox": normalized_box(body, image),
                       "healthbar": normalized_box((x, y, x+w, y+h), image), "items": [item["id"] for item in equipment],
                       "item_count": detected_count or None, "item_evidence": equipment})
    return output


def has_enemy_healthbars(image) -> bool:
    """Detect framed crimson enemy health bars on the arena to distinguish combat from prep phase."""
    width, height = image.size
    if width < 400 or height < 250:
        return False
    x0, y0 = round(width * .13), round(height * .14)
    board = np.asarray(image.crop((x0, y0, round(width * .885), round(height * .78))).convert("RGB"))
    mask = cv2.inRange(board, (155, 0, 0), (255, 95, 95))
    pts = cv2.findNonZero(mask)
    if pts is None:
        return False
    cols, rows = pts.reshape(-1, 2).T
    r, g, b = board[rows, cols].T.astype(np.int16)
    mask[rows, cols] = ((r > g * 1.8) & (r > b * 1.8)).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((1, max(12, round(height * .015))), np.uint8))
    _, _, comps, _ = cv2.connectedComponentsWithStats(mask)
    bh_max = max(4, round(height * .014))
    for x, y, bw, bh, _ in comps[1:]:
        if height * .015 <= bw <= height * .12 and 2 <= bh <= bh_max and bw / max(1, bh) > 3.2:
            top_row = board[max(0, y - 3):max(1, y), x:x + bw]
            bot_row = board[min(board.shape[0] - 1, y + bh):min(board.shape[0], y + bh + 3), x:x + bw]
            if (
                (top_row.size and float((top_row.max(axis=2) < 70).mean()) >= 0.45)
                or (bot_row.size and float((bot_row.max(axis=2) < 70).mean()) >= 0.45)
            ):
                return True
    return False
