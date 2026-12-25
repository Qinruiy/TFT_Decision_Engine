"""Local, single-frame TFT HUD, inventory and combat recap reader."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
import os
from pathlib import Path
import re
from threading import Lock
from time import perf_counter

import cv2
import numpy as np
import onnxruntime as ort
import rapidocr
from rapidocr.ch_ppocr_rec import TextRecInput, TextRecognizer
from rapidocr.utils.parse_parameters import ParseParams

from .artifact_anvil import ArtifactAnvilRecognizer
from .augment_ocr import load_regions as load_augment_regions
from .augment_pillar import AugmentPillarRecognizer
from .board_directions import recommend_directions
from .calibration import (
    SHOP_CARD_W_H,
    SHOP_CENTER_CX,
    SHOP_NAME_W_H,
    SHOP_STEP_H,
    load_calibration,
)
from .data import BUNDLE_ROOT, normalized
from .recap import RecapRecognizer
from .s19_mechanics import load_s19_mechanics
from .vision import parse_number
from .visual_attributes import ItemIcons, has_enemy_healthbars, is_consumable, scan_inventory, scan_unit_slots

__all__ = ["FastBoardScanner", "recommend_directions"]


def _local_recognizer():
    """Instantiate only Rec. An explicit local path bypasses RapidOCR's downloader."""
    root = Path(rapidocr.__file__).parent
    model = root / "models" / "PP-OCRv6_rec_small.onnx"
    if not model.is_file():
        alt = BUNDLE_ROOT / "rapidocr" / "models" / "PP-OCRv6_rec_small.onnx"
        if alt.is_file():
            model = alt
    if not model.is_file():
        raise FileNotFoundError(f"请先安装 RapidOCR 的本地文字识别模型 {model}")
    options = ort.SessionOptions()
    options.intra_op_num_threads = min(8, os.cpu_count() or 1)
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    session = ort.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])
    # Pass the local session directly to TextRecognizer. Its PP-OCRv6 model
    # carries its own character dictionary. No detector or classifier is created.
    return TextRecognizer(ParseParams.create({
        "engine_type": rapidocr.EngineType.ONNXRUNTIME, "session": session,
        "lang_type": rapidocr.LangRec.CH, "font_path": None,
        # Limit minimum padding for short HUD strings and fit all HUD + augment slots in one batch.
        "rec_img_shape": [3, 48, 192], "rec_batch_num": 40,
    }, flags={"allow_objects": True}))


_EXTRA_UNIQUE_TRAIT_IDS = frozenset({
    "DA_Seraphine19_RisingStarTrait",
    "DA_Seraphine19_SuperstarTrait",
    "DA_Seraphine19_IndieTrait",
})


_TRAIT_OCR_ALIASES = {
    "合泰": "合奏",
    "合秦": "合奏",
    "爵十乐": "爵士乐",
    "唱片大享": "唱片大亨",
    "非王流": "非主流",
    "独立音乐": "独立音乐人",
}


def _parse_trait(text, confidence, catalog, *, count_hint=None):
    """Parse a left-rail trait row. Any listed S19 trait on the rail has count >= 1."""
    mech = load_s19_mechanics()
    mech_traits = mech.get("traits") or {}
    # Keep the stricter legacy contract for minimal/custom catalogs without S19 trait metadata.
    enhanced = any(tid in mech_traits for tid in (catalog.entities.get("traits") or {}))
    if not text or confidence < (.65 if enhanced else .75):
        return None
    raw = str(text).strip()
    # Strip leading/trailing frame-edge artifacts (e.g. '」独立音乐人', '。离子火花', '法师1', '迅击鼓手1')
    raw = re.sub(r"^[」】\]|｜。·•.,，、:;_~`\-—]+", "", raw).strip()
    explicit_count = 0
    # Detect border-line + digit glue like '12 经纪人' (vertical frame border read as '1' before '2').
    # No S19 trait activates past 10 units, so leading '1[2-9]' followed by non-digit is always the second digit.
    glued_m = re.match(r"^1([2-9])\s*(?=[^\d])", raw)
    if glued_m:
        explicit_count = int(glued_m[1])
        raw = raw[glued_m.end():].strip()
    # Strip trailing stray '1' leaked from adjacent border / inactive '1/2' noise (e.g. '法师1' -> '法师').
    raw_no_tail = re.sub(r"(?<=[\u4e00-\u9fffA-Za-z])1$", "", raw).strip()
    name = normalized(raw_no_tail or raw)
    if name in _TRAIT_OCR_ALIASES:
        name = _TRAIT_OCR_ALIASES[name]
    # A trait's own name may start with a digit (e.g. 8比特音乐).
    identifier = catalog.resolve(name, "traits")
    if not identifier:
        prefix = re.match(r"^(10|[1-9])[.、]?", name)
        if prefix:
            if explicit_count == 0:
                explicit_count = int(prefix[1])
            name = name[prefix.end():]
            if name in _TRAIT_OCR_ALIASES:
                name = _TRAIT_OCR_ALIASES[name]
        identifier = catalog.resolve(name, "traits") or catalog.match_ocr(name, "traits")
    min_fuzzy_len, min_fuzzy_conf = (3, .70) if enhanced else (4, .85)
    if not identifier and len(name) >= min_fuzzy_len and confidence >= min_fuzzy_conf:
        # Allow one wrong or missing glyph (e.g. '非王流'->'非主流', '爵十乐'->'爵士乐', '唱片大享'->'唱片大亨')
        # only when a single S19 trait name matches uniquely.
        matches = []
        for key, entry in catalog.entities["traits"].items():
            candidate = normalized(entry["name"])
            if len(candidate) < min_fuzzy_len or abs(len(candidate) - len(name)) > 1:
                continue
            changes = SequenceMatcher(None, name, candidate).get_opcodes()
            errors = sum(max(b-a, d-c) for op, a, b, c, d in changes if op != "equal")
            if errors == 1:
                matches.append(key)
        if len(matches) == 1:
            identifier = matches[0]
    # Exact/fuzzy resolve requires >= 0.70 unless exact catalog name matched at >= 0.65.
    if enhanced and identifier and confidence < .70 and catalog.resolve(name, "traits") != identifier:
        return None
    if identifier:
        # Dedicated count-badge OCR (full vertical height) is strictly more accurate than a top-clipped
        # digit inside the upper-line name strip (which can turn '3' into '2'). Always prefer count_hint!
        if isinstance(count_hint, int) and 1 <= count_hint <= 10:
            explicit_count = count_hint
        if not enhanced:
            return {"id": identifier, "name": catalog.name(identifier), "count": explicit_count,
                    "active": explicit_count > 0}
        count = explicit_count if explicit_count > 0 else 1
        tmeta = mech_traits.get(identifier) or {}
        if identifier in _EXTRA_UNIQUE_TRAIT_IDS or tmeta.get("is_unique"):
            min_units = 1
        else:
            min_units = int(tmeta.get("min_units") or 0)
        if explicit_count > 0:
            active = (count >= min_units) if min_units > 0 else True
        else:
            active = (min_units == 1)
        return {"id": identifier, "name": catalog.name(identifier), "count": count, "active": bool(active)}
    return None


def _trim_title_crop(bgr):
    bright = bgr.max(axis=2) > 130
    ys = np.flatnonzero(bright.any(axis=1))
    xs = np.flatnonzero(bright.any(axis=0))
    if ys.size >= 4 and xs.size >= 8:
        pad_y = max(4, round(bgr.shape[0] * .08))
        pad_x = max(6, round(bgr.shape[1] * .03))
        return bgr[max(0, int(ys[0]) - pad_y):min(bgr.shape[0], int(ys[-1]) + pad_y + 1),
                   max(0, int(xs[0]) - pad_x):min(bgr.shape[1], int(xs[-1]) + pad_x + 1)]
    return bgr


def _trim_hud_text(bgr, gold=False):
    """Tightly crop bright HUD digits/level text while ignoring the yellow coin icon."""
    if bgr.size == 0:
        return bgr
    b, g, r = bgr[:, :, 0], bgr[:, :, 1], bgr[:, :, 2]
    # Gold digits are crisp white/cream (high blue channel), whereas the adjacent coin icon is saturated yellow.
    mask = ((b > 145) & (g > 155) & (r > 165)) if gold else ((b > 135) & (g > 135) & (r > 135))
    ys = np.flatnonzero(mask.sum(axis=1) >= 2)
    xs = np.flatnonzero(mask.sum(axis=0) >= 2)
    if ys.size >= 4 and xs.size >= 2:
        pad_y = max(5, round(bgr.shape[0] * .14))
        pad_x = max(7, round(bgr.shape[1] * .06))
        return bgr[max(0, int(ys[0]) - pad_y):min(bgr.shape[0], int(ys[-1]) + pad_y + 1),
                   max(0, int(xs[0]) - pad_x):min(bgr.shape[1], int(xs[-1]) + pad_x + 1)]
    return _trim_title_crop(bgr)


def _parse_hud_number(text, field):
    value = parse_number(text, field)
    if value is not None or field not in ("level", "gold"):
        return value
    cleaned = re.sub(r"\s+", "", text or "")
    if field == "level":
        # Handle partially clipped level + XP strings like "4级4/6" or "人6级"
        lvl_m = re.search(r"(?<!\d)(\d{1,2})[级級]", cleaned)
        if lvl_m:
            v = int(lvl_m[1])
            return v if 1 <= v <= 11 else None
        if "/" in cleaned or "／" in cleaned:
            return None
        cleaned = re.sub(r"等级|等級|级|級|Lv\.?", "", cleaned, flags=re.I)
        cleaned = cleaned.strip("●•○·.,:;|[]()「」-—_")
        return parse_number(cleaned, "level")
    cleaned = re.sub(r"金币|金幣|金", "", cleaned)
    cleaned = cleaned.strip("●•○oO·.,:;|[]()-—_")
    return parse_number(cleaned, "gold")


def _extract_title_line(bgr):
    """Trim an augment title patch, excluding outer card borders and lower description lines."""
    if bgr is None or bgr.size == 0 or bgr.ndim < 3:
        return bgr
    h, w = bgr.shape[:2]
    if h < 4 or w < 8:
        return bgr
    # Exclude outer 12% left/right card border chrome so glowing Gold/Prismatic frames
    # never prevent tight horizontal trimming (which previously squished trailing Roman numerals like 'III').
    margin_x = round(w * 0.12) if w >= 48 else 0
    inner = bgr[:, margin_x:w - margin_x] if margin_x > 0 and (w - 2 * margin_x) >= 16 else bgr
    # Augment titles are crisp white/cream text (high minimum channel), unlike saturated colored borders.
    bright = inner.min(axis=2) > 145
    if int(bright.sum()) < 20:
        bright = inner.max(axis=2) > 140
    row_has = bright.sum(axis=1) >= 4
    if not row_has.any():
        return _trim_title_crop(inner)
    # Find contiguous vertical runs of bright text rows
    runs = []
    start = None
    for y, flag in enumerate(row_has):
        if flag and start is None:
            start = y
        elif not flag and start is not None:
            if y - start >= 4:
                runs.append((start, y - 1))
            start = None
    if start is not None and len(row_has) - start >= 4:
        runs.append((start, len(row_has) - 1))
    if not runs:
        return _trim_title_crop(inner)
    # Pick the primary title band: prefer a complete non-clipped run over a bottom-clipped description line
    if len(runs) >= 2:
        non_bottom = [r for r in runs if r[1] < inner.shape[0] - 2]
        cand_runs = non_bottom if non_bottom else runs
        y0, y1 = max(cand_runs, key=lambda r: (r[1] - r[0] + 1, -r[0]))
        idx_best = runs.index((y0, y1))
        if idx_best + 1 < len(runs):
            ny0, ny1 = runs[idx_best + 1]
            if ny0 - y1 <= max(5, round(h * 0.08)) and (ny1 - ny0) >= round((y1 - y0) * 0.72) and ny1 < inner.shape[0] - 2:
                y1 = ny1
    else:
        y0, y1 = runs[0]
    pad_y = max(5, round(h * 0.08))
    band = inner[max(0, y0 - pad_y):min(inner.shape[0], y1 + pad_y + 1), :]
    xs = np.flatnonzero((band.min(axis=2) > 145).any(axis=0))
    if xs.size < 6:
        xs = np.flatnonzero((band.max(axis=2) > 140).any(axis=0))
    if xs.size >= 6:
        pad_x = max(8, round(band.shape[1] * 0.04))
        return band[:, max(0, int(xs[0]) - pad_x):min(band.shape[1], int(xs[-1]) + pad_x + 1)]
    return _trim_title_crop(band)


def _has_bright_text(bgr):
    if bgr.size == 0:
        return False
    bright = bgr.max(axis=2) > 135
    ys = np.flatnonzero(bright.any(axis=1))
    xs = np.flatnonzero(bright.any(axis=0))
    return ys.size >= 4 and xs.size >= 8


_AUG_ROMAN_MAP = str.maketrans({
    "Ⅰ": "I",
    "Ⅱ": "II",
    "Ⅲ": "III",
    "Ⅳ": "IV",
    "＋": "+",
    "!": "！",
})


_AUG_OCR_ALIASES: dict[str, str] = {
    "掷骰王人": "DA_Renegade19_HighRolling",
    "掷骰狂人": "DA_Renegade19_HighRolling",
    "掷骰犭王人": "DA_Renegade19_HighRolling",
}


def _normalize_mars_text(text: str) -> str:
    """Normalize stylized/Mars-text augment titles (e.g. '丶掷骰犭王人灬' -> '掷骰狂人')."""
    s = re.sub(r"[丶灬丨丿亅]", "", text or "")
    s = s.replace("犭王", "狂")
    return s


def _resolve_augment_ocr_detailed(text, score, catalog):
    """Resolve an augment title OCR reading, returning (augment_id, match_quality).

    match_quality: 3 = exact punctuation/tier match, 2 = normalized catalog.resolve, 1 = fuzzy match.
    """
    if not text or (score or 0) < 0.65:
        return None, 0
    raw = str(text).strip().translate(_AUG_ROMAN_MAP)
    if not raw:
        return None, 0

    # Build candidate variants preserving tier suffixes (II/III/+/！) before stripping punctuation.
    # Also strip stray single leading digit artifacts from bright speaker icons (e.g. '1星界赐福III', '7坚守防线').
    exact_candidates = []
    for base in (raw, re.sub(r"^[0-9](?=[\u4e00-\u9fff])", "", raw), _normalize_mars_text(raw)):
        s = re.sub(r"^[\s·•●○.,:;|?？\[\]()（）「」【】\-—_丶灬]+|[\s·•●○.,:;|?？\[\]()（）「」【】\-—_丶灬]+$", "", base)
        if s and s not in exact_candidates:
            exact_candidates.append(s)
    if not exact_candidates:
        return None, 0

    aug_entities = catalog.entities.get("augments") or {}
    if getattr(catalog, 'tw_names', None):
        for candidate in exact_candidates:
            if len(catalog._aliases['augments'].get(normalized(candidate), ())) > 1:
                return None, 0
            hit = catalog.resolve(candidate, 'augments')
            if not hit and '金幣' in candidate:
                hit = catalog.resolve(candidate.replace('獲得', '获得').replace('金幣', '金币'), 'augments')
            if hit:
                return hit, 3

    # 0a. Dynamic pure-gold cashout augment cards (e.g. "获得21金币", "获得28金币")
    for cand_txt in exact_candidates:
        m_gold = re.fullmatch(r"(?:立刻|立即)?获得\s*(\d{1,3})\s*金币", cand_txt)
        if m_gold:
            amt = int(m_gold.group(1))
            if 5 <= amt <= 200:
                return f"SYNTH_GOLD_{amt}", 3

    # 0b. Explicit OCR alias table for stylized/Mars-text titles (e.g. '丶掷骰犭王人灬' OCR'd as '掷骰王人')
    for cand_txt in exact_candidates:
        compact_cand = re.sub(r"\s+", "", cand_txt)
        alias_id = _AUG_OCR_ALIASES.get(compact_cand)
        if alias_id and alias_id in aug_entities:
            return alias_id, 3

    # 1. Exact title match preserving '！'/'+'/'II'/'III' (distinguishes 成吨的属性！ vs 成吨的属性, 星界赐福 III vs 星界赐福)
    for cand_txt in exact_candidates:
        compact_cand = re.sub(r"\s+", "", cand_txt).casefold()
        for key, entry in aug_entities.items():
            ename = str(entry.get("name") or "").strip().translate(_AUG_ROMAN_MAP)
            if not ename:
                continue
            compact_e = re.sub(r"\s+", "", ename).casefold()
            if compact_e == compact_cand or re.sub(r"\s+", "", _normalize_mars_text(ename)).casefold() == compact_cand:
                return key, 3

    # 2. Standard normalized catalog resolution
    for cand_txt in exact_candidates:
        cleaned = re.sub(r"^[!！+]+|[!！]+$", "", cand_txt).strip()
        if not cleaned:
            continue
        identifier = catalog.resolve(cleaned, "augments")
        if identifier:
            return identifier, 2

    # 3. Safe fuzzy fallback
    cleaned = re.sub(r"^[\s·•●○.,:;|!！?？\[\]()（）「」【】\-—_]+|[\s·•●○.,:;|!！?？\[\]()（）「」【】\-—_]+$", "", exact_candidates[-1])
    if not cleaned:
        return None, 0
    if score >= 0.72:
        identifier = catalog.match_ocr(cleaned, "augments")
        if identifier:
            return identifier, 1
    norm = normalized(cleaned)
    if len(norm) >= 3 and score >= 0.75:
        best_id, best_ratio, second_ratio = None, 0.0, 0.0
        for key, entry in aug_entities.items():
            cand = normalized(entry.get("name", ""))
            if not cand or abs(len(cand) - len(norm)) > 2:
                continue
            ratio = SequenceMatcher(None, norm, cand).ratio()
            if ratio > best_ratio:
                second_ratio = best_ratio
                best_ratio = ratio
                best_id = key
            elif ratio > second_ratio:
                second_ratio = ratio
        if best_id and best_ratio >= 0.80 and (best_ratio - second_ratio >= 0.07 or best_ratio >= 0.90):
            return best_id, 1
    return None, 0


def _infer_augment_category(catalog, aid, aug_entities=None):
    """Return official augment tier category (1=Silver, 2=Gold, 3=Prismatic), with Roman-numeral sibling fallback."""
    from .lookup import augment_rating
    if not aid:
        return None
    r = augment_rating(catalog, aid)
    cat_val = r.get("category") if isinstance(r, dict) else None
    if cat_val in (1, 2, 3):
        return int(cat_val)
    name = str(catalog.name(aid) or "").strip()
    aid_s = str(aid)
    if re.search(r"(?:III|Ⅲ)\s*$", name) or aid_s.endswith("III"):
        return 3
    if re.search(r"(?:II|Ⅱ)\s*$", name) or aid_s.endswith("II"):
        return 2
    if re.search(r"(?:I|Ⅰ)\s*$", name) or (aid_s.endswith("I") and not aid_s.endswith(("II", "III"))):
        return 1
    entities = aug_entities if aug_entities is not None else (catalog.entities.get("augments") or {})
    base = re.sub(r"\s*(?:III|II|I|Ⅲ|Ⅱ|Ⅰ)\s*$", "", name).strip()
    if base:
        for cand_id, entry in entities.items():
            if cand_id == aid:
                continue
            cname = str(entry.get("name") or "").strip()
            cbase = re.sub(r"\s*(?:III|II|I|Ⅲ|Ⅱ|Ⅰ)\s*$", "", cname).strip()
            if cbase == base and (re.search(r"(?:II|III|Ⅱ|Ⅲ)\s*$", cname) or str(cand_id).endswith(("II", "III"))):
                return 1
    return None


def _reconcile_augment_round_tiers(raw_choices, catalog):
    """Ensure multi-tier augment siblings (I/II/III) match the unanimous Silver/Gold/Prismatic tier of the other cards."""
    ids = [raw_choices.get(i, {}).get("id") for i in (1, 2, 3)]
    aug_entities = catalog.entities.get("augments") or {}
    cats = {}
    for slot, aid in enumerate(ids, 1):
        cat_val = _infer_augment_category(catalog, aid, aug_entities)
        if cat_val in (1, 2, 3):
            cats[slot] = int(cat_val)
    if len(cats) < 2:
        return
    counts = Counter(cats.values())
    majority_cat, majority_cnt = counts.most_common(1)[0]
    if majority_cnt < 2:
        return
    for slot, aid in enumerate(ids, 1):
        if not aid or cats.get(slot) == majority_cat:
            continue
        base_name = re.sub(r"\s*(?:III|II|I|Ⅲ|Ⅱ|Ⅰ)\s*$", "", str(catalog.name(aid) or "")).strip()
        if not base_name:
            continue
        # Look for a sibling with the exact same base name whose official/inferred tier category matches the round
        for cand_id, entry in aug_entities.items():
            cand_base = re.sub(r"\s*(?:III|II|I|Ⅲ|Ⅱ|Ⅰ)\s*$", "", str(entry.get("name") or "")).strip()
            if cand_base != base_name or cand_id == aid:
                continue
            if _infer_augment_category(catalog, cand_id, aug_entities) == majority_cat:
                raw_choices[slot]["id"] = cand_id
                raw_choices[slot]["name"] = catalog.name(cand_id)
                break


def _resolve_augment_ocr(text, score, catalog):
    """Resolve an augment title OCR reading with safe fuzzy tolerance."""
    identifier, _ = _resolve_augment_ocr_detailed(text, score, catalog)
    return identifier


_TRAD_TO_SIMP = str.maketrans(
    "奧凱麗薩維盧錫賈納爾萊亞傑韋魯澤瑪貝歐羅藍龍風電鐵錘雙靈聖劍槍諾達圖蘭娜華銀",
    "奥凯丽萨维卢锡贾纳尔莱亚杰韦鲁泽玛贝欧罗蓝龙风电铁锤双灵圣剑枪诺达图兰娜华银",
)


_TW_YONE_LABELS = frozenset(('犽凝', '狂凝', '牙凝', '狡凝', '狩凝', '犸凝'))


def _tw_shop_threshold(text):
    # On TW the rare first glyph of Yone is consistently scored poorly.
    # Keep the regular threshold for all other names, including single glyphs.
    return .55 if str(text).strip() in _TW_YONE_LABELS else .72


def _simplified_shop_threshold(_text):
    # The simplified catalog keeps upstream's lower OCR threshold.
    return .58


def _resolve_tw_shop_champion(text, catalog):
    # TW uses a full-width dot in Renata's name. OCR also reads it as · or .
    label = re.sub(r'[．.·•。]', '', str(text)).strip()
    label = label.rstrip('：:')
    label = {'好運': '好運姐', '凱莎厂': '凱莎'}.get(label, label)
    if label in _TW_YONE_LABELS and 'DA_Yone19' in catalog.entities['champions']:
        return 'DA_Yone19'
    return catalog.resolve(label, 'champions')


_SHOP_STRATEGIES = {
    'tw': (_tw_shop_threshold, _resolve_tw_shop_champion),
    'simplified': (_simplified_shop_threshold, None),
}


def _shop_strategy(catalog):
    """Select one region recognition strategy for both OCR threshold and name resolution."""
    return _SHOP_STRATEGIES['tw' if getattr(catalog, 'tw_names', None) else 'simplified']


def _shop_reading(text, score, catalog):
    if not text:
        return None
    threshold, _ = _shop_strategy(catalog)
    return _resolve_shop_champion(text, catalog) if (score or 0) >= threshold(text) else None


def _resolve_shop_champion(text, catalog):
    if not text:
        return None
    _, tw_resolver = _shop_strategy(catalog)
    if tw_resolver:
        hit = tw_resolver(text, catalog)
        if hit:
            return hit
    cleaned = str(text).translate(_TRAD_TO_SIMP).strip()
    hit = catalog.resolve(cleaned, "champions")
    if hit:
        return hit
    stripped = re.sub(r"[\s.·。•…,:;：；，！、\-_~'|0-9]+$", "", cleaned)
    stripped = re.sub(r"^[\s.·。•…,:;：；，！、\-_~'|0-9]+", "", stripped)
    if not stripped:
        return None
    hit = catalog.resolve(stripped, "champions")
    if hit:
        return hit
    # S19 dual-form Akali shares one shop card name ("阿卡丽") across K/DA & True Damage forms.
    if stripped in ("阿卡丽", "阿卡莉"):
        champs = catalog.entities.get("champions") or {}
        if "DA_AkaliKDA19" in champs:
            return "DA_AkaliKDA19"
        if "DA_Akali_TrueDamage19" in champs:
            return "DA_Akali_TrueDamage19"
    # Safe unique 1-char OCR substitution fallback for 3+ CJK champion names (e.g. '玛尔孔哈' -> '玛尔扎哈', '贾壳斯' -> '贾克斯').
    if len(stripped) >= 3 and all("\u4e00" <= ch <= "\u9fff" for ch in stripped):
        champs = catalog.entities.get("champions") or {}
        matches = []
        for cid, info in champs.items():
            cname = str((info or {}).get("name") or "").strip()
            if len(cname) == len(stripped) and sum(a != b for a, b in zip(stripped, cname)) == 1:
                matches.append(cid)
        if len(matches) == 1:
            return matches[0]
    return None


def _detect_shop_upgrade_ready(rgb_strip, ox_px, oy_px, cw, ch, shop_dx, shop_dy, shop_sc):
    """Detect TFT's native 2-star / 3-star upgrade-ready silver-white glow on each of the 5 shop slots (~0.05ms).

    Across all 5 cost tiers (1-cost..5-cost), normal shop cards have min(R,G,B) <= 30 on the bottom bar,
    while upgrade-ready glowing cards lift all 3 RGB channels so min(R,G,B) >= 60 (2x+ zero-overlap margin).
    """
    flags = [False] * 5
    if rgb_strip is None or rgb_strip.size == 0 or cw < 320 or ch < 240:
        return flags
    sh, sw = rgb_strip.shape[:2]
    bar_y0 = max(0, round((0.964 + shop_dy) * ch) - oy_px)
    bar_y1 = min(sh, round((0.990 + shop_dy) * ch) - oy_px)
    bot_y0 = max(0, round((0.991 + shop_dy) * ch) - oy_px)
    bot_y1 = min(sh, round((0.996 + shop_dy) * ch) - oy_px)
    if bar_y1 <= bar_y0 + 2 or bot_y1 <= bot_y0 + 1:
        return flags
    step_h = SHOP_STEP_H * shop_sc
    card_w_h = SHOP_CARD_W_H * shop_sc
    start_cx = SHOP_CENTER_CX - (2.0 * step_h + card_w_h / 2.0)
    dx_px = shop_dx * cw
    for i in range(5):
        cx0 = start_cx + i * step_h
        card_x0 = round(cw / 2.0 + cx0 * ch + dx_px) - ox_px
        card_x1 = round(cw / 2.0 + (cx0 + card_w_h) * ch + dx_px) - ox_px
        card_w = card_x1 - card_x0
        if card_w < 24:
            continue
        bx0 = max(0, card_x0 + round(card_w * 0.55))
        bx1 = min(sw, card_x0 + round(card_w * 0.78))
        ex0 = max(0, card_x0 + round(card_w * 0.15))
        ex1 = min(sw, card_x0 + round(card_w * 0.85))
        if bx1 <= bx0 + 3 or ex1 <= ex0 + 6:
            continue
        bar = rgb_strip[bar_y0:bar_y1, bx0:bx1]
        bot = rgb_strip[bot_y0:bot_y1, ex0:ex1]
        if bar.size == 0 or bot.size == 0:
            continue
        bar_min = float(np.median(bar.reshape(-1, 3), axis=0).min())
        bot_min = float(np.median(bot.reshape(-1, 3), axis=0).min())
        if bar_min >= 46.0 and bot_min >= 44.0:
            flags[i] = True
    return flags


def _enhance_shop_label(bgr):
    """Trim right-side empty area and boost dimmed shop card names (e.g. when gold < card cost)."""
    if bgr.size == 0:
        return bgr
    mx = bgr.max(axis=2)
    peak = int(mx.max()) if mx.size else 0
    # Empty / already-bought shop slot has dark background with no card text.
    if peak < 68 or int((mx > 68).sum()) < 10:
        return np.zeros((0, 0, 3), dtype=np.uint8)
    # Affordable cards have bright white text (~220); unaffordable (low gold) cards dim to ~95..145.
    thr = max(68, min(145, int(peak * 0.62)))
    cols = np.flatnonzero((mx > thr).sum(axis=0) >= 2)
    if cols.size:
        x0 = max(0, int(cols[0]) - 2)
        x1 = min(bgr.shape[1], int(cols[-1]) + 6)
        if x1 - x0 >= 6:
            bgr = bgr[:, x0:x1]
    # Boost dimmed text contrast so PP-OCRv6 reads greyed-out unaffordable cards accurately.
    if 68 <= peak < 185:
        scale = min(2.4, 225.0 / max(1, peak))
        bgr = np.clip(bgr.astype(np.float32) * scale, 0, 255).astype(np.uint8)
    return bgr


def _find_player_hp_crops(image):
    """Locate the player's own larger gold-chevron HP badge on the right sidebar (works in both Recap & Leaderboard)."""
    w, h = image.size
    if w < 640 or h < 400:
        return []
    x0 = max(0, round(w - 0.152 * h))
    x1 = min(w, round(w - 0.082 * h))
    y0 = max(0, round(0.155 * h))
    y1 = min(h, round(0.840 * h))
    if x1 <= x0 + 16 or y1 <= y0 + 24:
        return []
    roi = np.asarray(image.crop((x0, y0, x1, y1)).convert("RGB"))
    if roi.size == 0:
        return []
    r, g, b = roi[:, :, 0].astype(np.float32), roi[:, :, 1].astype(np.float32), roi[:, :, 2].astype(np.float32)
    dark = (r < 55.0) & (g < 65.0) & (b < 75.0)
    gold = (r > 135.0) & (g > 105.0) & (b < 95.0) & ((r - b) > 50.0)
    white = (r > 185.0) & (g > 185.0) & (b > 185.0)
    bh = max(18, round(0.036 * h))
    rh, rw = roi.shape[:2]
    if rh < bh or rw < 16:
        return []
    step = max(2, bh // 8)
    cands = []
    for y in range(0, max(1, rh - bh), step):
        sub_dark = float(dark[y:y + bh, int(rw * 0.18):int(rw * 0.92)].mean())
        if sub_dark < 0.35:
            continue
        wf = float(white[y + int(bh * 0.18):y + int(bh * 0.82), int(rw * 0.20):int(rw * 0.92)].mean())
        if not (0.025 <= wf <= 0.40):
            continue
        edge_gold = float(gold[y:y + bh, :].sum()) / max(bh, 1)
        if edge_gold < 1.2:
            continue
        score = edge_gold * 0.5 + sub_dark * 4.0 + min(wf, 0.20) * 10.0
        cands.append((score, y))
    if not cands:
        return []
    cands.sort(key=lambda t: -t[0])
    picked_ys = []
    for _, y in cands:
        if all(abs(y - py) > bh for py in picked_ys):
            picked_ys.append(y)
        if len(picked_ys) >= 2:
            break
    out = []
    for y in picked_ys:
        pad = max(3, bh // 6)
        cy0 = max(0, y - pad)
        cy1 = min(rh, y + bh + pad)
        patch = roi[cy0:cy1, int(rw * 0.14):int(rw * 0.96)]
        if patch.size > 0 and patch.shape[0] >= 8 and patch.shape[1] >= 8:
            out.append(cv2.cvtColor(patch, cv2.COLOR_RGB2BGR))
    return out


def _text_crops(image, calibration=None, scan_augments=True):
    """Use relative HUD slots (optionally shifted by user calibration). All crops go through one BGR batch."""
    w, h = image.size
    cal = calibration if calibration is not None else load_calibration()
    hud_dx, hud_dy = cal["hud_dx"], cal["hud_dy"]
    shop_dx, shop_dy, shop_sc = cal["shop_dx"], cal["shop_dy"], cal["shop_w_scale"]
    aug_dy, trait_dx = cal["aug_dy"], cal["trait_dx"]

    def crop(x0, y0, x1, y1):
        rect = max(0, round(x0*w)), max(0, round(y0*h)), min(w, round(x1*w)), min(h, round(y1*h))
        return cv2.cvtColor(np.asarray(image.crop(rect)), cv2.COLOR_RGB2BGR)

    def hcrop(cx0, y0, cx1, y1):
        # Bottom HUD and centered modals scale with client height across 16:9 / 16:10 / 21:9 windows.
        rect = (max(0, round(w / 2 + cx0 * h)), max(0, round(y0 * h)),
                min(w, round(w / 2 + cx1 * h)), min(h, round(y1 * h)))
        return cv2.cvtColor(np.asarray(image.crop(rect)), cv2.COLOR_RGB2BGR)

    crops = {
        "stage": _trim_title_crop(crop(.400, .008, .440, .038)),
        "level": _trim_hud_text(hcrop(-.665 + hud_dx, .802 + hud_dy, -.555 + hud_dx, .854 + hud_dy), gold=False),
        "gold": _trim_hud_text(hcrop(-.055 + hud_dx, .802 + hud_dy, .048 + hud_dx, .854 + hud_dy), gold=True),
    }
    stage_alt_raw = crop(.358, .008, .405, .038)
    if _has_bright_text(stage_alt_raw):
        crops["stage_alt"] = _trim_title_crop(stage_alt_raw)
    # Stage 1 (1-1~1-4) top bar only has 4 round pips and is center-aligned, shifting "1-2"/"1-3" rightward.
    stage_s1_raw = crop(.426, .008, .490, .038)
    if _has_bright_text(stage_s1_raw):
        crops["stage_s1"] = _trim_title_crop(stage_s1_raw)
    level_alt_raw = hcrop(-.610 + hud_dx, .802 + hud_dy, -.475 + hud_dx, .854 + hud_dy)
    if _has_bright_text(level_alt_raw):
        crops["level_alt"] = _trim_hud_text(level_alt_raw, gold=False)

    step_h = SHOP_STEP_H * shop_sc
    start_cx = SHOP_CENTER_CX - (2.0 * step_h + (SHOP_CARD_W_H / 2.0) * shop_sc)
    dx_px = shop_dx * w
    y0_shop = max(0, round((0.963 + shop_dy) * h))
    y1_shop = min(h, round((0.994 + shop_dy) * h))
    for i in range(5):
        cx0 = start_cx + i * step_h
        x0 = max(0, round(w / 2.0 + cx0 * h + dx_px))
        x1 = min(w, round(w / 2.0 + (cx0 + SHOP_NAME_W_H * shop_sc) * h + dx_px))
        label = cv2.cvtColor(np.asarray(image.crop((x0, y0_shop, x1, y1_shop))), cv2.COLOR_RGB2BGR)
        enhanced = _enhance_shop_label(label)
        crops[f"shop_{i+1}"] = enhanced if enhanced.size else label

    # The left rail scales with client height. Inactive grey traits start further left (~0.090*h/w)
    # than active traits because they lack a count box, so start label at 0.090*h/w to capture full
    # inactive names, while dedicated full-height tcnt_i captures authoritative active counts (e.g. '3', '9').
    for i in range(10):
        y = .2595 + .0487*i
        label = crop(.090*h/w + trait_dx, y-.0155, .206*h/w + trait_dx, y+.0065)
        if np.mean(label.min(axis=2) > 90) >= .020:
            crops[f"trait_{i}"] = label
            cnt_box = crop(.080*h/w + trait_dx, y-.0145, .114*h/w + trait_dx, y+.0155)
            # Active trait count badges have crisp bright white digits (min_rgb > 160); grey inactive names do not.
            if np.mean(cnt_box.min(axis=2) > 160) >= .018:
                crops[f"tcnt_{i}"] = cnt_box

    # Include augment title slots only when needed (skipping ~9 OCR crops on non-augment rounds saves ~40% OCR time).
    if scan_augments:
        aug_regions = load_augment_regions(image.size)
        aug_centers = (-0.385, 0.0, 0.385)
        for idx, field in enumerate(("choice_1", "choice_2", "choice_3")):
            rx, ry, rw, rh = aug_regions[field]
            patch = crop(rx, ry + aug_dy, rx + rw, ry + rh + aug_dy)
            if _has_bright_text(patch):
                crops[field] = _extract_title_line(patch)
            cx = aug_centers[idx]
            p_up = hcrop(cx - 0.155, 0.402 + aug_dy, cx + 0.155, 0.484 + aug_dy)
            if _has_bright_text(p_up):
                crops[f"{field}_u"] = _extract_title_line(p_up)
            p_lo = hcrop(cx - 0.155, 0.472 + aug_dy, cx + 0.155, 0.532 + aug_dy)
            if _has_bright_text(p_lo):
                crops[f"{field}_l"] = _extract_title_line(p_lo)
    # Right-sidebar player HP chevron badge (0-2 tiny crops, ~0.5ms inside the single batch)
    for hp_i, hp_bgr in enumerate(_find_player_hp_crops(image)):
        crops[f"hp_{hp_i}"] = hp_bgr
    return crops


def _timed(fn, *args):
    start = perf_counter()
    result = fn(*args)
    return result, round((perf_counter() - start) * 1000, 1)


class FastBoardScanner:
    """Reuse per catalog snapshot. An injected ocr must accept a TextRecInput.

    Recap heroes describe the visible combat report. Special portraits remain
    in recap_specials, outside the regular roster used for recommendations.
    """

    def __init__(self, catalog, ocr=None, icons=None, recap=None, pillar=None, anvil=None):
        self.catalog = catalog
        self.ocr = ocr
        self._lock = Lock()
        self.icons = icons if icons is not None else ItemIcons(catalog)
        self.recap = recap if recap is not None else RecapRecognizer(catalog)
        self.pillar = pillar if pillar is not None else AugmentPillarRecognizer(catalog)
        self.anvil = anvil if anvil is not None else ArtifactAnvilRecognizer(catalog)

    def _recognize(self, crops):
        if not crops:
            class _EmptyBatch:
                txts = ()
                scores = ()
            return _EmptyBatch()
        safe_crops = []
        for crop in crops:
            if isinstance(crop, np.ndarray) and crop.ndim == 3 and crop.shape[0] >= 4 and crop.shape[1] >= 4:
                safe_crops.append(crop)
            else:
                safe_crops.append(np.zeros((32, 64, 3), np.uint8))
        with self._lock:
            if self.ocr is None:
                self.ocr = _local_recognizer()
            batch = self.ocr(TextRecInput(img=safe_crops))
            txts = list(getattr(batch, "txts", None) or ())
            scores = list(getattr(batch, "scores", None) or ())
            if len(txts) < len(safe_crops):
                txts.extend([""] * (len(safe_crops) - len(txts)))
            if len(scores) < len(safe_crops):
                scores.extend([0.0] * (len(safe_crops) - len(scores)))
            class _SafeBatch:
                pass
            out = _SafeBatch()
            out.txts = txts[:len(safe_crops)]
            out.scores = scores[:len(safe_crops)]
            return out

    def warmup(self):
        """Load and prime only the recognition session, returning milliseconds."""
        return _timed(self._recognize, [np.zeros((32, 72, 3), np.uint8)])[1]

    def _read_text(self, image, calibration=None, scan_augments=True):
        crops = _text_crops(image, calibration=calibration, scan_augments=scan_augments)
        batch = self._recognize(list(crops.values()))
        values = {"stage": None, "level": None, "gold": None, "hp": None}
        stage_alt_val = None
        stage_s1_val = None
        level_alt_val = None
        hud_raw = {}
        shop, shop_raw, traits = [None] * 5, [""] * 5, {}
        shop_scores = [0.0] * 5
        trait_cnt_hints = {}
        trait_raw_rows = []
        raw_choices = {}
        for field, text, score in zip(crops, batch.txts, batch.scores):
            if field in values or field in ("level_alt", "stage_alt", "stage_s1"):
                hud_raw[field] = {"text": text or "", "score": round(float(score or 0), 3)}
            if field.startswith("hp_") and values["hp"] is None and text and float(score or 0) >= 0.88:
                clean_hp = str(text).strip()
                if clean_hp.isdigit():
                    hp_val = int(clean_hp)
                    if 1 <= hp_val <= 100:
                        values["hp"] = hp_val
                        hud_raw["hp"] = {"text": clean_hp, "score": round(float(score or 0), 3)}
            if field.startswith("shop_"):
                shop_raw[int(field[-1]) - 1] = text or ""
                shop_scores[int(field[-1]) - 1] = round(float(score or 0), 3)
            if field.startswith("tcnt_") and text and float(score or 0) >= 0.72:
                cdig = re.sub(r"[^\d]", "", str(text))
                if cdig.isdigit():
                    cv = int(cdig[-1] if (len(cdig) == 2 and cdig.startswith("1") and cdig != "10") else cdig)
                    if 1 <= cv <= 10:
                        trait_cnt_hints[int(field.split("_")[1])] = cv
            elif field.startswith("trait_"):
                trait_raw_rows.append((int(field.split("_")[1]), text, float(score or 0)))
            elif field.startswith("choice_"):
                slot = int(field.split("_")[1])
                identifier, quality = _resolve_augment_ocr_detailed(text, float(score or 0), self.catalog)
                matched_name = self.catalog.name(identifier) if identifier else None
                cand = {
                    "slot": slot, "raw": text or "", "confidence": float(score or 0),
                    "id": identifier, "name": matched_name, "_quality": quality,
                }
                prev = raw_choices.get(slot)
                # Prefer resolved > higher exactness (exact tier/punctuation beats fuzzy truncated match) > longer name > OCR score
                cand_rank = (1 if cand["id"] else 0, quality, len(matched_name or ""), cand["confidence"])
                prev_rank = (
                    (1 if prev["id"] else 0, prev.get("_quality", 0), len(prev.get("name") or ""), prev["confidence"])
                    if prev is not None else (-1, -1, -1, -1.0)
                )
                if cand_rank > prev_rank:
                    raw_choices[slot] = cand
            elif field == "stage_alt" and text and score >= 0.85:
                stage_alt_val = _parse_hud_number(text, "stage")
            elif field == "stage_s1" and text and score >= 0.78:
                stage_s1_val = _parse_hud_number(text, "stage")
            elif field == "level_alt" and text:
                has_lv_ctx = any(k in text.lower() for k in ("级", "/", "lv"))
                if (has_lv_ctx and score >= 0.75) or (not has_lv_ctx and score >= 0.90):
                    level_alt_val = _parse_hud_number(text, "level")
            elif field in ("level", "gold") and text and score >= .78:
                values[field] = _parse_hud_number(text, field)
            elif field.startswith("shop_"):
                shop[int(field[-1])-1] = _shop_reading(text, score, self.catalog)
            elif field == "stage" and text and score >= .88:
                values[field] = _parse_hud_number(text, field)
        for row_idx, t_text, t_score in trait_raw_rows:
            trait = _parse_trait(t_text, t_score, self.catalog, count_hint=trait_cnt_hints.get(row_idx))
            if trait:
                traits.setdefault(trait["id"], trait)
        if values["stage"] is None and stage_s1_val is not None:
            values["stage"] = stage_s1_val
        if values["stage"] is None and stage_alt_val is not None:
            values["stage"] = stage_alt_val
        if values["level"] is None and level_alt_val is not None:
            values["level"] = level_alt_val
        # Fallback for Stage 1 centered top-bar clipping: if stage box caught lone "1" at high confidence
        # while player is Level 1-3, infer 1-1 / 1-2 / 1-3 so Stage 1 opener & auto-new-match never miss.
        if values["stage"] is None and values["level"] in (1, 2, 3):
            st_raw = str((hud_raw.get("stage") or {}).get("text") or "").strip()
            st_sc = float((hud_raw.get("stage") or {}).get("score") or 0.0)
            s1_raw = str((hud_raw.get("stage_s1") or {}).get("text") or "").strip()
            s1_sc = float((hud_raw.get("stage_s1") or {}).get("score") or 0.0)
            if (st_raw == "1" and st_sc >= 0.88) or (s1_raw.startswith("1-") and s1_sc >= 0.75):
                values["stage"] = {1: "1-1", 2: "1-2", 3: "1-3"}.get(values["level"], "1-2")

        layout = "pvp"
        auto_shop_dx = 0.0
        _reconcile_augment_round_tiers(raw_choices, self.catalog)
        matched_choices = [raw_choices[i]["id"] for i in (1, 2, 3) if i in raw_choices and raw_choices[i]["id"]]
        augment_choices = [raw_choices.get(i, {}).get("id") or "" for i in (1, 2, 3)] if len(set(matched_choices)) >= 2 else []
        augment_readings = [raw_choices.get(i, {"slot": i, "raw": "", "confidence": 0.0, "id": None, "name": None})
                            for i in (1, 2, 3)] if augment_choices else []
        aug_raw = {str(k): {"raw": v["raw"], "score": round(v["confidence"], 3), "id": v["id"]}
                   for k, v in raw_choices.items() if v.get("raw")}
        cal_u = calibration if calibration is not None else load_calibration()
        shop_upgrade_ready = _detect_shop_upgrade_ready(
            np.asarray(image.convert("RGB")), 0, 0, image.size[0], image.size[1],
            cal_u["shop_dx"], cal_u["shop_dy"], cal_u["shop_w_scale"],
        )
        return {**values, "hud_raw": hud_raw, "aug_raw": aug_raw, "shop_units": shop, "shop_raw": shop_raw,
                "shop_scores": shop_scores, "shop_upgrade_ready": shop_upgrade_ready,
                "layout": layout, "auto_shop_dx": auto_shop_dx, "prep_confirmed": False,
                "traits": list(traits.values()), "augment_choices": augment_choices, "augment_readings": augment_readings}

    def read_augment_boxes(self, image, regions):
        """Fast rec-only batch OCR for AugmentOCRAdvisor (~35ms)."""
        if image.mode != "RGB":
            image = image.convert("RGB")
        w, h = image.size
        fields, crops = [], []
        for field in ("choice_1", "choice_2", "choice_3", "stage"):
            if field not in regions:
                continue
            rx, ry, rw, rh = regions[field]
            rect = round(rx * w), round(ry * h), round((rx + rw) * w), round((ry + rh) * h)
            bgr = cv2.cvtColor(np.asarray(image.crop(rect)), cv2.COLOR_RGB2BGR)
            crops.append(_extract_title_line(bgr) if field.startswith("choice_") else bgr)
            fields.append(field)
        if not crops:
            return {}
        batch = self._recognize(crops)
        return {field: {"text": text or "", "confidence": float(score or 0)}
                for field, text, score in zip(fields, batch.txts, batch.scores)}

    def scan_augment_choices_only(self, image, calibration=None):
        """Ultra-fast (~50ms) augment-modal-only OCR for live reroll & modal-close tracking."""
        started = perf_counter()
        if image.mode != "RGB":
            image = image.convert("RGB")
        w, h = image.size
        cal = calibration if calibration is not None else load_calibration()
        aug_dy = cal["aug_dy"]
        aug_regions = load_augment_regions(image.size)
        aug_centers = (-0.385, 0.0, 0.385)

        def crop(x0, y0, x1, y1):
            rect = max(0, round(x0 * w)), max(0, round(y0 * h)), min(w, round(x1 * w)), min(h, round(y1 * h))
            return cv2.cvtColor(np.asarray(image.crop(rect)), cv2.COLOR_RGB2BGR)

        def hcrop(cx0, y0, cx1, y1):
            rect = (max(0, round(w / 2 + cx0 * h)), max(0, round(y0 * h)),
                    min(w, round(w / 2 + cx1 * h)), min(h, round(y1 * h)))
            return cv2.cvtColor(np.asarray(image.crop(rect)), cv2.COLOR_RGB2BGR)

        crops = {}
        for idx, field in enumerate(("choice_1", "choice_2", "choice_3")):
            rx, ry, rw, rh = aug_regions[field]
            patch = crop(rx, ry + aug_dy, rx + rw, ry + rh + aug_dy)
            if _has_bright_text(patch):
                crops[field] = _extract_title_line(patch)
            cx = aug_centers[idx]
            p_up = hcrop(cx - 0.155, 0.402 + aug_dy, cx + 0.155, 0.484 + aug_dy)
            if _has_bright_text(p_up):
                crops[f"{field}_u"] = _extract_title_line(p_up)
            p_lo = hcrop(cx - 0.155, 0.472 + aug_dy, cx + 0.155, 0.532 + aug_dy)
            if _has_bright_text(p_lo):
                crops[f"{field}_l"] = _extract_title_line(p_lo)

        raw_choices = {}
        if crops:
            batch = self._recognize(list(crops.values()))
            for field, text, score in zip(crops, batch.txts, batch.scores):
                slot = int(field.split("_")[1])
                identifier, quality = _resolve_augment_ocr_detailed(text, float(score or 0), self.catalog)
                matched_name = self.catalog.name(identifier) if identifier else None
                cand = {
                    "slot": slot, "raw": text or "", "confidence": float(score or 0),
                    "id": identifier, "name": matched_name, "_quality": quality,
                }
                prev = raw_choices.get(slot)
                cand_rank = (1 if cand["id"] else 0, quality, len(matched_name or ""), cand["confidence"])
                prev_rank = (
                    (1 if prev["id"] else 0, prev.get("_quality", 0), len(prev.get("name") or ""), prev["confidence"])
                    if prev is not None else (-1, -1, -1, -1.0)
                )
                if cand_rank > prev_rank:
                    raw_choices[slot] = cand

        _reconcile_augment_round_tiers(raw_choices, self.catalog)
        matched_choices = [raw_choices[i]["id"] for i in (1, 2, 3) if i in raw_choices and raw_choices[i]["id"]]
        augment_choices = [raw_choices.get(i, {}).get("id") or "" for i in (1, 2, 3)] if len(set(matched_choices)) >= 2 else []
        augment_readings = [raw_choices.get(i, {"slot": i, "raw": "", "confidence": 0.0, "id": None, "name": None})
                            for i in (1, 2, 3)] if augment_choices else []
        aug_raw = {str(k): {"raw": v["raw"], "score": round(v["confidence"], 3), "id": v["id"]}
                   for k, v in raw_choices.items() if v.get("raw")}
        return {
            "augment_choices": augment_choices,
            "augment_readings": augment_readings,
            "aug_raw": aug_raw,
            "elapsed_ms": round((perf_counter() - started) * 1000, 1),
        }

    def scan_shop_strip(self, strip_image, client_size, rel_box, calibration=None, prefer_tockers=False, fast_pvp_only=True):
        """Ultra-fast single-path 5-slot PvP shop OCR (~25-35ms)."""
        started = perf_counter()
        if strip_image.mode != "RGB":
            strip_image = strip_image.convert("RGB")
        cw, ch = client_size
        rx0, ry0, _, _ = rel_box
        cal = calibration if calibration is not None else load_calibration()
        shop_dx, shop_dy, shop_sc = cal["shop_dx"], cal["shop_dy"], cal["shop_w_scale"]
        sw, sh = strip_image.size
        ox_px = max(0, round(rx0 * cw))
        oy_px = max(0, round(ry0 * ch))
        y0_px = max(0, round((0.963 + shop_dy) * ch) - oy_px)
        y1_px = min(sh, round((0.994 + shop_dy) * ch) - oy_px)

        step_h = SHOP_STEP_H * shop_sc
        start_cx = SHOP_CENTER_CX - (2.0 * step_h + (SHOP_CARD_W_H / 2.0) * shop_sc)
        dx_px = shop_dx * cw
        items = []
        if y1_px > y0_px + 4:
            for i in range(5):
                cx0 = start_cx + i * step_h
                x0_px = max(0, round(cw / 2.0 + cx0 * ch + dx_px) - ox_px)
                x1_px = min(sw, round(cw / 2.0 + (cx0 + SHOP_NAME_W_H * shop_sc) * ch + dx_px) - ox_px)
                if x1_px <= x0_px + 6:
                    continue
                bgr = cv2.cvtColor(np.asarray(strip_image.crop((x0_px, y0_px, x1_px, y1_px))), cv2.COLOR_RGB2BGR)
                bgr = _enhance_shop_label(bgr)
                if bgr.size > 0 and bgr.shape[1] >= 4:
                    items.append((i, bgr))

        shop, raw_texts = [None] * 5, [""] * 5
        if items:
            batch = self._recognize([it[1] for it in items])
            for (idx, _), text, score in zip(items, batch.txts, batch.scores):
                raw_texts[idx] = text or ""
                shop[idx] = _shop_reading(text, score, self.catalog)

        shop_upgrade_ready = _detect_shop_upgrade_ready(
            np.asarray(strip_image), ox_px, oy_px, cw, ch, shop_dx, shop_dy, shop_sc,
        )
        manual_override = abs(shop_dx) >= 1e-4
        layout = "custom" if manual_override else "pvp"
        auto_dx = shop_dx if manual_override else 0.0

        return {
            "shop_units": shop,
            "shop_raw": raw_texts,
            "shop_upgrade_ready": shop_upgrade_ready,
            "layout": layout,
            "auto_shop_dx": auto_dx,
            "elapsed_ms": round((perf_counter() - started) * 1000, 1),
        }

    def scan_shop_only(self, image, calibration=None):
        """Fast shop-only OCR from a full game frame."""
        cal = calibration if calibration is not None else load_calibration()
        shop_dy = cal["shop_dy"]
        rel_box = (0.18, max(0.0, 0.955 + shop_dy), 0.82, min(1.0, 0.998 + shop_dy))
        w, h = image.size
        crop_box = (round(rel_box[0] * w), round(rel_box[1] * h), round(rel_box[2] * w), round(rel_box[3] * h))
        return self.scan_shop_strip(image.crop(crop_box), (w, h), rel_box, calibration=cal)

    def scan(self, image, calibration=None, scan_augments=True, *, pillar_choices=()):
        """Scan a PIL client-area screenshot without assigning recap units to current slots."""
        start = perf_counter()
        # Decode lazy images before sharing the read-only pixels between workers.
        if image.mode != "RGB":
            image = image.convert("RGB")
        image.load()
        timings = {"load_ms": round((perf_counter() - start) * 1000, 1)}
        with ThreadPoolExecutor(max_workers=3) as workers:
            inventory_job = workers.submit(_timed, scan_inventory, image, self.icons)
            slots_job = workers.submit(_timed, scan_unit_slots, image, self.icons)
            recap_job = workers.submit(_timed, self.recap.read, image)
            result, timings["ocr_ms"] = _timed(self._read_text, image, calibration, scan_augments)
            inventory, timings["inventory_ms"] = inventory_job.result()
            slots, timings["slots_ms"] = slots_job.result()
            recap, timings["recap_ms"] = recap_job.result()

        raw_inv = list(inventory.get("items") or [])
        has_reforger = any("reforger" in str(item).casefold() for item in raw_inv)
        has_salvager = any("salvager" in str(item).casefold() for item in raw_inv)
        items = [item for item in raw_inv if not is_consumable(item)]
        equipped = [item for slot in slots if slot["location"] == "board"
                    for item in slot["items"] if not is_consumable(item)]
        bench_equipped = [item for slot in slots if slot["location"] == "bench"
                          for item in slot["items"] if not is_consumable(item)]
        units, specials = [], []
        for row in recap["rows"]:
            if row["status"] == "matched":
                group = units if row["kind"] == "champion" else specials
                group.append({key: row[key] for key in ("id", "name", "stars", "stars_known")})
        in_combat = bool(has_enemy_healthbars(image))
        # Detect Stage 1-1 Gwen Scissors opening encounter banner (only runs on Stage 1-1, ~12ms).
        gwen_salvage_encounter = False
        st_str = str(result.get("stage") or "")
        if st_str == "1-1":
            try:
                iw, ih = image.size
                b1 = cv2.cvtColor(np.asarray(image.crop((round(iw * 0.38), round(ih * 0.092), round(iw * 0.62), round(ih * 0.122)))), cv2.COLOR_RGB2BGR)
                b2 = cv2.cvtColor(np.asarray(image.crop((round(iw * 0.38), round(ih * 0.118), round(iw * 0.62), round(ih * 0.148)))), cv2.COLOR_RGB2BGR)
                eb = self._recognize([b1, b2])
                etxt = "".join(str(t or "") for t in (eb.txts or ()))
                if ("格温" in etxt and any(k in etxt for k in ("剪", "打捞", "拆"))) or "打捞术" in etxt:
                    gwen_salvage_encounter = True
            except Exception:
                pass
        # Read left-side augment pedestal icons (~5-25ms) when augment modal is NOT open and Stage >= 2-1.
        pillar_res = {"count": 0, "augments": [], "slots": [], "elapsed_ms": 0.0}
        if (
            self.pillar is not None
            and not result.get("augment_choices")
            and not st_str.startswith("1-")
        ):
            try:
                hints = {'prefer_ids': set(pillar_choices)} if pillar_choices else {}
                pillar_res = self.pillar.read(image, stage=result.get("stage"), **hints)
                timings["pillar_ms"] = pillar_res.get("elapsed_ms", 0.0)
            except Exception:
                pass
        # Detect 3-5 choice Armory modals (Artifact / Radiant / Completed / Component, <4ms on normal frames).
        anvil_choices = []
        armory_kind = None
        armory_choices = []
        shop_active = sum(1 for u in (result.get("shop_units") or ()) if u) >= 2
        if self.anvil is not None and not result.get("augment_choices"):
            try:
                anvil_res = self.anvil.read(image)
                ak = anvil_res.get("armory_kind")
                ac = list(anvil_res.get("armory_choices") or [])
                # Anvil/Armory modals replace the bottom shop strip; guard non-artifact armories if normal shop is visible.
                if ac and (ak == "artifact" or not shop_active):
                    armory_kind = ak
                    armory_choices = ac
                    anvil_choices = list(anvil_res.get("artifact_choices") or [])
                timings["anvil_ms"] = anvil_res.get("elapsed_ms", 0.0)
            except Exception:
                pass
        result.update(inventory_items=items,
                      inventory_components=dict(Counter(item for item in items if "Component_" in item)),
                      has_reforger=has_reforger,
                      has_salvager=has_salvager,
                      gwen_salvage_encounter=gwen_salvage_encounter,
                      equipped_items=equipped, bench_equipped_items=bench_equipped,
                      in_combat=bool(in_combat),
                      recap_units=units, recap_specials=specials, recap_side=recap.get('side'),
                      pillar_augments=list(pillar_res.get("augments") or []),
                      pillar_count=int(pillar_res.get("count") or 0),
                      pillar_slots=pillar_res.get('slots', []) if pillar_choices else [],
                      artifact_choices=anvil_choices,
                      armory_kind=armory_kind,
                      armory_choices=armory_choices,
                      timings=timings, api_calls=0)
        result["summary"] = self._summary(result)
        result["elapsed_ms"] = round((perf_counter() - start) * 1000, 1)
        return result

    def _summary(self, scan):
        if scan.get("augment_choices"):
            names = " / ".join(self.catalog.name(cid) if cid else "未确认" for cid in scan["augment_choices"])
            return f"海克斯选择 · {scan.get('stage') or '?'} | {names}"

        def names(ids):
            return "、".join(self.catalog.name(key) for key in ids) or "—"

        traits = "、".join(f"{row['count']}{row['name']}" for row in scan["traits"] if row["active"])
        heroes = "、".join(row["name"] for row in scan["recap_units"])
        shop = " / ".join(self.catalog.name(key) if key else "—" for key in scan["shop_units"])
        gold = scan["gold"] if scan["gold"] is not None else "?"
        hp_part = f" · {scan['hp']}血" if scan.get("hp") is not None else ""
        return (f"{scan['stage'] or '?'} · {scan['level'] or '?'}级 · {gold}金币{hp_part}"
                f" | 激活 {traits or '—'} | 库存 {names(scan['inventory_items'])}"
                f" | 已穿戴 {names(scan['equipped_items'])} | 商店 {shop} | 上场统计 {heroes or '—'}")
