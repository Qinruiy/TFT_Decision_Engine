"""UI-agnostic view models for the in-game overlay, focus mode, early board, item slams and shop highlights."""
from collections import Counter
import json

from .academy import reference as academy_reference
from .board_directions import detect_held_emblems, recommend_directions
from .comp_library import CompLibrary, core_gear, secondary_gear
from .custom_comps import CUSTOM_PROVIDER, load_custom_comps
from .data import DATA, atomic_json
from .hotkeys import CAPTURE_HOTKEY, QUICK_LOOKUP_HOTKEY
from .lookup import compare_augments, find_comp, positioning
from .s19_mechanics import (
    build_comp_tactical_tips,
    evaluate_board_traits,
    infer_board_units_from_traits,
    load_s19_mechanics,
)
from .team_planner import encode_team_code
from .visual_attributes import base_item_id


OVERLAY_PREFS_PATH = DATA / "config/overlay.json"
DEFAULT_OVERLAY_PREFS = {
    "x": None,
    "y": 72,
    "opacity": 0.98,
    "collapsed": False,
    # Locked-comp shop highlight switches
    "shop_highlight": True,
    "shop_hl_priority": True,
    "shop_hl_core": True,
    "shop_hl_early": True,
    "shop_sound": False,
    # Stage 1-1 ~ 1-3 opener guidance & granular shop highlight switches
    "opener_enabled": True,
    "opener_pair": True,
    "opener_econ": True,
    "opener_holder": True,
    "opener_frontline": True,
    # Overlay extra helper hints & automation switches
    "auto_board_scan": True,
    "auto_new_match": True,
    "show_seraphine_alert": True,
    "show_reforge_hint": True,
    "show_slam_hint": True,
    "show_pacing_hint": True,
    "recording_mode": False,
    "welcome_seen": False,
}
_BOOL_PREF_KEYS = (
    "collapsed",
    "shop_highlight",
    "shop_hl_priority",
    "shop_hl_core",
    "shop_hl_early",
    "shop_sound",
    "opener_enabled",
    "opener_pair",
    "opener_econ",
    "opener_holder",
    "opener_frontline",
    "auto_board_scan",
    "auto_new_match",
    "show_seraphine_alert",
    "show_reforge_hint",
    "show_slam_hint",
    "show_pacing_hint",
    "recording_mode",
    "welcome_seen",
)


def load_overlay_prefs(path=OVERLAY_PREFS_PATH):
    prefs = dict(DEFAULT_OVERLAY_PREFS)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            if isinstance(saved.get("x"), (int, float)):
                prefs["x"] = max(0, int(saved["x"]))
            if isinstance(saved.get("y"), (int, float)):
                prefs["y"] = max(0, int(saved["y"]))
            if isinstance(saved.get("opacity"), (int, float)):
                prefs["opacity"] = round(min(1.0, max(0.65, float(saved["opacity"]))), 2)
            for key in _BOOL_PREF_KEYS:
                if isinstance(saved.get(key), bool):
                    prefs[key] = saved[key]
    except (OSError, ValueError, TypeError):
        pass
    return prefs


def save_overlay_prefs(prefs, path=OVERLAY_PREFS_PATH):
    raw_x = prefs.get("x", DEFAULT_OVERLAY_PREFS["x"])
    raw_y = prefs.get("y", DEFAULT_OVERLAY_PREFS["y"])
    clean = {
        "x": max(0, int(raw_x)) if isinstance(raw_x, (int, float)) else None,
        "y": max(0, int(raw_y)) if isinstance(raw_y, (int, float)) else DEFAULT_OVERLAY_PREFS["y"],
        "opacity": round(min(1.0, max(0.65, float(prefs.get("opacity", DEFAULT_OVERLAY_PREFS["opacity"])))), 2),
    }
    for key in _BOOL_PREF_KEYS:
        clean[key] = bool(prefs.get(key, DEFAULT_OVERLAY_PREFS[key]))
    try:
        atomic_json(path, clean)
    except OSError:
        pass
    return clean


COMP_POOL_PATH = DATA / "config/comp_pool.json"
DEFAULT_COMP_POOL = {
    "enabled": False,
    "season": None,
    "metatft": [],
    "academy": [],
    "custom": [],
}


def load_comp_pool(path=COMP_POOL_PATH, *, season=None):
    """Load user's custom recommendation pool (persisted per season across matches)."""
    pool = {"enabled": False, "season": season, "metatft": [], "academy": [], "custom": []}
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            saved_season = saved.get("season")
            if season is None or saved_season is None or saved_season == season:
                pool["enabled"] = bool(saved.get("enabled", False))
                pool["season"] = saved_season if saved_season is not None else season
                for src in ("metatft", "academy", "custom"):
                    raw = saved.get(src) or []
                    if isinstance(raw, list):
                        pool[src] = list(dict.fromkeys(str(x) for x in raw if x))
    except (OSError, ValueError, TypeError):
        pass
    return pool


def save_comp_pool(pool, path=COMP_POOL_PATH):
    clean = {
        "enabled": bool((pool or {}).get("enabled", False)),
        "season": (pool or {}).get("season"),
        "metatft": list(dict.fromkeys(str(x) for x in ((pool or {}).get("metatft") or []) if x)),
        "academy": list(dict.fromkeys(str(x) for x in ((pool or {}).get("academy") or []) if x)),
        "custom": list(dict.fromkeys(str(x) for x in ((pool or {}).get("custom") or []) if x)),
    }
    try:
        atomic_json(path, clean)
    except OSError:
        pass
    return clean


def active_pool_ids(pool, source="metatft", catalog=None):
    """Return active allowed comp IDs for `source` (plus selected custom comps) when pool is enabled."""
    if not isinstance(pool, dict) or not pool.get("enabled"):
        return None
    season = getattr(catalog, "season", None) if catalog is not None else pool.get("season")
    valid_custom = (
        {str(c.get("id")) for c in load_custom_comps(season=season) if c.get("id")}
        if catalog is not None else None
    )
    custom_ids = [
        str(cid) for cid in (pool.get("custom") or [])
        if cid and (valid_custom is None or str(cid) in valid_custom)
    ]
    if source == "custom":
        return custom_ids or None
    key = "academy" if source == "academy" else "metatft"
    ids = [str(cid) for cid in (pool.get(key) or []) if cid]
    if catalog is not None and ids:
        valid = {str(c.get("id")) for c in ((catalog.pack.get("academy") or {}).get("comps", []) if key == "academy" else catalog.pack.get("comps", []))}
        ids = [cid for cid in ids if cid in valid]
    merged = list(dict.fromkeys(ids + custom_ids))
    return merged or None


SERAPHINE_ID = "DA_Seraphine19_Indie"


def _parse_stage(stage):
    parts = str(stage or "").split("-")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return int(parts[0]), int(parts[1])
    return None, None


def _has_seraphine(units) -> bool:
    for u in units or ():
        uid = u.get("id") if isinstance(u, dict) else str(u or "")
        if uid == SERAPHINE_ID:
            return True
    return False


def seraphine_unlock_alert(stage, units) -> str | None:
    """Return an urgent 2-1..2-3 live reminder if the comp includes Seraphine (refresh 4x before Stage 2 carousel)."""
    if not _has_seraphine(units):
        return None
    s_major, s_minor = _parse_stage(stage)
    if s_major != 2 or s_minor not in (1, 2, 3):
        return None
    if s_minor == 1:
        return "★ 萨勒芬妮解锁提醒（2-1）：选秀前（2-3 结束前）主动刷新商店 4 次解锁萨勒芬妮！"
    if s_minor == 2:
        return "★ 萨勒芬妮解锁提醒（2-2）：仅剩 2-2 / 2-3 两回合，选秀前记得凑满 4 次刷新解锁萨勒芬妮！"
    return "★ 萨勒芬妮最后机会（2-3）：本回合选秀前必须凑满 4 次刷新，否则错过解锁！"


def seraphine_card_highlight(stage, units, *, is_rank_one: bool = False) -> dict | None:
    """Compact overlay entry highlight: gold in 2-1~2-2; escalates to red in 2-3 when rank #1 (or locked)."""
    if not _has_seraphine(units):
        return None
    s_major, s_minor = _parse_stage(stage)
    if s_major != 2 or s_minor not in (1, 2, 3):
        return None
    if s_minor in (1, 2):
        return {"tone": "gold", "label": f"★ 萨勒芬妮解锁（{s_major}-{s_minor}）：2-3选秀前D 4次"}
    if is_rank_one:
        return {"tone": "red", "label": "⚠ 2-3最后机会！选秀前务必D 4次解锁萨勒芬妮"}
    return {"tone": "gold", "label": "★ 2-3最后机会：选秀前D 4次解锁萨勒芬妮"}


def build_comp_tempo_plan(pace_badge="", guide_title="", *, units=None, three_star_ids=None, catalog=None, stage=None):
    """Build concise, round-exact leveling & rolling milestones (+ Seraphine 2-1~2-3 unlock reminder)."""
    text = f"{pace_badge or ''} {guide_title or ''}"
    star_names = []
    if three_star_ids and catalog:
        star_names = [catalog.name(u) for u in list(three_star_ids)[:3] if u]
    star_suffix = f"（优先追三：{'、'.join(star_names)}）" if star_names else ""

    if any(k in text for k in ("5级", "1费")):
        level_line = "2阶段不升人口（自然4级）→ 3-2自然5级 → 核心三星后再拉6/7/8"
        roll_line = f"3-1 4级先大搜一波，未三星则5级卡50利息慢D{star_suffix}"
        compact = "3-1大搜 / 5级慢D追三，三星后再上6→8"
    elif any(k in text for k in ("6级", "2费")):
        level_line = "2-1升4 → 2-5升5 → 3-2拉6级 → 核心三星后再上7/8"
        roll_line = f"3-2 6级小D保二星，随后卡50利息6级慢D追三，4-2前视血量冲三{star_suffix}"
        compact = "2-1升4 · 3-2拉6慢D追三，4-2前冲三后上7→8"
    elif any(k in text for k in ("7级", "3费")):
        level_line = "2-1升4 → 2-5升5 → 3-2升6 → 3-5或4-1拉7级 → 三星后上8"
        roll_line = f"3-2少D攒经济，3-5/4-1 7级先D出全员二星锁血，再卡50利息慢D追三{star_suffix}"
        compact = "3-2升6 · 3-5/4-1拉7搜二星后慢D追三"
    elif any(k in text for k in ("速9", "升9", "9级")):
        level_line = "2-1升4 → 2-5升5 → 3-2升6 → 3-5升7 → 4-1/4-2升8 → 4-5或5-1拉9"
        roll_line = "前期保血吃利息，4-2 8级仅小D稳血，4-5/5-1上9级大D换五费核心成型"
        compact = "3-2升6 · 4-1/4-2升8稳血 · 4-5/5-1拉9大D"
    elif any(k in text for k in ("速8", "升8", "8级")):
        level_line = "2-1升4 → 2-5升5 → 3-2升6 → 3-5/3-6升7 → 4-1或4-2拉8 → 5-1/5-2上9"
        roll_line = "2~3阶段尽量不D攒50利息，4-1/4-2拉8级大D找四费主C/主坦二星锁血"
        compact = "3-2升6 · 3-5升7 · 4-1/4-2拉8大D找核心二星"
    else:
        level_line = "2-1升4 → 2-5升5 → 3-2升6 → 3-5升7 → 4-2拉8级"
        roll_line = f"3-2 6级小搜稳质量，4-2 8级大D成型{star_suffix}"
        compact = "2-1升4 · 3-2升6小稳 · 4-2拉8大D成型"

    has_sera = _has_seraphine(units)
    sera_note = "2-1 ~ 2-3（2阶段选秀前）主动刷新商店 4 次解锁萨勒芬妮" if has_sera else None
    sera_alert = seraphine_unlock_alert(stage, units)
    return {
        "level_line": level_line,
        "roll_line": roll_line,
        "compact": compact,
        "has_seraphine": has_sera,
        "seraphine_note": sera_note,
        "seraphine_alert": sera_alert,
    }


def pacing_advice(stage, level, gold, pace_badge="", guide_title="", *, units=None, hp=None):
    """Concise, deterministic economy & rolling pacing tip from stage/level/gold/hp + comp archetype."""
    alert = seraphine_unlock_alert(stage, units)
    if alert:
        return alert
    stage_num, _ = _parse_stage(stage)
    text = f"{pace_badge} {guide_title}"
    reroll_low = any(k in text for k in ("1费", "2费", "5级", "6级", "低费"))
    reroll_three = any(k in text for k in ("3费", "7级"))
    fast_high = any(k in text for k in ("速8", "速9", "8级", "9级", "运营", "高费"))

    # Low-HP emergency survival mode: abandon greed/saving 50g/Fast-9 and stabilize to save LP!
    if isinstance(hp, int) and 1 <= hp <= 35 and (stage_num is None or stage_num >= 3):
        if hp <= 25 or (stage_num is not None and stage_num >= 4):
            if isinstance(level, int) and level >= 9:
                return f"🩸 残血锁血(HP {hp}) · 当前 {level} 级直接梭哈 D 干追二星五费 + 散件应合尽合先苟分"
            return f"🩸 残血锁血(HP {hp}) · 放弃存息/强冲 9，当前人口梭哈 D 干保二星 + 散件应合尽合先苟分"
        return f"🩸 血量偏低(HP {hp}) · 减少贪经济，优先补核心二星与合即战力成装稳血"

    if isinstance(level, int) and level >= 10:
        return "10级满人口决战 · 别再存钱升级！把钱 D 干追全员二星四/五费并换下低费打工卡"

    if stage_num is not None and stage_num <= 2:
        if gold is not None and gold >= 30:
            return "前期节奏 · 经济良好，继续吃利息并留体系卡与散件"
        return "前期过渡 · 稳血连胜或精致连败存钱，先留核心散件"

    if reroll_low:
        target_lv = 5 if ("1费" in text or "5级" in text) else 6
        if (level is not None and level >= 9) or (stage_num is not None and stage_num >= 6 and (level is None or level >= 8)):
            if gold is not None and gold >= 40:
                return "9级大成期 · 经济充足，稳搜高费二星外挂或调整决赛对位"
            return "决赛大成期 · 聚焦补高费质量、凑齐神装与针对决赛圈对位"
        if (level is not None and level >= 8) or (stage_num is not None and stage_num >= 5):
            if gold is not None and gold >= 40:
                return "后期上人口 · 赌狗核心成型后经济充裕，可冲 9 级补高费上限"
            return "后期决战 · 补齐体系高费卡与前排/副C神装，注意站位对位"
        if level is not None and level < target_lv:
            return f"低费赌狗 · 存钱到 {target_lv} 级再卡 50 利息慢 D 追三"
        disp_lv = level if (isinstance(level, int) and level > target_lv) else target_lv
        if gold is not None and gold >= 50:
            return f"{disp_lv}级慢D · 保持 50 金以上吃满利息追三星核心"
        if gold is not None and gold < 20:
            return f"{disp_lv}级节奏 · 经济偏低，若血量健康先停手回血存 50 利息"
        return f"{disp_lv}级慢D · 听牌多可直接小搜补质量，否则存满 50 金"

    if reroll_three:
        if (level is not None and level >= 9) or (stage_num is not None and stage_num >= 6 and (level is None or level >= 8)):
            return "决赛大成期 · 聚焦补高费质量、凑齐神装与针对决赛圈对位"
        if level is not None and level >= 8:
            if gold is not None and gold >= 40:
                return "8级后期 · 经济充裕，视核心星级决定继续追三或冲 9 补五费"
            return "8级后期 · 补齐羁绊高费与副C装备，针对决赛圈调站位"
        if level is not None and level < 7:
            return "三费赌狗 · 稳经济尽早上 7 级，再卡 50 利息慢 D 三费主C"
        if gold is not None and gold >= 50:
            return "7级慢D · 吃满 50 利息追三费核心，二星全员后看情况上 8"
        return "7级节奏 · 优先保住主C/主坦二星锁血，再慢慢攒回 50 利息"

    if fast_high or (stage_num is not None and stage_num >= 3):
        if stage_num == 3:
            if gold is not None and gold >= 45:
                return "运营节奏 · 保持 50 金利息稳血，准备 4-1/4-2 拉 8 启动"
            return "3阶段运营 · 尽量少 D 存经济，靠现有羁绊与成装划水上 8"
        if stage_num is not None and stage_num >= 4:
            if level is not None and level >= 9:
                if gold is not None and gold >= 40:
                    return "9级大成期 · 先把核心四/五费搜到二星再考虑冲 10，切勿全员一星硬拉 10 级"
                return "9级大成期 · 聚焦追二星五费、补全神装与针对决赛圈对位"
            if stage_num >= 6:
                return "决赛大成期 · 留钱追关键二星高费与调整站位对位"
            if level is not None and level < 8:
                if gold is not None and gold >= 40:
                    return "4阶段关键点 · 尽快拉 8 级大搜找核心四费主C与主坦"
                return "4阶段过渡 · 优先稳住战力，凑够升 8 经济后一波启动"
            if stage_num >= 5 and gold is not None and gold < 20:
                return "5阶段决战 · 优先D齐核心二星稳血，视血量再考虑上 9"
            if gold is not None and gold < 20:
                return "启动期 · 优先把核心主C与前排搜到二星锁血，再考虑上 9"
            return "8级成型期 · 务必先搜齐主C与主坦二星锁血，再存钱上 9 补五费上限"

    return "保持经济健康，优先合成核心主C/主坦关键装备"


_TANK_PRIORITY_ITEMS = {
    "DA_GargoyleStoneplate", "DA_SpiritVisage", "DA_WarmogsArmor", "DA_Crownguard",
    "DA_ProtectorsVow", "DA_BrambleVest", "DA_DragonsClaw", "DA_SunfireCape",
    "DA_SteadfastHeart", "DA_Component_ChainVest", "DA_Component_GiantsBelt",
    "DA_Component_NegatronCloak",
}


def _comp_item_priority_profile(details, role_gear, catalog):
    """Derive per-comp gear role weights from MetaTFT 3-item carrier rates & Academy carousel_priority.

    Avoids blindly prioritizing Main Carry on Tank-First comps (e.g. Classical Thresh, Beach Beats Zac,
    Ashe+Annie, Kobuko, Malzahar+Amumu) while preserving Carry-First weighting on hyper-carry comps.
    """
    ref_carousel = list((details.get("reference") or {}).get("carousel_priority") or [])
    if not ref_carousel and details.get("related_academy") and catalog:
        rel = details["related_academy"]
        if _bridge_matches_comp(details, rel, catalog):
            guide = find_comp(catalog, rel.get("id"))
            if guide:
                ref_carousel = list(guide.get("carousel_priority") or [])

    carry_id = next((g["unit"]["id"] for r, g in role_gear if r == "主C" and g.get("unit")), None)
    tank_id = next((g["unit"]["id"] for r, g in role_gear if r == "主坦" and g.get("unit")), None)

    carry_rate, tank_rate = 0.0, 0.0
    sub_anchor_items = []
    if catalog and details.get("provider") not in ("TFT Academy", CUSTOM_PROVIDER):
        raw_det = (
            ((catalog.pack.get("raw") or {}).get("comps") or {})
            .get("results", {}).get("data", {}).get("cluster_details", {})
            .get(str(details.get("id") or ""))
        ) or {}
        ov = raw_det.get("overall") or {}
        ov_cnt = float(ov.get("count") or 0)
        ov_avg = float(ov.get("avg") or 4.5)
        if ov_cnt > 0:
            rates = {}
            for b in (raw_det.get("builds") or []):
                uid = catalog.resolve(b.get("unit") or "", "champions")
                if uid and b.get("unit_numitems_count"):
                    rates[uid] = float(b["unit_numitems_count"]) / ov_cnt
            carry_rate = rates.get(carry_id, 0.0)
            tank_rate = rates.get(tank_id, 0.0)
            bi = raw_det.get("build_items") or {}
            for _, grp in secondary_gear(details.get("gear") or []):
                uobj = grp.get("unit") or {}
                uid = uobj.get("id")
                if uid and rates.get(uid, 0.0) >= 0.55:
                    for it in (grp.get("summary") or [])[:2]:
                        iid = it.get("id")
                        stat = bi.get(iid)
                        if iid and stat and (float(stat.get("avg") or 9.0) - ov_avg) <= -0.25:
                            sub_anchor_items.append((iid, it.get("name") or catalog.name(iid), uobj.get("name", "")))
                            break

    if ref_carousel:
        seen_sub = {row[0] for row in sub_anchor_items}
        top2 = set(ref_carousel[:2])
        for _, grp in secondary_gear(details.get("gear") or []):
            uobj = grp.get("unit") or {}
            for it in (grp.get("summary") or [])[:3]:
                iid = it.get("id")
                if iid and iid in top2 and iid not in seen_sub:
                    seen_sub.add(iid)
                    sub_anchor_items.append((iid, it.get("name") or catalog.name(iid), uobj.get("name", "")))

    tank_leads_stats = bool(tank_rate > 0 and carry_rate > 0 and tank_rate >= carry_rate)
    tank_leads_carousel = bool(ref_carousel and ref_carousel[0] in _TANK_PRIORITY_ITEMS)
    if tank_leads_stats or (tank_leads_carousel and (carry_rate - tank_rate) <= 0.12):
        mode = "tank_first"
        label_suffix = "（主坦优先）"
        weights = {"主坦": 2.1, "主C": 1.4, "核心": 1.5, "副C": 1.35}
        pair_bonus = {"主坦": 0.75, "主C": 0.45, "核心": 0.5, "副C": 0.4}
        role_order = {"主坦": 0, "主C": 1, "核心": 1, "副C": 2}
    elif tank_leads_carousel:
        mode = "balanced"
        label_suffix = "（前排+主C）"
        weights = {"主C": 1.9, "主坦": 1.8, "核心": 1.8, "副C": 1.25}
        pair_bonus = {"主C": 0.65, "主坦": 0.60, "核心": 0.60, "副C": 0.35}
        role_order = {"主C": 0, "主坦": 1, "核心": 1, "副C": 2}
    else:
        mode = "carry_first"
        label_suffix = ""
        weights = {"主C": 2.2, "主坦": 1.0, "核心": 1.6, "副C": 0.95}
        pair_bonus = {"主C": 0.80, "主坦": 0.30, "核心": 0.50, "副C": 0.30}
        role_order = {"主C": 0, "核心": 1, "主坦": 2, "副C": 3}
        # In pure carry-first comps, only pull secondary-carry items when Academy explicitly prioritizes them in carousel[:2].
        top2 = set(ref_carousel[:2])
        sub_anchor_items = [row for row in sub_anchor_items if row[0] in top2]

    return {
        "mode": mode,
        "label_suffix": label_suffix,
        "weights": weights,
        "pair_bonus": pair_bonus,
        "role_order": role_order,
        "ref_carousel": ref_carousel,
        "sub_anchor_items": sub_anchor_items[:2],
    }


_SPAT_PAN_IDS = ("DA_Component_Spatula", "DA_Component_FryingPan")
_TACTICIAN_CROWN_IDS = frozenset({"DA_TacticiansCrown", "DA_TacticiansCape", "DA_TacticiansShield"})


def _comp_trait_name_sets(details, catalog):
    """Return (all_trait_names, major_trait_names) for a comp details dict."""
    all_names = set()
    major_names = set()
    if not details:
        return all_names, major_names
    for t in (details.get("traits") or ()):
        nm = t.get("name") if isinstance(t, dict) else str(t or "")
        if nm:
            all_names.add(nm)
            major_names.add(nm)
    unit_ids = [u.get("id") for u in (details.get("units") or ()) if isinstance(u, dict) and u.get("id")]
    if unit_ids:
        try:
            ev = evaluate_board_traits(unit_ids)
            for row in (ev.get("non_unique_active") or ()):
                nm = row.get("name")
                if nm:
                    all_names.add(nm)
                    major_names.add(nm)
            for row in (ev.get("non_unique_pending") or ()):
                nm = row.get("name")
                if nm:
                    all_names.add(nm)
        except Exception:
            pass
    return all_names, major_names


def _emblem_trait_label(item_name):
    return str(item_name or "").replace("纹章", "").replace("转职", "").strip()


def build_spatula_pan_advice(scan, catalog, details=None):
    """Build actionable Spatula / Frying Pan craftable emblem & crown advice + protected components.

    Returns (advice_line_or_None, protected_component_ids_set).
    """
    if not catalog or not isinstance(scan, dict):
        return None, set()
    parts = Counter(scan.get("inventory_components") or {})
    for iid in (scan.get("inventory_items") or ()):
        if iid in _SPAT_PAN_IDS and parts[iid] <= 0:
            parts[iid] += 1
    spat_cnt = parts.get("DA_Component_Spatula", 0)
    pan_cnt = parts.get("DA_Component_FryingPan", 0)
    if spat_cnt <= 0 and pan_cnt <= 0:
        return None, set()

    recipes = (catalog.pack.get("academy") or {}).get("recipes") or catalog.pack.get("recipes", {})
    all_traits, major_traits = _comp_trait_name_sets(details, catalog)

    crown_hint = None
    if spat_cnt >= 1 and pan_cnt >= 1:
        crown_hint = "金铲铲+金锅锅→金锅铲冠冕(+1人口)"
    elif spat_cnt >= 2:
        crown_hint = "金铲铲×2→金铲铲冠冕(+1人口)"
    elif pan_cnt >= 2:
        crown_hint = "金锅锅×2→金锅锅冠冕(+1人口)"

    held_specials = []
    if spat_cnt > 0:
        held_specials.append("DA_Component_Spatula")
    if pan_cnt > 0:
        held_specials.append("DA_Component_FryingPan")

    emblem_opts = []
    for iid, rec in recipes.items():
        if len(rec) != 2 or iid in _TACTICIAN_CROWN_IDS:
            continue
        p0, p1 = rec[0], rec[1]
        if p0 in held_specials and p1 not in _SPAT_PAN_IDS:
            sp, other = p0, p1
        elif p1 in held_specials and p0 not in _SPAT_PAN_IDS:
            sp, other = p1, p0
        else:
            continue
        nm = catalog.name(iid)
        if "纹章" not in nm and "转职" not in nm:
            continue
        tnm = _emblem_trait_label(nm)
        emblem_opts.append({
            "id": iid,
            "name": nm,
            "trait": tnm,
            "special": sp,
            "special_name": catalog.name(sp),
            "other": other,
            "other_name": catalog.name(other),
            "craftable_now": parts.get(other, 0) > 0,
            "in_major": tnm in major_traits,
            "in_comp": tnm in all_traits,
        })

    protected = set()
    if details is not None:
        matching = [e for e in emblem_opts if e["in_comp"]]
        matching.sort(key=lambda e: (not e["craftable_now"], not e["in_major"], e["name"]))
        craftable_match = [e for e in matching if e["craftable_now"]]
        for e in craftable_match:
            protected.add(e["other"])
        if craftable_match:
            chunks = [f"{e['special_name']}+{e['other_name']}→{e['name']}" for e in craftable_match[:2]]
            if crown_hint:
                chunks.append(crown_hint)
            return "可合本阵转职：" + " / ".join(chunks), protected
        if crown_hint:
            return f"可合冠冕：{crown_hint}", protected
        if matching:
            e0 = matching[0]
            return f"锅/铲方案：补【{e0['other_name']}】合{e0['name']}（或留待合冠冕+1人口）", protected
        sp_names = "/".join(catalog.name(s) for s in held_specials)
        return f"锅/铲方案：当前阵无对应{sp_names}纹章，留待合冠冕(+1人口)或重铸", protected

    craftable_any = [e for e in emblem_opts if e["craftable_now"]]
    craftable_any.sort(key=lambda e: (e["special_name"], e["name"]))
    if craftable_any or crown_hint:
        chunks = []
        if crown_hint:
            chunks.append(crown_hint)
        for e in craftable_any[:3]:
            chunks.append(f"{e['special_name']}+{e['other_name']}→{e['name']}")
        return "锅/铲可合：" + " / ".join(chunks[:3]), protected
    sp_names = "/".join(catalog.name(s) for s in held_specials)
    return f"已持{sp_names}：按目标羁绊留散件合纹章，或留待合冠冕(+1人口)", protected


_JEWELED_LOTUS_AUG_IDS = frozenset({"DA_JeweledLotus_I", "DA_JeweledLotus_II"})
_SALVAGE_AUG_IDS = frozenset({"DA_SalvageBin", "DA_SalvageBinPlus"})
_SPELL_CRIT_CORE_ITEMS = frozenset({"DA_JeweledGauntlet", "DA_InfinityEdge"})


def salvage_active_mode(scan=None, owned_augments=None) -> str | None:
    """Return active zero-cost item disassembly mode: 'salvage_bin', 'gwen_scissor', or 'gwen_encounter'."""
    augs = list(owned_augments or ())
    if isinstance(scan, dict):
        augs.extend(scan.get("owned_augments") or ())
    if any(str(a) in _SALVAGE_AUG_IDS for a in augs if a):
        return "salvage_bin"
    if isinstance(scan, dict) and scan.get("has_salvager"):
        return "gwen_scissor"
    if isinstance(scan, dict) and scan.get("gwen_salvage_encounter"):
        s_maj, s_min = _parse_stage(scan.get("stage"))
        # Gwen grants special scissors after the first 2 carousels (2-4 & 3-4); encourage slamming through mid-game (<=4-3).
        if s_maj is None or s_maj <= 3 or (s_maj == 4 and (s_min is None or s_min <= 3)):
            return "gwen_encounter"
    return None
_LOTUS_CRIT_REPLACEMENTS: dict[str, tuple[str, ...]] = {
    "DA_JeweledGauntlet": (
        "DA_RabadonsDeathcap", "DA_ArchangelsStaff", "DA_HextechGunblade", "DA_GiantSlayer", "DA_NashorsTooth",
    ),
    "DA_InfinityEdge": (
        "DA_Deathblade", "DA_GiantSlayer", "DA_StrikersFlail", "DA_KrakensFury", "DA_GuinsoosRageblade",
    ),
}


def has_jeweled_lotus(owned_augments=None, scan=None) -> bool:
    """Return True when the player already owns Jeweled Lotus I or II (team-wide spell crit)."""
    augs = list(owned_augments or ())
    if isinstance(scan, dict):
        augs.extend(scan.get("owned_augments") or ())
    return any(str(a) in _JEWELED_LOTUS_AUG_IDS for a in augs if a)


def _lotus_substitute_item(item_id: str, group: dict | None, existing_ids: set[str], recipes: dict, catalog) -> tuple[str, str] | None:
    """Pick the best non-crit damage substitute when Jeweled Lotus already grants spell crit."""
    base_iid = base_item_id(item_id)
    fallbacks = _LOTUS_CRIT_REPLACEMENTS.get(base_iid)
    if not fallbacks:
        return None
    # Prefer the carrier's own high-stat non-crit choices first (e.g. Deathcap/Archangel for AP, Deathblade/GS for AD)
    for ch in ((group or {}).get("choices") or [])[:12]:
        cid = base_item_id(ch.get("id") or "")
        if (
            cid
            and cid not in _SPELL_CRIT_CORE_ITEMS
            and cid not in existing_ids
            and "Component_" not in cid
            and "Emblem" not in cid
            and "Tactician" not in cid
            and len(recipes.get(cid) or ()) == 2
        ):
            nm = ch.get("name") or (catalog.name(cid) if catalog else cid)
            if "纹章" not in nm and "转职" not in nm:
                return cid, nm
    for fid in fallbacks:
        if fid not in existing_ids and len(recipes.get(fid) or ()) == 2:
            return fid, (catalog.name(fid) if catalog else fid)
    return None


def _can_craft_recipe(recipe, bench_parts: Counter, worn_parts: Counter | None = None) -> tuple[bool, bool]:
    """Return (can_craft_now, uses_worn_component) under exact TFT rules.

    Bench components combine freely with bench or champion-worn components,
    whereas two worn components cannot combine directly without selling a unit.
    """
    if not recipe or len(recipe) != 2:
        return False, False
    c1, c2 = recipe[0], recipe[1]
    worn = worn_parts or Counter()
    if c1 == c2:
        if bench_parts.get(c1, 0) >= 2:
            return True, False
        if bench_parts.get(c1, 0) >= 1 and worn.get(c1, 0) >= 1:
            return True, True
        return False, False
    if bench_parts.get(c1, 0) >= 1 and bench_parts.get(c2, 0) >= 1:
        return True, False
    if (bench_parts.get(c1, 0) >= 1 and worn.get(c2, 0) >= 1) or (
        bench_parts.get(c2, 0) >= 1 and worn.get(c1, 0) >= 1
    ):
        return True, True
    return False, False


def _worn_components_from_scan(scan, owned_augments=None) -> Counter:
    worn = Counter(
        item for item in (
            list((scan or {}).get("equipped_items") or ())
            + list((scan or {}).get("bench_equipped_items") or ())
        )
        if item and "Component_" in str(item)
    )
    # Pinata (DA_Pinata) spawns a non-craftable training dummy holding 3 Giant's Belts;
    # deduct those dummy belts even if combat occlusion only leaves 1-3 visible on a frame.
    augs = set(owned_augments or ()) | set((scan or {}).get("owned_augments") or ())
    if "DA_Pinata" in augs and worn.get("DA_Component_GiantsBelt", 0) > 0:
        rem = worn["DA_Component_GiantsBelt"] - 3
        if rem > 0:
            worn["DA_Component_GiantsBelt"] = rem
        else:
            del worn["DA_Component_GiantsBelt"]
    return worn


def _fmt_craft_entry(item: dict) -> str:
    if item.get("role") in ("副C", "副坦") and item.get("for_unit"):
        return f"{item['name']}({item['recipe']}·给{item['for_unit']})"
    return f"{item['name']}({item['recipe']})"


def craftable_and_carousel(scan, details, catalog, *, owned_augments=None):
    """Compute craftable core items, data-driven carousel priorities, and Reforger component advice."""
    if not details or not catalog:
        return {
            "craftable_now": [], "idle_item_line": None,
            "carousel_components": [], "carousel_mode": "components",
            "carousel_label": "选秀抢", "missing_items": [], "owned_finished": [],
            "held_finished_counts": {},
            "reforge_candidates": [], "reforge_line": None, "spat_pan_line": None, "priority_mode": "carry_first",
        }
    recipes = (catalog.pack.get("academy") or {}).get("recipes") or catalog.pack.get("recipes", {})
    lotus_active = has_jeweled_lotus(owned_augments, scan)
    parts = Counter((scan or {}).get("inventory_components") or {})
    worn_parts = _worn_components_from_scan(scan, owned_augments=owned_augments)
    all_parts = parts + worn_parts
    held_finished = Counter(
        base_item_id(item) for item in (
            list((scan or {}).get("equipped_items") or [])
            + list((scan or {}).get("bench_equipped_items") or [])
            + list((scan or {}).get("inventory_items") or [])
        )
        if "Component_" not in item and item not in parts
    )
    for mi in ((scan or {}).get("manual_owned_items") or ()):
        if mi and "Component_" not in str(mi):
            held_finished[base_item_id(mi)] += 1
    for ig in ((scan or {}).get("manual_ignored_items") or ()):
        if ig:
            held_finished.pop(base_item_id(ig), None)

    hand_authored = details.get("provider") in ("TFT Academy", CUSTOM_PROVIDER)
    builds = {b["unit"]["id"]: b["items"] for b in (details.get("source_builds") or [])} if hand_authored else {}
    role_gear = list(core_gear(details.get("gear") or []))
    prio_profile = _comp_item_priority_profile(details, role_gear, catalog)
    desired = []
    role_alt_pool = {}
    lotus_replaced_any = False
    for role, group in role_gear:
        unit_obj = group.get("unit") or {}
        item_list = builds.get(unit_obj.get("id"), group.get("summary") or [])
        alt_ids = {
            it["id"] for it in (group.get("choices") or [])[:10]
            if it.get("id") and "Component_" not in it["id"]
            and "纹章" not in (it.get("name") or "") and "转职" not in (it.get("name") or "")
            and (not lotus_active or base_item_id(it["id"]) not in _SPELL_CRIT_CORE_ITEMS)
        }
        role_alt_pool.setdefault(role, set()).update(alt_ids)
        unit_picked_ids = {
            base_item_id(it["id"]) for it in item_list[:3]
            if it.get("id") and "Component_" not in it["id"]
        }
        for it in item_list[:3]:
            if it.get("id") and "Component_" not in it["id"]:
                iid = it["id"]
                inm = it.get("name") or catalog.name(iid)
                if lotus_active and base_item_id(iid) in _SPELL_CRIT_CORE_ITEMS:
                    lotus_replaced_any = True
                    # If the player already built IE/JG before picking Lotus, keep it so it credits cleanly;
                    # otherwise swap out IE/JG so we never recommend crafting/grabbing them!
                    if held_finished[base_item_id(iid)] <= 0:
                        sub_pair = _lotus_substitute_item(iid, group, unit_picked_ids, recipes, catalog)
                        if sub_pair:
                            iid, inm = sub_pair
                            unit_picked_ids.add(base_item_id(iid))
                        else:
                            continue
                desired.append((iid, inm, unit_obj.get("name", ""), role))
    existing_desired_ids = {row[0] for row in desired}
    for sub_iid, sub_nm, sub_unm in prio_profile["sub_anchor_items"]:
        if lotus_active and base_item_id(sub_iid) in _SPELL_CRIT_CORE_ITEMS and held_finished[base_item_id(sub_iid)] <= 0:
            lotus_replaced_any = True
            continue
        if sub_iid not in existing_desired_ids:
            desired.append((sub_iid, sub_nm, sub_unm, "副C"))

    # Pass 1: Deduct exact core BiS items already equipped or sitting on item bench.
    remaining_held = Counter(held_finished)
    # Also credit held S19 Artifacts toward the core standard item they directly substitute for!
    from .artifacts import is_artifact_item, recommend_artifact_for_comp
    for iid, cnt in list(held_finished.items()):
        if cnt > 0 and is_artifact_item(iid):
            ev = recommend_artifact_for_comp(catalog, iid, details)
            rep_id = ev.get("replaces_id")
            if rep_id and ev.get("holder_id"):
                remaining_held[rep_id] += cnt
    missing = []
    for item_id, item_name, unit_name, role in desired:
        if remaining_held[item_id] > 0:
            remaining_held[item_id] -= 1
            continue
        missing.append((item_id, item_name, unit_name, role))

    # Pass 1.5: Team-wide functional utility equivalence (cross-role).
    # Holding Evenshroud on a tank satisfies Armor Sunder (Last Whisper) for the team;
    # Ionic Spark / Blighting Jewel / Statikk Shiv satisfies MR Shred (Void Staff);
    # Sunfire Cape / Red Buff / Morellonomicon satisfies team-wide Burn/Wound.
    held_all_set = {iid for iid, cnt in held_finished.items() if cnt > 0}
    if missing and held_all_set:
        still_missing = []
        for row in missing:
            m_id = base_item_id(row[0])
            utility_group = next((grp for grp in _TEAM_UTILITY_GROUPS if m_id in grp), None)
            matched_util = next((u for u in (utility_group or ()) if u != m_id and u in held_all_set), None)
            if matched_util:
                if remaining_held[matched_util] > 0:
                    remaining_held[matched_util] -= 1
                continue
            still_missing.append(row)
        missing = still_missing

    # Pass 2: Deduct functionally compatible substitute items already owned (using both
    # _STRICT_SLOT_RULES—matching the UI "平替" table—and MetaTFT's per-role choices[:10]).
    for item_id in list(remaining_held.elements()):
        if not missing:
            break
        base_owned = base_item_id(item_id)
        owned_rec = set(recipes.get(base_owned) or ())
        scored_cands = []
        for idx, row in enumerate(missing):
            m_base = base_item_id(row[0])
            rule = _STRICT_SLOT_RULES.get(m_base)
            same_role_alt = item_id in role_alt_pool.get(row[3], ())
            is_strict = bool(rule and base_owned in rule[0])
            is_sec = bool(rule and base_owned in rule[1])
            if not (is_strict or (is_sec and (same_role_alt or not role_alt_pool.get(row[3]))) or same_role_alt):
                continue
            tier_rank = 3 if is_strict else (2 if is_sec else 1)
            shared = len(owned_rec & set(recipes.get(m_base) or ()))
            scored_cands.append((tier_rank, 1 if same_role_alt else 0, shared, -idx, idx))
        if not scored_cands:
            continue
        best_idx = max(scored_cands)[-1]
        missing.pop(best_idx)
        remaining_held[item_id] -= 1

    owned_finished_names = []
    for iid, cnt in held_finished.items():
        nm = catalog.name(iid)
        owned_finished_names.append(f"{nm}×{cnt}" if cnt > 1 else nm)

    craftable_now = []
    seen_craft = set()
    needed_parts = Counter()
    carry_needed_parts = Counter()
    carry_part_items: dict[str, str] = {}
    role_order = prio_profile["role_order"]
    ordered_missing = sorted(missing, key=lambda row: role_order.get(row[3], 9))
    for item_id, item_name, unit_name, role in ordered_missing:
        recipe = recipes.get(item_id) or []
        if len(recipe) != 2:
            continue
        req = Counter(recipe)
        needed_parts.update(req)
        if role == "主C":
            carry_needed_parts.update(req)
            for comp_id in recipe:
                carry_part_items.setdefault(comp_id, item_name)
        can_craft, uses_worn = _can_craft_recipe(recipe, parts, worn_parts)
        if item_id not in seen_craft and can_craft:
            seen_craft.add(item_id)
            rec_label = "+".join(catalog.name(c) for c in recipe)
            if uses_worn:
                rec_label += "·含棋子散件"
            craftable_now.append({
                "id": item_id,
                "name": item_name,
                "for_unit": unit_name,
                "role": role,
                "components": [catalog.name(c) for c in recipe],
                "component_ids": list(recipe),
                "recipe": rec_label,
                "uses_worn": uses_worn,
            })

    stage_num, _ = _parse_stage((scan or {}).get("stage"))
    player_hp = (scan or {}).get("hp")
    low_hp_survival = bool(
        isinstance(player_hp, int) and 1 <= player_hp <= 35 and (stage_num is None or stage_num >= 3)
    )
    salvage_mode = salvage_active_mode(scan, owned_augments)

    # Secondary Carry / Secondary Tank craftable BiS (e.g. Evelynn Infinity Edge / Nashor's Tooth)
    # when core slots aren't already filling both craftable suggestions, while protecting scarce
    # unbuilt Main Carry components early unless in Low-HP / Salvage / >=4-component anti-hoard mode.
    sec_gear = list(secondary_gear(details.get("gear") or []))
    if len(craftable_now) < 2 and sec_gear and parts.total() >= 1:
        sec_remaining = Counter(remaining_held)
        for sec_role, sec_group in sec_gear:
            if len(craftable_now) >= 2:
                break
            sec_unit = sec_group.get("unit") or {}
            sec_uname = sec_unit.get("name", "")
            sec_items = builds.get(sec_unit.get("id"), sec_group.get("summary") or [])
            sec_picked_ids = {
                base_item_id(it["id"]) for it in sec_items[:3]
                if it.get("id") and "Component_" not in it["id"]
            }
            for it in sec_items[:3]:
                if len(craftable_now) >= 2:
                    break
                iid = it.get("id")
                if not iid or "Component_" in iid:
                    continue
                inm = it.get("name") or catalog.name(iid)
                if lotus_active and base_item_id(iid) in _SPELL_CRIT_CORE_ITEMS and held_finished[base_item_id(iid)] <= 0:
                    sub_pair = _lotus_substitute_item(iid, sec_group, sec_picked_ids, recipes, catalog)
                    if not sub_pair:
                        continue
                    iid, inm = sub_pair
                    sec_picked_ids.add(base_item_id(iid))
                if sec_remaining[iid] > 0:
                    sec_remaining[iid] -= 1
                    continue
                if iid in seen_craft:
                    continue
                recipe = recipes.get(iid) or []
                if len(recipe) != 2:
                    continue
                can_craft, uses_worn = _can_craft_recipe(recipe, parts, worn_parts)
                if not can_craft:
                    continue
                if not low_hp_survival and not salvage_mode and parts.total() < 4:
                    if any(
                        carry_needed_parts.get(c, 0) > 0 and all_parts.get(c, 0) <= carry_needed_parts[c]
                        for c in recipe
                    ):
                        continue
                seen_craft.add(iid)
                rec_label = "+".join(catalog.name(c) for c in recipe)
                if uses_worn:
                    rec_label += "·含棋子散件"
                craftable_now.append({
                    "id": iid,
                    "name": inm,
                    "for_unit": sec_uname,
                    "role": sec_role,
                    "components": [catalog.name(c) for c in recipe],
                    "component_ids": list(recipe),
                    "recipe": rec_label,
                    "uses_worn": uses_worn,
                })

    # Detect idle completed items sitting unused on the item bench (e.g. Thief's Gloves, Nashor's Tooth)
    # excluding components, emblems, artifacts, consumables, and Tactician's Crowns (which work on bench).
    idle_item_line = None
    raw_inv = list((scan or {}).get("inventory_items") or [])
    if raw_inv:
        all_role_groups = list(role_gear) + list(sec_gear)
        tg_target = None
        for r_lbl, grp in sec_gear:
            unm = (grp.get("unit") or {}).get("name")
            if r_lbl == "副坦" and unm:
                tg_target = f"副坦 {unm}"
                break
        if not tg_target:
            for r_lbl, grp in sec_gear:
                unm = (grp.get("unit") or {}).get("name")
                if unm:
                    tg_target = f"{r_lbl} {unm}"
                    break
        tg_target = tg_target or "副坦/战士"

        idle_parts = []
        seen_idle = set()
        for iid in raw_inv:
            if not iid or "Component_" in str(iid) or iid in parts:
                continue
            if is_artifact_item(iid):
                continue
            base_iid = base_item_id(iid)
            if base_iid in seen_idle:
                continue
            nm = catalog.name(iid) or str(iid)
            if (
                "Emblem" in str(iid) or "纹章" in nm or "转职" in nm
                or "Tactician" in str(iid) or "冠冕" in nm or "披风" in nm or "盾牌" in nm
            ):
                continue
            if base_iid not in recipes and "Radiant" not in str(iid) and base_iid != "DA_ThiefsGloves":
                continue
            seen_idle.add(base_iid)
            if base_iid == "DA_ThiefsGloves":
                idle_parts.append(f"{nm}(立刻给0装{tg_target}，别吃灰)")
            else:
                holder_tag = None
                for r_lbl, grp in all_role_groups:
                    unm = (grp.get("unit") or {}).get("name")
                    if not unm:
                        continue
                    sum_ids = {base_item_id(x.get("id") or "") for x in (grp.get("summary") or [])[:3]}
                    if base_iid in sum_ids:
                        holder_tag = f"给{r_lbl} {unm}"
                        break
                if not holder_tag:
                    for r_lbl, grp in all_role_groups:
                        unm = (grp.get("unit") or {}).get("name")
                        if not unm:
                            continue
                        ch_ids = {base_item_id(x.get("id") or "") for x in (grp.get("choices") or [])[:10]}
                        if base_iid in ch_ids:
                            holder_tag = f"给{r_lbl} {unm}"
                            break
                idle_parts.append(f"{nm}({holder_tag or '尽快上场穿戴'})")
            if len(idle_parts) >= 2:
                break
        if idle_parts:
            idle_item_line = "备战闲置成装：" + " / ".join(idle_parts)

    # Scarce carry-component protection ("防手滑"): warn when a craftable non-carry item
    # consumes a component still strictly needed by an unbuilt primary-carry (主C) core item.
    # Automatically bypassed in Low-HP Emergency Survival Mode ("应合尽合") OR when bench is
    # hoarding >= 4 raw components (slaming tempo items beats bleeding early HP!).
    _TEMPO_FLEX_ORDER = tuple(
        fid for fid in (
            "DA_GargoyleStoneplate", "DA_WarmogsArmor", "DA_SunfireCape", "DA_Evenshroud",
            "DA_SpiritVisage", "DA_SteadfastHeart", "DA_IonicSpark", "DA_ProtectorsVow",
            "DA_SpearOfShojin", "DA_JeweledGauntlet", "DA_InfinityEdge", "DA_GuinsoosRageblade",
            "DA_Bloodthirster", "DA_HandOfJustice", "DA_SteraksGage", "DA_TitansResolve",
            "DA_Morellonomicon", "DA_RedBuff", "DA_VoidStaff", "DA_LastWhisper",
            "DA_AdaptiveHelm", "DA_GiantSlayer", "DA_NashorsTooth", "DA_BlueBuff",
            "DA_RabadonsDeathcap", "DA_Deathblade", "DA_ArchangelsStaff",
        )
        if not (lotus_active and fid in _SPELL_CRIT_CORE_ITEMS)
    )
    craft_caution_line = None
    tempo_slam_line = None
    if low_hp_survival and all_parts.total() >= 2 and parts.total() >= 1:
        if craftable_now:
            top_names = " / ".join(c["name"] for c in craftable_now[:2])
            craft_caution_line = f"🩸 残血锁血(HP {player_hp})：散件应合尽合！立合【{top_names}】先保血"
        else:
            flex_hits = []
            for fid in _TEMPO_FLEX_ORDER:
                frec = recipes.get(fid) or []
                if len(frec) == 2 and _can_craft_recipe(frec, parts, worn_parts)[0]:
                    fnm = catalog.name(fid)
                    if fnm and fnm not in flex_hits:
                        flex_hits.append(fnm)
                if len(flex_hits) >= 2:
                    break
            if flex_hits:
                craft_caution_line = (
                    f"🩸 残血锁血(HP {player_hp})：别等完美神装，散件应合尽合！可立合【{' / '.join(flex_hits)}】苟分"
                )
            elif parts.total() >= 3:
                craft_caution_line = (
                    f"🩸 残血锁血(HP {player_hp})：备战堆有 {parts.total()} 件散件，尽量合即战力成装先保血"
                )
    else:
        # Gwen Scissors / Salvage Bin OR early/mid anti-hoarding tempo slams:
        # - With Gwen's Scissor Salvager or Salvage Bin, slamming completed items has ZERO sunk cost
        #   because they can be cleanly disassembled back into components -> encourage slamming at >=2 components!
        # - Otherwise, trigger anti-hoarding tempo slams when holding >=4 raw components with no BiS craftable.
        slam_threshold = 2 if salvage_mode else 4
        if not craftable_now and all_parts.total() >= slam_threshold and parts.total() >= 1:
            comp_alt_ids = set().union(*role_alt_pool.values()) if role_alt_pool else set()
            alt_hits: list[str] = []
            for fid in _TEMPO_FLEX_ORDER:
                if fid not in comp_alt_ids:
                    continue
                frec = recipes.get(fid) or []
                if len(frec) == 2 and _can_craft_recipe(frec, parts, worn_parts)[0]:
                    fnm = catalog.name(fid)
                    if fnm and fnm not in alt_hits:
                        alt_hits.append(fnm)
                if len(alt_hits) >= 2:
                    break
            if len(alt_hits) < 2:
                for fid in _TEMPO_FLEX_ORDER:
                    frec = recipes.get(fid) or []
                    if len(frec) == 2 and _can_craft_recipe(frec, parts, worn_parts)[0]:
                        fnm = catalog.name(fid)
                        if fnm and fnm not in alt_hits:
                            alt_hits.append(fnm)
                    if len(alt_hits) >= 2:
                        break
            if alt_hits:
                if salvage_mode == "salvage_bin":
                    tempo_slam_line = (
                        f"✂ 打捞桶（卖卡无损拆件）：备战有 {parts.total()} 件散件，放心先合【{' / '.join(alt_hits)}】打连胜保血，随时卖卡拆回做神装"
                    )
                elif salvage_mode in ("gwen_scissor", "gwen_encounter"):
                    tempo_slam_line = (
                        f"✂ 格温打捞术（剪子无损拆件）：备战有 {parts.total()} 件散件，放心先合【{' / '.join(alt_hits)}】打连胜保血，后续随时剪回做神装"
                    )
                else:
                    tempo_slam_line = (
                        f"合过渡保血：备战已堆 {parts.total()} 件散件，别贪完美神装，可先合【{' / '.join(alt_hits)}】稳血保容错"
                    )

        # Only warn "防手滑" when bench is NOT overloaded (<=3 components) AND no zero-cost salvage/scissors mode is active!
        if carry_needed_parts and craftable_now and parts.total() <= 3 and not salvage_mode:
            for c_item in craftable_now:
                if c_item.get("role") == "主C":
                    continue
                c_req = Counter(c_item.get("component_ids") or ())
                for comp_id, used_n in c_req.items():
                    need_c = carry_needed_parts.get(comp_id, 0)
                    if need_c > 0 and (parts.get(comp_id, 0) - used_n) < need_c:
                        target_carry_item = carry_part_items.get(comp_id, "主C核心装")
                        c_item["caution"] = f"会占用主C【{target_carry_item}】的{catalog.name(comp_id)}"
                        if not craft_caution_line:
                            craft_caution_line = (
                                f"防手滑：先合【{c_item['name']}】会占用主C【{target_carry_item}】的{catalog.name(comp_id)}"
                            )
                        break

    late_carousel = bool(stage_num is not None and stage_num >= 5)

    if late_carousel:
        # Stage 5-1+ carousels only offer completed items / emblems, never raw components.
        carousel_mode = "completed"
        missing_roles = {row[3] for row in ordered_missing}
        if not ordered_missing:
            late_suffix = "（补副C/功能装）"
        elif missing_roles == {"主C"}:
            late_suffix = "（主C优先）"
        elif missing_roles == {"主坦"}:
            late_suffix = "（主坦优先）"
        else:
            late_suffix = prio_profile["label_suffix"]
        carousel_label = "选秀抢成装" + late_suffix
        completed_picks = []
        seen_pick = set()

        def _push_pick(iid, nm):
            if not nm or (iid and iid in seen_pick) or (not iid and nm in seen_pick):
                return
            seen_pick.add(iid or nm)
            completed_picks.append({"id": iid or "", "name": nm, "need": 1})

        # 1. Missing core completed items in comp-priority role order
        for item_id, item_name, _, _ in ordered_missing:
            _push_pick(item_id, item_name)
        # 2. Key conditional emblems for this comp (only emblems matching comp's actual traits, not random 1-off picks)
        all_comp_traits, major_comp_traits = _comp_trait_name_sets(details, catalog)
        allowed_emblem_traits = major_comp_traits or all_comp_traits
        for g in (details.get("gear") or []):
            for it in (g.get("conditional") or []):
                iid = it.get("id")
                nm = it.get("name") or (catalog.name(iid) if iid else "")
                if iid and ("纹章" in nm or "转职" in nm) and held_finished[iid] <= 0:
                    tnm = _emblem_trait_label(nm)
                    if not allowed_emblem_traits or tnm in allowed_emblem_traits:
                        _push_pick(iid, nm)
        # 3. Missing overflow / secondary carry & tank completed items when core is nearly/fully done
        extra_remaining = Counter(remaining_held)
        for _, group in secondary_gear(details.get("gear") or []):
            unit_obj = group.get("unit") or {}
            item_list = builds.get(unit_obj.get("id"), group.get("summary") or [])
            for it in item_list[:3]:
                iid = it.get("id")
                if not iid or "Component_" in iid:
                    continue
                if lotus_active and base_item_id(iid) in _SPELL_CRIT_CORE_ITEMS:
                    continue
                if extra_remaining[iid] > 0:
                    extra_remaining[iid] -= 1
                    continue
                _push_pick(iid, it.get("name") or catalog.name(iid))
        if not completed_picks:
            _push_pick("", "补副C/副坦成装或对应纹章")
        carousel_components = completed_picks[:3]
    else:
        carousel_mode = "components"
        carousel_label = "选秀抢" + prio_profile["label_suffix"]
        # Data-driven per-comp role weighting + strong instant-slam & scarce-carry-component priority.
        # Picking a component that IMMEDIATELY completes a missing 主C core item with an existing bench
        # component should strongly outrank un-craftable tank belts/vests.
        deficit = needed_parts - all_parts
        part_scores = Counter()
        avail = Counter(all_parts)
        weights = prio_profile["weights"]
        p_bonus = prio_profile["pair_bonus"]
        instant_slam_map: dict[str, tuple[int, str]] = {}
        _ROLE_SLAM_BONUS = {"主C": 1.85, "主坦": 1.10, "副C": 0.75, "副坦": 0.65}
        _ROLE_SLAM_PRIO = {"主C": 0, "主坦": 1, "副C": 2, "副坦": 3}

        def _mark_instant(cid_need: str, role_lbl: str, item_lbl: str):
            pr = _ROLE_SLAM_PRIO.get(role_lbl, 9)
            prev_m = instant_slam_map.get(cid_need)
            if prev_m is None or pr < prev_m[0]:
                instant_slam_map[cid_need] = (pr, item_lbl)

        for item_id, item_name, _, role in ordered_missing:
            recipe = recipes.get(item_id) or []
            if len(recipe) != 2:
                continue
            w_role = weights.get(role, 1.0)
            pb = max(p_bonus.get(role, 0.3), _ROLE_SLAM_BONUS.get(role, 0.65))
            c1, c2 = recipe[0], recipe[1]
            if c1 == c2:
                if avail[c1] >= 2:
                    avail[c1] -= 2
                elif avail[c1] == 1:
                    avail[c1] -= 1
                    part_scores[c1] += w_role + pb
                    _mark_instant(c1, role, item_name)
                else:
                    part_scores[c1] += w_role * 2.0
            else:
                has1, has2 = avail[c1] > 0, avail[c2] > 0
                if has1 and has2:
                    avail[c1] -= 1
                    avail[c2] -= 1
                elif has1 and not has2:
                    avail[c1] -= 1
                    part_scores[c2] += w_role + pb
                    _mark_instant(c2, role, item_name)
                elif has2 and not has1:
                    avail[c2] -= 1
                    part_scores[c1] += w_role + pb
                    _mark_instant(c1, role, item_name)
                else:
                    part_scores[c1] += w_role
                    part_scores[c2] += w_role

        # Extra scarcity priority when 主C strictly needs >=2 copies of the same component (e.g. 2-3 BF Swords),
        # unless the comp is explicitly tank-first with no instant carry slam ready on bench.
        for cid, need_c in carry_needed_parts.items():
            if need_c >= 2 and deficit.get(cid, 0) >= 2:
                if prio_profile["mode"] != "tank_first" or cid in instant_slam_map:
                    part_scores[cid] += 0.55 * (min(need_c, 3) - 1)

        ref_carousel = prio_profile["ref_carousel"]
        for rank_i, ref_id in enumerate(ref_carousel[:2]):
            nudge = 0.45 if rank_i == 0 else 0.20
            if "Component_" in ref_id and deficit[ref_id] > 0:
                part_scores[ref_id] += nudge
            else:
                for p in (recipes.get(ref_id) or ()):
                    if deficit[p] > 0:
                        part_scores[p] += nudge

        prio_rank = {cid: idx for idx, cid in enumerate(ref_carousel)}
        ranked_parts = sorted(
            [(cid, cnt) for cid, cnt in deficit.items() if cnt > 0 and "Component_" in cid],
            key=lambda pair: (-round(part_scores.get(pair[0], 0.0), 3), -pair[1], prio_rank.get(pair[0], 99), catalog.name(pair[0])),
        )
        # Backfill up to 3 priority components when main Carry+Tank deficit has <3 components
        # (e.g., Stage 4 when Carry is already 3-itemed and Tank only lacks 1 Belt).
        if len(ranked_parts) < 3:
            seen_cids = {cid for cid, _ in ranked_parts}
            # 1) Secondary carry / tank missing item recipes
            sec_rem = Counter(remaining_held)
            sec_avail = Counter(avail)
            for _, grp in secondary_gear(details.get("gear") or [])[:2]:
                uobj = grp.get("unit") or {}
                item_list = builds.get(uobj.get("id"), grp.get("summary") or [])
                for it in item_list[:3]:
                    iid = it.get("id")
                    if not iid or "Component_" in iid:
                        continue
                    if lotus_active and base_item_id(iid) in _SPELL_CRIT_CORE_ITEMS:
                        continue
                    if sec_rem[iid] > 0:
                        sec_rem[iid] -= 1
                        continue
                    rec = recipes.get(iid) or []
                    if len(rec) != 2:
                        continue
                    c1, c2 = rec[0], rec[1]
                    for need_c, other_c in ((c1, c2), (c2, c1)):
                        if len(ranked_parts) >= 3:
                            break
                        if "Component_" in need_c and need_c not in seen_cids:
                            seen_cids.add(need_c)
                            ranked_parts.append((need_c, 1))
                            if sec_avail[other_c] > 0 and need_c not in instant_slam_map:
                                _mark_instant(need_c, "副C", it.get("name") or catalog.name(iid))
                    if len(ranked_parts) >= 3:
                        break
                if len(ranked_parts) >= 3:
                    break
            # 2) Reference carousel priority components / completed item recipes
            if len(ranked_parts) < 3 and ref_carousel:
                for ref_id in ref_carousel:
                    if len(ranked_parts) >= 3:
                        break
                    if "Component_" in ref_id and ref_id not in seen_cids:
                        seen_cids.add(ref_id)
                        ranked_parts.append((ref_id, 1))
                    else:
                        for p in (recipes.get(ref_id) or ()):
                            if len(ranked_parts) >= 3:
                                break
                            if "Component_" in p and p not in seen_cids:
                                seen_cids.add(p)
                                ranked_parts.append((p, 1))
        carousel_components = [
            {
                "id": cid,
                "name": catalog.name(cid),
                "need": cnt,
                "instant_item": instant_slam_map[cid][1] if cid in instant_slam_map else None,
            }
            for cid, cnt in ranked_parts[:3]
        ]

    # Reforger component advice: only when player owns a Reforger on bench AND holds unneeded/excess normal components
    _NON_REFORGE_COMPONENTS = {"DA_Component_Spatula", "DA_Component_FryingPan"}
    spat_pan_line, spat_protected_parts = build_spatula_pan_advice(scan, catalog, details=details)
    has_reforger = bool((scan or {}).get("has_reforger"))
    reforge_candidates = []
    reforge_line = None
    if has_reforger and parts:
        # Track components still wanted by secondary carry / tank (副C / 副坦) so we never falsely claim
        # "completely unneeded" when an overflow carry (e.g. Kai'Sa Guinsoo) can still use that component.
        overflow_part_uses = {}
        ov_rem = Counter(remaining_held)
        for ov_role, grp in secondary_gear(details.get("gear") or [])[:2]:
            uobj = grp.get("unit") or {}
            uname = uobj.get("name", "")
            item_list = builds.get(uobj.get("id"), grp.get("summary") or [])
            for it in item_list[:3]:
                iid = it.get("id")
                if not iid or "Component_" in iid:
                    continue
                if ov_rem[iid] > 0:
                    ov_rem[iid] -= 1
                    continue
                inm = it.get("name") or catalog.name(iid)
                for p in (recipes.get(iid) or ()):
                    if "Component_" in p and p not in overflow_part_uses:
                        overflow_part_uses[p] = (ov_role, uname, inm)

        deficit_all = needed_parts - parts
        wanted_normal = {
            cid for cid, cnt in deficit_all.items()
            if cnt > 0 and "Component_" in cid and cid not in _NON_REFORGE_COMPONENTS
        }
        if len(wanted_normal) >= 2:
            for cid, cnt in parts.items():
                if "Component_" not in cid or cid in _NON_REFORGE_COMPONENTS or cid in spat_protected_parts:
                    continue
                core_need = needed_parts.get(cid, 0)
                excess = cnt - core_need
                if excess <= 0:
                    continue
                hit_cnt = len(wanted_normal - {cid})
                hit_pct = round(hit_cnt / 7 * 100)
                if hit_pct >= 28:
                    ov_use = overflow_part_uses.get(cid)
                    reforge_candidates.append({
                        "id": cid,
                        "name": catalog.name(cid),
                        "excess": excess,
                        "zero_need": core_need == 0,
                        "truly_unused": core_need == 0 and ov_use is None,
                        "overflow_use": ov_use,
                        "hit_pct": hit_pct,
                    })
            reforge_candidates.sort(
                key=lambda row: (
                    not row["truly_unused"],
                    row["overflow_use"] is not None,
                    not row["zero_need"],
                    -row["excess"],
                    -row["hit_pct"],
                    row["name"],
                )
            )
            if reforge_candidates:
                c0 = reforge_candidates[0]
                pct = c0["hit_pct"]
                if len(reforge_candidates) == 1:
                    if c0["overflow_use"]:
                        r0, u0, i0 = c0["overflow_use"]
                        reforge_line = f"可重铸：{c0['name']}（主核不需，{r0}{u0}「{i0}」可用 · 抢战力可敲 · {pct}%出核心）"
                    else:
                        reason = "全队不需要" if c0["zero_need"] else "主核数量溢出"
                        reforge_line = f"可重铸：{c0['name']}（{reason} · {pct}%出核心件）"
                else:
                    c1 = reforge_candidates[1]
                    if c0["overflow_use"] is None and c1["overflow_use"] is not None:
                        r1, u1, i1 = c1["overflow_use"]
                        reforge_line = f"优先重铸：{c0['name']}（全队不需 · {pct}%出核心；{c1['name']}可供{r1}{u1}做{i1}）"
                    elif c0["overflow_use"] is not None:
                        r0, u0, i0 = c0["overflow_use"]
                        top_names = " / ".join(c["name"] for c in reforge_candidates[:2])
                        reforge_line = f"可重铸：{top_names}（主核不需，{r0}{u0}「{i0}」可用 · 抢战力可敲 · 单件{pct}%出核心）"
                    else:
                        top_names = " / ".join(c["name"] for c in reforge_candidates[:2])
                        reforge_line = f"可重铸：{top_names}（多余散件可一起重铸 · 单件{pct}%出核心）"

    missing_items = [{"id": iid, "name": name, "for_unit": uname, "role": role} for iid, name, uname, role in missing]
    return {
        "craftable_now": craftable_now,
        "idle_item_line": idle_item_line,
        "craft_caution_line": craft_caution_line,
        "tempo_slam_line": tempo_slam_line,
        "lotus_replaced": bool(lotus_active and lotus_replaced_any),
        "salvage_mode": salvage_mode,
        "carousel_components": carousel_components,
        "carousel_mode": carousel_mode,
        "carousel_label": carousel_label,
        "priority_mode": prio_profile["mode"],
        "missing_items": missing_items,
        "owned_finished": owned_finished_names,
        "held_finished_counts": dict(held_finished),
        "reforge_candidates": reforge_candidates,
        "reforge_line": reforge_line,
        "spat_pan_line": spat_pan_line,
    }


def flexible_item_slams(scan, catalog, *, source="metatft", goal="win",
                        excluded_comps=None, allowed_comps=None, library=None):
    """Recommend flexible early-game item slams craftable now that keep the most meta lines open."""
    parts = Counter((scan or {}).get("inventory_components") or {})
    worn_parts = _worn_components_from_scan(scan)
    if not catalog or parts.total() < 1 or (parts + worn_parts).total() < 2:
        return []
    recipes = (catalog.pack.get("academy") or {}).get("recipes") or catalog.pack.get("recipes", {})
    craftable_recipes = {}
    for item_id, recipe in recipes.items():
        if "Component_" in item_id or len(recipe) != 2:
            continue
        if _can_craft_recipe(recipe, parts, worn_parts)[0]:
            craftable_recipes[item_id] = recipe
    if not craftable_recipes:
        return []

    excluded = {str(cid) for cid in (excluded_comps or ()) if cid}
    allowed = {str(cid) for cid in (allowed_comps or ()) if cid}
    lib = library if (library and library.source == source) else CompLibrary(catalog, source)
    pool_entries = list(lib.entries(goal, limit=None if allowed else 16))
    if source != "custom" and any(cid.startswith("custom:") for cid in allowed):
        try:
            custom_lib = CompLibrary(catalog, "custom")
            seen_ids = {str(e["id"]) for e in pool_entries}
            for ce in custom_lib.entries(goal, limit=None):
                if str(ce["id"]) in allowed and str(ce["id"]) not in seen_ids:
                    pool_entries.append(ce)
                    seen_ids.add(str(ce["id"]))
        except Exception:
            pass
    top_entries = [
        e for e in pool_entries
        if str(e["id"]) not in excluded and (not allowed or str(e["id"]) in allowed)
    ][:12]
    usage = {}
    for entry in top_entries:
        seen_in_comp = set()
        for group in entry.get("gear") or ():
            for item in (group.get("summary") or ())[:3]:
                iid = item.get("id")
                if iid in craftable_recipes and iid not in seen_in_comp:
                    seen_in_comp.add(iid)
                    usage.setdefault(iid, []).append(entry["name"])
    ranked = sorted(usage.items(), key=lambda pair: (-len(pair[1]), catalog.name(pair[0])))
    results = []
    for iid, comp_names in ranked[:2]:
        recipe = craftable_recipes[iid]
        results.append({
            "id": iid,
            "name": catalog.name(iid),
            "recipe": "+".join(catalog.name(c) for c in recipe),
            "comp_count": len(comp_names),
            "sample_comps": comp_names[:3],
        })
    return results


def _bridge_matches_comp(details, related, catalog):
    """Ensure a bridged Academy guide actually shares the same core frontline/roster (never graft a mismatched tank line)."""
    if not details or not related or not related.get("id") or not catalog:
        return False
    guide = find_comp(catalog, related["id"])
    if not guide:
        return False
    comp_units = {u["id"] for u in (details.get("units") or []) if u.get("id")}
    guide_units = set(guide.get("units") or [])
    if not comp_units or not guide_units:
        return False
    overlap = len(comp_units & guide_units)
    ratio = overlap / max(1, min(len(comp_units), len(guide_units)))
    if overlap < 5 and ratio < 0.70:
        return False
    # If the MetaTFT comp has a clear main tank, require that tank to exist in the bridged guide too.
    role_gear = list(core_gear(details.get("gear") or []))
    tank_id = next((g["unit"]["id"] for r, g in role_gear if r == "主坦" and g.get("unit")), None)
    if tank_id and tank_id not in guide_units:
        return False
    return True


_EMPIRICAL_COORDS_CACHE: dict[int, dict[str, tuple[float, float]]] = {}
_FRONTLINE_TRAITS = frozenset({
    "DA_Bodyguard19",
    "DA_Juggernaut19",
    "DA_Frontman19",
    "DA_Illbeats19",
    "DA_Mosher19",
    "DA_Renegade19",
    "DA_BaronNashor19_UniqueTrait",
    "DA_DrMundo19_UniqueTrait",
    "DA_Garen19_UniqueTrait",
    "DA_Rell19_UniqueTrait",
    "DA_Alistar19_UniqueTrait",
    "DA_Amumu19_UniqueTrait",
    "DA_Nunu19_UniqueTrait",
    "DA_Gwen19_UniqueTrait",
    "DA_Rakan19_UniqueTrait",
})
_FRONT_COL_ORDER = (3, 2, 4, 1, 5, 0, 6)
_BACK_COL_ORDER = (0, 6, 1, 5, 2, 4, 3)


def _empirical_champion_coords(catalog):
    """Average (row, col) for every champion seen across Challenger TFT Academy boards."""
    pack_id = id(getattr(catalog, "pack", catalog))
    cached = _EMPIRICAL_COORDS_CACHE.get(pack_id)
    if cached is not None:
        return cached
    buckets: dict[str, list[tuple[int, int]]] = {}
    for guide in academy_reference(catalog).get("comps", []):
        units = guide.get("position_units") or guide.get("final_units") or []
        for unit in units:
            uid = unit.get("id")
            idx = unit.get("board_index")
            if uid and type(idx) is int and 0 <= idx < 28:
                buckets.setdefault(uid, []).append((idx // 7, idx % 7))
    coords = {
        uid: (
            sum(r for r, _ in pts) / len(pts),
            sum(c for _, c in pts) / len(pts),
        )
        for uid, pts in buckets.items()
    }
    if len(_EMPIRICAL_COORDS_CACHE) >= 4:
        _EMPIRICAL_COORDS_CACHE.clear()
    _EMPIRICAL_COORDS_CACHE[pack_id] = coords
    return coords


SPECIAL_BOARD_TOKENS: dict[str, dict] = {
    "TFT19_Demonvision_InfernalIdol": {
        "id": "SPECIAL:TFT19_Demonvision_InfernalIdol",
        "source_id": "TFT19_Demonvision_InfernalIdol",
        "name": "恶魔偶像",
        "short_label": "偶像",
        "trait_id": "DA_DemonVision19",
        "trait_name": "摇滚恶魔",
        "min_trait": 3,
        "accent": "#F43F5E",
        "bg": "#3B1320",
        "tooltip": "恶魔偶像（摇滚恶魔场地道具 · 按攻略格位摆放触发羁绊效果）",
    },
    "TFT19_Maracas": {
        "id": "SPECIAL:TFT19_Maracas",
        "source_id": "TFT19_Maracas",
        "name": "海之歌沙锤",
        "short_label": "沙锤",
        "trait_id": "DA_OceanSong19",
        "trait_name": "海之歌",
        "min_trait": 3,
        "accent": "#38BDF8",
        "bg": "#112B3C",
        "tooltip": "海之歌沙锤（海之歌场地乐器 · 按攻略格位摆放给友军增益）",
    },
    "TFT19_Ukelele": {
        "id": "SPECIAL:TFT19_Ukelele",
        "source_id": "TFT19_Ukelele",
        "name": "海之歌尤克里里",
        "short_label": "琴",
        "trait_id": "DA_OceanSong19",
        "trait_name": "海之歌",
        "min_trait": 3,
        "accent": "#2DD4BF",
        "bg": "#103235",
        "tooltip": "海之歌尤克里里（海之歌场地乐器 · 按攻略格位摆放给友军增益）",
    },
}


def _special_token_for_cell(cell: dict) -> dict | None:
    sid = cell.get("source_id")
    if isinstance(sid, str) and sid in SPECIAL_BOARD_TOKENS:
        return SPECIAL_BOARD_TOKENS[sid]
    cid = cell.get("id")
    if isinstance(cid, str) and cid.startswith("SPECIAL:"):
        return SPECIAL_BOARD_TOKENS.get(cid[len("SPECIAL:"):])
    return None


def _make_special_cell(tok: dict, row: int, col: int, base: dict | None = None) -> dict:
    return {
        **(base or {}),
        "id": tok["id"],
        "source_id": tok["source_id"],
        "name": tok["name"],
        "short_label": tok["short_label"],
        "board_index": row * 7 + col,
        "row": row,
        "column": col,
        "is_special": True,
        "special_accent": tok["accent"],
        "special_bg": tok["bg"],
        "tooltip": tok["tooltip"],
        "trait_id": tok["trait_id"],
        "min_trait": tok["min_trait"],
        "is_three_star": False,
        "stars": 0,
        "cost": None,
    }


def _reconcile_bridged_cells(cells, details, catalog, target_stars):
    """Sync a bridged Academy board 1-to-1 with MetaTFT's exact roster.

    Keeps every shared champion at its original Academy hex, preserves trait-active
    special placeable board tokens (e.g. Demon Idol, Beach Pop Maracas/Ukulele),
    removes Academy-only extras, and places missing MetaTFT roster units into
    matching front/back hexes (preferring vacated slots from swapped-out units).
    """
    known_champs = catalog.entities.get("champions") or {}
    roster_ids = []
    seen_roster = set()
    for u in (details.get("units") or []):
        uid = u.get("id")
        if uid and uid in known_champs and uid not in seen_roster:
            seen_roster.add(uid)
            roster_ids.append(uid)
    if not roster_ids:
        return cells, False

    mech_champs = (load_s19_mechanics() or {}).get("champions") or {}
    roster_trait_counts: dict[str, int] = {}
    for uid in roster_ids:
        for tid in (mech_champs.get(uid) or {}).get("traits") or ():
            roster_trait_counts[tid] = roster_trait_counts.get(tid, 0) + 1

    kept = []
    kept_ids = set()
    occupied = set()
    vacated = []
    for cell in cells:
        cid = cell.get("id")
        row = cell.get("row")
        col = cell.get("column")
        if row is None or col is None:
            idx = cell.get("board_index")
            if type(idx) is int and 0 <= idx < 28:
                row, col = divmod(idx, 7)
            else:
                continue
        if cell.get("is_special"):
            tid = cell.get("trait_id")
            min_t = int(cell.get("min_trait") or 3)
            if tid and roster_trait_counts.get(tid, 0) >= min_t and cid not in kept_ids and (row, col) not in occupied:
                kept.append(cell)
                kept_ids.add(cid)
                occupied.add((row, col))
            else:
                vacated.append((row, col))
            continue
        if cid in seen_roster and cid not in kept_ids:
            kept.append(cell)
            kept_ids.add(cid)
            occupied.add((row, col))
        else:
            vacated.append((row, col))

    missing = [uid for uid in roster_ids if uid not in kept_ids]
    needs_idol = (
        roster_trait_counts.get("DA_DemonVision19", 0) >= 3
        and "SPECIAL:TFT19_Demonvision_InfernalIdol" not in kept_ids
    )
    if not missing and not needs_idol and len(kept) == len(cells):
        return kept, False

    role_by_uid = {}
    items_by_uid = {}
    for role, row in core_gear(details.get("gear") or []):
        uid = (row.get("unit") or {}).get("id")
        if uid:
            role_by_uid[uid] = role
            row_its = row.get("items") or row.get("summary") or []
            items_by_uid[uid] = [it.get("id") for it in row_its[:3] if isinstance(it, dict) and it.get("id")]
    for row in (details.get("gear") or []):
        uid = (row.get("unit") or {}).get("id")
        if uid and uid not in items_by_uid:
            row_its = row.get("items") or row.get("summary") or []
            items_by_uid[uid] = [it.get("id") for it in row_its[:3] if isinstance(it, dict) and it.get("id")]

    emp_coords = _empirical_champion_coords(catalog)

    def preferred_pos(uid):
        role = role_by_uid.get(uid, "")
        if role in ("主坦", "副坦"):
            emp = emp_coords.get(uid)
            return 0, (int(round(emp[1])) if emp else 3), "front"
        emp = emp_coords.get(uid)
        if emp is not None:
            pref_r = max(0, min(3, int(round(emp[0]))))
            pref_c = max(0, min(6, int(round(emp[1]))))
            return pref_r, pref_c, ("front" if emp[0] < 1.75 else "back")
        traits = set((mech_champs.get(uid) or {}).get("traits") or ())
        if traits & _FRONTLINE_TRAITS:
            return 0, 3, "front"
        return 3, 0, "back"

    role_priority = {"主坦": 0, "主C": 1, "副坦": 2, "副C": 3}
    missing.sort(
        key=lambda uid: (
            role_priority.get(role_by_uid.get(uid, ""), 9),
            -(known_champs.get(uid, {}).get("cost") or 0),
            uid,
        )
    )

    vacated_open = [pos for pos in vacated if pos not in occupied]
    placed = list(kept)

    def pick_slot(pref_r, pref_c, line):
        half_rows = (0, 1) if line == "front" else (3, 2)
        same_half_vac = [p for p in vacated_open if p[0] in half_rows and p not in occupied]
        if same_half_vac:
            same_half_vac.sort(key=lambda p: (abs(p[0] - pref_r), abs(p[1] - pref_c)))
            return same_half_vac[0]
        col_order = _FRONT_COL_ORDER if line == "front" else _BACK_COL_ORDER
        row_order = [pref_r] + [r for r in half_rows if r != pref_r]
        for r in row_order:
            open_cols = [c for c in col_order if (r, c) not in occupied]
            if open_cols:
                open_cols.sort(key=lambda c: (abs(c - pref_c), col_order.index(c)))
                return (r, open_cols[0])
        other_rows = [r for r in (1, 2, 0, 3) if r not in row_order]
        for r in other_rows:
            open_cols = [c for c in col_order if (r, c) not in occupied]
            if open_cols:
                open_cols.sort(key=lambda c: (abs(c - pref_c), col_order.index(c)))
                return (r, open_cols[0])
        return None

    for uid in missing:
        pref_r, pref_c, line = preferred_pos(uid)
        slot = pick_slot(pref_r, pref_c, line)
        if slot is None:
            continue
        r, c = slot
        occupied.add(slot)
        if slot in vacated_open:
            vacated_open.remove(slot)
        is_three = uid in target_stars
        placed.append({
            "id": uid,
            "name": catalog.name(uid),
            "board_index": r * 7 + c,
            "row": r,
            "column": c,
            "stars": 3 if is_three else 2,
            "items": items_by_uid.get(uid, []),
            "is_three_star": is_three,
            "cost": known_champs.get(uid, {}).get("cost"),
            "reconciled": True,
        })

    if needs_idol:
        # Place Infernal Idol in an open center/frontline hex when Rock Demon (>=3) is active without an Academy hex.
        idol_slot = next(
            (pos for pos in ((2, 3), (1, 3), (0, 2), (0, 4), (1, 2), (2, 2), (3, 3)) if pos not in occupied),
            None,
        ) or pick_slot(1, 3, "front")
        if idol_slot is not None:
            occupied.add(idol_slot)
            placed.append(_make_special_cell(SPECIAL_BOARD_TOKENS["TFT19_Demonvision_InfernalIdol"], idol_slot[0], idol_slot[1]))

    placed.sort(key=lambda cell: cell.get("board_index", 0))
    return placed, True


def resolve_positioning(details, catalog):
    """Return 4x7 mini positioning board data directly or via closely matching Academy guide."""
    if not details or not catalog:
        return None
    target_stars = {u["id"] for u in (details.get("three_star_targets") or []) if u.get("id")}
    known_champs = catalog.entities.get("champions") or {}

    def enrich(cells):
        enriched = []
        for cell in cells:
            tok = _special_token_for_cell(cell)
            if tok is not None:
                bidx = cell.get("board_index")
                if type(bidx) is int and 0 <= bidx < 28:
                    r, c = divmod(bidx, 7)
                    enriched.append(_make_special_cell(tok, r, c, base=cell))
                continue
            cid = cell.get("id")
            if not cid or cid not in known_champs:
                continue
            is_three = bool(cell.get("stars") == 3 or (cid and cid in target_stars))
            cost = known_champs.get(cid, {}).get("cost") if cid else None
            enriched.append({**cell, "is_three_star": is_three, "cost": cost})
        return enriched

    if details.get("provider") in ("TFT Academy", CUSTOM_PROVIDER):
        board = positioning(catalog, details["id"])
        cells = enrich(board.get("cells") or [])
        if cells:
            label = (
                "自建站位 · 上方朝向敌方（金框 ★★★ 优先追三）"
                if details.get("provider") == CUSTOM_PROVIDER
                else "站位示例 · 上方朝向敌方（金框 ★★★ 优先追三）"
            )
            return {
                "cells": cells,
                "source_label": label,
                "comp_name": details["name"],
            }
        return None
    related = details.get("related_academy")
    if _bridge_matches_comp(details, related, catalog):
        board = positioning(catalog, related["id"])
        cells = enrich(board.get("cells") or [])
        if cells:
            cells, synced = _reconcile_bridged_cells(cells, details, catalog, target_stars)
            source_label = (
                f"参考站位（已按本阵名单同步校准 · 原攻略：{related['name']} · ★★★ 优先追三）"
                if synced
                else f"参考站位（相近攻略：{related['name']} · ★★★ 优先追三）"
            )
            return {
                "cells": cells,
                "source_label": source_label,
                "comp_name": details["name"] if synced else related["name"],
            }
    # Fallback: synthesize a 1-to-1 empirical 4x7 final positioning board so NO comp ever lacks a final board!
    if details.get("units"):
        synth_cells, _ = _reconcile_bridged_cells([], details, catalog, target_stars)
        if synth_cells:
            return {
                "cells": synth_cells,
                "source_label": "参考站位（按本阵名单与常规前后排自动排布 · ★★★ 优先追三）",
                "comp_name": details["name"],
            }
    return None


_EMPIRICAL_ROW_CACHE: dict[tuple, dict[str, float]] = {}
_FRONTLINE_TRAIT_KEYWORDS = frozenset({
    "护卫", "主宰", "舞者", "摇滚恶魔", "五杀乐队", "大触打击乐", "马里亚奇",
})
_AP_ITEM_HINTS = (
    "jeweled", "rabadon", "archangel", "morello", "voidstaff",
    "bluebuff", "nashor", "ionic", "statikk", "adaptive",
)
_AD_ITEM_HINTS = (
    "infinityedge", "deathblade", "lastwhisper", "guinsoo", "runaan",
    "bloodthirster", "sterak", "edgeofnight", "kraken", "redbuff", "giantslayer",
)
_TANK_ITEM_HINTS = (
    "gargoyle", "warmog", "bramble", "dragonclaw", "sunfire", "steadfast",
    "spiritvisage", "redemption", "evenshroud", "crownguard", "protector",
    "ionic", "sterak", "titans",
)


def _empirical_unit_rows(catalog) -> dict[str, float]:
    """Compute empirical average board row (0=front .. 3=back) for each champion from Academy boards."""
    key = (getattr(catalog, "season", None), getattr(catalog, "version", None))
    cached = _EMPIRICAL_ROW_CACHE.get(key)
    if cached is not None:
        return cached
    acc: dict[str, list[int]] = {}
    ac_comps = ((getattr(catalog, "pack", None) or {}).get("academy") or {}).get("comps") or []
    for comp in ac_comps:
        for pu in (comp.get("position_units") or []):
            uid = pu.get("id")
            bidx = pu.get("board_index")
            if uid and isinstance(bidx, int) and 0 <= bidx < 28:
                acc.setdefault(uid, []).append(bidx // 7)
    result = {uid: (sum(rows) / len(rows)) for uid, rows in acc.items() if rows}
    _EMPIRICAL_ROW_CACHE[key] = result
    return result


def _unit_is_frontline(uid: str, row_map: dict[str, float], mech: dict) -> bool:
    if uid in row_map:
        return row_map[uid] < 1.6
    cinfo = (mech.get("champions") or {}).get(uid) or {}
    traits_meta = mech.get("traits") or {}
    tnames = {(traits_meta.get(tid) or {}).get("name", "") for tid in (cinfo.get("traits") or [])}
    return bool(tnames & _FRONTLINE_TRAIT_KEYWORDS)


def _active_trait_labels(unit_ids: list[str], mech: dict) -> list[str]:
    if not unit_ids:
        return []
    try:
        ev = evaluate_board_traits(unit_ids, mechanics=mech)
    except Exception:
        return []
    rows = list(ev.get("non_unique_active") or []) + list(ev.get("unique_active") or [])
    rows.sort(key=lambda r: (-int(r.get("count") or 0), r.get("name") or ""))
    return [f"{r['count']} {r['name']}" for r in rows if r.get("name") and r.get("count")]


def _layout_transition_cells(units: list[dict], catalog, row_map: dict[str, float], mech: dict) -> list[dict]:
    """Place transition units onto a 4x7 hex board, preserving explicit board_index when given."""
    used: set[int] = set()
    cells: list[dict] = []
    unplaced: list[dict] = []

    for u in units:
        uid = u.get("id")
        if not uid or uid not in catalog.entities["champions"]:
            continue
        bidx = u.get("board_index")
        if isinstance(bidx, int) and 0 <= bidx < 28 and bidx not in used:
            used.add(bidx)
            cells.append({
                "id": uid,
                "name": u["name"],
                "cost": u.get("cost", 1),
                "stars": u.get("stars", 1),
                "items": list(u.get("items") or []),
                "board_index": bidx,
                "row": bidx // 7,
                "column": bidx % 7,
            })
        else:
            unplaced.append(u)

    front_slots = [idx for idx in (3, 2, 4, 1, 5, 0, 6, 10, 9, 11) if idx not in used]
    back_slots = [idx for idx in (27, 21, 26, 22, 25, 23, 24, 14, 20, 15, 19) if idx not in used]

    front_units = [u for u in unplaced if _unit_is_frontline(u["id"], row_map, mech)]
    back_units = [u for u in unplaced if not _unit_is_frontline(u["id"], row_map, mech)]
    # Prioritize item holders & higher cost in prime spots (tank center, carry corner)
    front_units.sort(key=lambda u: (-len(u.get("items") or []), -int(u.get("cost", 1))))
    back_units.sort(key=lambda u: (-len(u.get("items") or []), -int(u.get("cost", 1))))

    for u in front_units:
        slot = front_slots.pop(0) if front_slots else (back_slots.pop(0) if back_slots else None)
        if slot is None:
            continue
        used.add(slot)
        cells.append({
            "id": u["id"],
            "name": u["name"],
            "cost": u.get("cost", 1),
            "stars": u.get("stars", 1),
            "items": list(u.get("items") or []),
            "board_index": slot,
            "row": slot // 7,
            "column": slot % 7,
        })
    for u in back_units:
        slot = back_slots.pop(0) if back_slots else (front_slots.pop(0) if front_slots else None)
        if slot is None:
            continue
        used.add(slot)
        cells.append({
            "id": u["id"],
            "name": u["name"],
            "cost": u.get("cost", 1),
            "stars": u.get("stars", 1),
            "items": list(u.get("items") or []),
            "board_index": slot,
            "row": slot // 7,
            "column": slot % 7,
        })
    cells.sort(key=lambda c: c["board_index"])
    return cells


def _extract_primary_carry_and_items(details, catalog):
    role_gear = list(core_gear((details or {}).get("gear") or []))
    carry_id = next((g["unit"]["id"] for r, g in role_gear if r == "主C" and g.get("unit")), None)
    carry_items = next((list(g.get("summary") or []) for r, g in role_gear if r == "主C"), [])
    tank_id = next((g["unit"]["id"] for r, g in role_gear if r == "主坦" and g.get("unit")), None)
    tank_items = next((list(g.get("summary") or []) for r, g in role_gear if r == "主坦"), [])
    if not carry_id:
        carry_id = (details or {}).get("primary")
    carry_name = catalog.name(carry_id) if carry_id else ""
    tank_name = catalog.name(tank_id) if tank_id else ""
    return carry_id, carry_name, carry_items, tank_id, tank_name, tank_items


def _synthesize_early_units(details, catalog, row_map: dict[str, float], mech: dict) -> list[dict]:
    """Synthesize a high-synergy 4-unit Stage 2 opener for comps without an Academy early board."""
    champs_mech = mech.get("champions") or {}
    final_ids = [u["id"] for u in ((details or {}).get("units") or []) if isinstance(u, dict) and u.get("id")]
    if not final_ids:
        final_ids = list(((details or {}).get("reference") or {}).get("units") or [])
    final_set = set(final_ids)

    # Collect target comp's non-unique traits for synergy scoring
    target_traits: dict[str, int] = {}
    traits_meta = mech.get("traits") or {}
    for uid in final_ids:
        for tid in ((champs_mech.get(uid) or {}).get("traits") or []):
            if not (traits_meta.get(tid) or {}).get("is_unique"):
                target_traits[tid] = target_traits.get(tid, 0) + 1

    carry_id, _, carry_items, tank_id, _, tank_items = _extract_primary_carry_and_items(details, catalog)
    carry_is_front = _unit_is_frontline(carry_id, row_map, mech) if carry_id else False
    carry_item_ids = [str(it.get("id") or "").casefold() for it in carry_items]
    ap_hits = sum(1 for s in carry_item_ids if any(k in s for k in _AP_ITEM_HINTS))
    ad_hits = sum(1 for s in carry_item_ids if any(k in s for k in _AD_ITEM_HINTS))
    carry_is_ap = ap_hits > ad_hits

    # Candidate pool: 1-2 cost champions that do NOT require an unlock condition
    pool = []
    for uid, cinfo in champs_mech.items():
        if uid not in catalog.entities["champions"]:
            continue
        cost = int(cinfo.get("cost") or 1)
        if cost > 2 or cinfo.get("unlock"):
            continue
        ctraits = [tid for tid in (cinfo.get("traits") or []) if not (traits_meta.get(tid) or {}).get("is_unique")]
        overlap = sum(target_traits.get(tid, 0) for tid in ctraits)
        in_final = 1 if uid in final_set else 0
        is_front = _unit_is_frontline(uid, row_map, mech)
        # Prefer units actually in the final comp, then high trait overlap
        score = in_final * 10.0 + overlap * 2.2 - (cost - 1) * 0.4
        pool.append((score, in_final, overlap, is_front, cost, uid, ctraits))

    pool.sort(key=lambda x: (-x[0], x[4], x[5]))

    chosen_ids: list[str] = []
    # Seed up to 2 frontline and 2 backline units greedily maximizing active trait count!
    want_front = 3 if carry_is_front else 2
    want_back = 4 - want_front

    def pick_best(need_front: bool):
        best_uid = None
        best_val = -1e9
        for score, in_final, overlap, is_front, cost, uid, _ in pool:
            if uid in chosen_ids or is_front != need_front:
                continue
            cand_ids = chosen_ids + [uid]
            try:
                ev = evaluate_board_traits(cand_ids, mechanics=mech)
                act_cnt = len(ev.get("non_unique_active") or [])
                act_sum = sum(int(r.get("count") or 0) for r in (ev.get("non_unique_active") or []))
            except Exception:
                act_cnt, act_sum = 0, 0
            val = score + act_cnt * 6.5 + act_sum * 1.6
            if val > best_val:
                best_val = val
                best_uid = uid
        return best_uid

    for _ in range(want_front):
        u = pick_best(True)
        if u:
            chosen_ids.append(u)
    for _ in range(want_back):
        u = pick_best(False)
        if u:
            chosen_ids.append(u)
    # Fill to 4 if uneven
    for _, _, _, _, _, uid, _ in pool:
        if len(chosen_ids) >= 4:
            break
        if uid not in chosen_ids:
            chosen_ids.append(uid)

    # Choose transitional item holder from chosen_ids:
    # 1. Carry itself if already in the 4-unit opener
    # 2. Any opener unit matching the carry's AD/AP damage profile (_OPENER_HOLDERS)
    # 3. Same front/back role fallback
    holder_id = None
    if carry_id in chosen_ids:
        holder_id = carry_id
    else:
        pref_set = _OPENER_HOLDERS["ap"][0] if carry_is_ap else _OPENER_HOLDERS["ad"][0]
        wrong_set = _OPENER_HOLDERS["ad"][0] if carry_is_ap else _OPENER_HOLDERS["ap"][0]
        same_role = [uid for uid in chosen_ids if _unit_is_frontline(uid, row_map, mech) == carry_is_front]
        holder_id = (
            next((u for u in same_role if u in pref_set), None)
            or next((u for u in chosen_ids if u in pref_set), None)
            or next((u for u in same_role if u not in wrong_set), None)
            or (same_role[0] if same_role else (chosen_ids[-1] if chosen_ids else None))
        )

    holder_items = [
        {"id": it["id"], "name": catalog.name(it["id"])}
        for it in carry_items[:2] if isinstance(it, dict) and it.get("id")
    ]
    out = []
    for uid in chosen_ids:
        info = catalog.entities["champions"][uid]
        out.append({
            "id": uid,
            "name": info["name"],
            "cost": info.get("cost", 1),
            "stars": 2 if uid == holder_id else 1,
            "items": list(holder_items) if uid == holder_id else [],
            "board_index": None,
        })
    return out


def _build_mid_units(early_units: list[dict], details, catalog, row_map: dict[str, float], mech: dict) -> list[dict]:
    """Build a balanced 6-unit Stage 3 mid-game board that upgrades early fillers into final-comp 1-3 cost cores."""
    champs_mech = mech.get("champions") or {}
    traits_meta = mech.get("traits") or {}
    final_ids = [u["id"] for u in ((details or {}).get("units") or []) if isinstance(u, dict) and u.get("id")]
    if not final_ids:
        final_ids = list(((details or {}).get("reference") or {}).get("units") or [])
    final_set = set(final_ids)
    three_star_set = {
        u["id"] for u in ((details or {}).get("three_star_targets") or [])
        if isinstance(u, dict) and u.get("id")
    }
    role_gear = list(core_gear((details or {}).get("gear") or []))
    carry_id = next((g["unit"]["id"] for r, g in role_gear if r == "主C" and g.get("unit")), None)
    tank_id = next((g["unit"]["id"] for r, g in role_gear if r == "主坦" and g.get("unit")), None)
    core_role_ids = {x for x in (carry_id, tank_id) if x}

    def _cost_of(uid: str) -> int:
        cinfo = champs_mech.get(uid) or {}
        if cinfo.get("cost"):
            return int(cinfo["cost"])
        return int((catalog.entities["champions"].get(uid) or {}).get("cost") or 1)

    def _has_unique_trait(uid: str) -> bool:
        return any(
            (traits_meta.get(tid) or {}).get("is_unique")
            for tid in ((champs_mech.get(uid) or {}).get("traits") or ())
        )

    def _stage3_available(uid: str, pool_set: set[str]) -> bool:
        if uid not in catalog.entities["champions"]:
            return False
        cinfo = champs_mech.get(uid) or {}
        cost = _cost_of(uid)
        ulk = cinfo.get("unlock") or {}
        if cost >= 4 or (ulk.get("level_required") and int(ulk["level_required"]) >= 7):
            return False
        # Respect S19 Stage-2/3 companion unlock dependencies
        if uid == "DA_Tibbers19" and "DA_Annie19" not in pool_set:
            return False
        if uid == "DA_Kobuko19" and "DA_Ziggs19" not in pool_set:
            return False
        return True

    early_clean = [dict(u, items=list(u.get("items") or [])) for u in (early_units or []) if u.get("id")]
    early_by_id = {u["id"]: u for u in early_clean}
    avail_pool = final_set | set(early_by_id)

    # Identify which 1-3 cost final units are ready to field in Stage 3 (Level 6).
    stage3_final_low = [uid for uid in final_ids if _stage3_available(uid, avail_pool)]
    carry_ready_mid = bool(carry_id and carry_id in stage3_final_low)

    mid: list[dict] = []
    chosen: list[str] = []
    displaced_items: list[str] = []

    def _push_unit(uid: str, items=None, stars=1):
        if not uid or uid in chosen or uid not in catalog.entities["champions"] or len(mid) >= 6:
            return
        prev = early_by_id.get(uid)
        info = catalog.entities["champions"][uid]
        chosen.append(uid)
        mid.append({
            "id": uid,
            "name": info["name"],
            "cost": info.get("cost", 1),
            "stars": (prev.get("stars", 1) if prev else stars),
            "items": list(items if items is not None else (prev.get("items") or [] if prev else [])),
            "board_index": None,
        })

    # Step 1: Keep early-board units that belong to the final comp; also keep an item-holding
    #         non-final carry bridge ONLY when the final main carry is 4-5 cost (not yet fielded at Lv6).
    remaining_early_fillers: list[dict] = []
    for eu in early_clean:
        uid = eu["id"]
        if uid in final_set:
            _push_unit(uid)
        elif eu.get("items") and not carry_ready_mid:
            _push_unit(uid)
        else:
            if eu.get("items") and not displaced_items:
                displaced_items = list(eu["items"])
            remaining_early_fillers.append(eu)

    # Step 2: Field final-comp Stage 3 core 1-3 cost units in strict priority order:
    #         (1) Seraphine (must evolve from Stage 3) & 3-star targets & 1-3 cost main carry/tank
    #         (2) Unlock prerequisites (Annie for Tibbers, Ziggs for Kobuko)
    #         (3) Unique-trait 1-3 cost units (Amumu / Malzahar) that get 0 non-unique trait score
    #         (4) All other Stage 3 final-comp 1-3 cost units
    def _mid_final_priority(uid: str):
        is_sera = (uid == SERAPHINE_ID)
        is_star = (uid in three_star_set)
        is_core = (uid in core_role_ids)
        is_prereq = (
            (uid == "DA_Annie19" and "DA_Tibbers19" in stage3_final_low)
            or (uid == "DA_Ziggs19" and "DA_Kobuko19" in stage3_final_low)
        )
        is_uniq = _has_unique_trait(uid)
        return (
            0 if (is_sera or is_star or is_core) else (1 if is_prereq else (2 if is_uniq else 3)),
            0 if is_sera else (1 if is_core else (2 if is_star else 3)),
            -_cost_of(uid),
            final_ids.index(uid) if uid in final_ids else 99,
        )

    for uid in sorted(stage3_final_low, key=_mid_final_priority):
        if len(mid) >= 6:
            break
        if uid in chosen:
            continue
        # Ensure companion unlock prerequisite is already in mid (or pushed before it)
        if uid == "DA_Tibbers19" and "DA_Annie19" not in chosen:
            if "DA_Annie19" in stage3_final_low and len(mid) <= 4:
                _push_unit("DA_Annie19")
            else:
                continue
        if uid == "DA_Kobuko19" and "DA_Ziggs19" not in chosen:
            if "DA_Ziggs19" in stage3_final_low and len(mid) <= 4:
                _push_unit("DA_Ziggs19")
            else:
                continue
        _push_unit(uid)

    # Hand off any displaced early holder items to the fielded 1-3 cost final main carry if empty.
    if displaced_items and carry_id in chosen:
        for row in mid:
            if row["id"] == carry_id and not row["items"]:
                row["items"] = list(displaced_items)
                break

    if len(mid) >= 6:
        return mid[:6]

    # Step 3: For Fast-8/9 comps whose final 1-3 cost core has <6 units, fill remaining slots by
    #         preferring existing Stage 2 early fillers for continuity, then unlocked 2-3 cost synergy bridges.
    candidates = []
    for eu in remaining_early_fillers:
        uid = eu["id"]
        if uid not in chosen and uid in catalog.entities["champions"]:
            candidates.append((9.5, _cost_of(uid), uid))

    for uid in final_ids:
        if uid in chosen or uid not in catalog.entities["champions"]:
            continue
        cinfo = champs_mech.get(uid) or {}
        cost = _cost_of(uid)
        ulk = cinfo.get("unlock") or {}
        if cost == 4 and not ulk:
            candidates.append((3.0, cost, uid))

    target_traits = set()
    for uid in final_ids:
        for tid in ((champs_mech.get(uid) or {}).get("traits") or []):
            if not (traits_meta.get(tid) or {}).get("is_unique"):
                target_traits.add(tid)
    seen_cands = {c[2] for c in candidates}
    for uid, cinfo in champs_mech.items():
        if uid in chosen or uid in final_set or uid in seen_cands or uid not in catalog.entities["champions"]:
            continue
        cost = int(cinfo.get("cost") or 1)
        if cost > 3 or cinfo.get("unlock"):
            continue
        ctraits = set(cinfo.get("traits") or [])
        if ctraits & target_traits:
            candidates.append((4.0, cost, uid))

    while len(mid) < 6 and candidates:
        front_cnt = sum(1 for u in mid if _unit_is_frontline(u["id"], row_map, mech))
        best = None
        best_val = -1e9
        for base_sc, cost, uid in candidates:
            if uid in chosen:
                continue
            cand_ids = chosen + [uid]
            try:
                ev = evaluate_board_traits(cand_ids, mechanics=mech)
                act_cnt = len(ev.get("non_unique_active") or [])
                act_sum = sum(int(r.get("count") or 0) for r in (ev.get("non_unique_active") or []))
            except Exception:
                act_cnt, act_sum = 0, 0
            is_f = _unit_is_frontline(uid, row_map, mech)
            bal_bonus = 2.5 if (front_cnt < 3 and is_f) or (front_cnt >= 4 and not is_f) else 0.0
            val = base_sc + act_cnt * 5.0 + act_sum * 1.4 + bal_bonus - (cost * 0.2)
            if val > best_val:
                best_val = val
                best = uid
        if not best:
            break
        _push_unit(best)
    return mid


def _build_stage_transition_tips(details, early_traits, mid_traits, holder_transfers, unlock_hints):
    pace = str((details or {}).get("pace_badge") or "")
    title = str((details or {}).get("guide_title") or "")
    tempo = f"{pace} {title}"
    is_low_rr = any(k in tempo for k in ("5级", "6级", "1费", "2费", "赌狗"))
    is_mid_rr = any(k in tempo for k in ("7级", "3费"))

    early_tr = "、".join(early_traits[:3]) if early_traits else "强力低费前排+输出"
    mid_tr = "、".join(mid_traits[:3]) if mid_traits else "核心体系羁绊"

    # Stage 2 concise tip
    s2_parts = []
    if is_low_rr and ("5级" in tempo or "1费" in tempo):
        s2_parts.append("2阶段不升人口吃满利息，留低费体系牌与对子")
    else:
        s2_parts.append(f"2-1 升 4 人口优先凑【{early_tr}】稳血过渡")
    if holder_transfers:
        h0 = holder_transfers[0]
        if h0.get("same_unit"):
            s2_parts.append(f"装备直接给 {h0['holder_name']}")
        elif h0.get("target_name"):
            s2_parts.append(f"先由 {h0['holder_name']} 带装打工，后期换给 {h0['target_name']}")
    early_unlocks = [u for u in (unlock_hints or []) if not u.get("level_required")]
    if early_unlocks:
        u0 = early_unlocks[0]
        s2_parts.append(f"留意解锁【{u0['name']}】：{u0['condition']}")

    # Stage 3 concise tip
    s3_parts = []
    if is_low_rr:
        s3_parts.append(f"3-2 拉 6 人口凑【{mid_tr}】，小 D 找全员二星锁血后卡 50 金币慢 D 追三")
    elif is_mid_rr:
        s3_parts.append(f"3-2 升 6 补【{mid_tr}】稳血，3-5/4-1 上 7 级开始慢 D 三费核心")
    else:
        s3_parts.append(f"3-2 升 6 补【{mid_tr}】保血量，尽量不 D 牌攒钱准备 4-1/4-2 拉 8 大 D 成型")

    return "；".join(s2_parts) + "。", "；".join(s3_parts) + "。"


_S19_UNLOCK_CAUTIONS: dict[str, str] = {
    "DA_Mordekaiser19": "解锁前务必留住低费【五杀乐队】打工卡（如纳尔、奥拉夫等）凑足 9 星，切勿提前卖掉！",
    "DA_AkaliKDA19": "解锁前务必留住低费【K/DA】棋子追星凑满 12 星，切勿提前卖掉！",
    "DA_Yasuo19": "7级解锁前保留低费【真实伤害/舞者】二星打工卡凑足 6 星，勿提前卖掉！",
    "DA_Vayne19": "7级解锁前保留低费【摇滚恶魔/花式射手】打工卡凑足 5 星，勿过早卖掉！",
    "DA_Kayle19": "7级解锁前各留 1 张不同【五杀乐队/迅击鼓手】弈子凑齐 4 张，勿提前卖光。",
    "DA_Alune19": "7级解锁前保留不同【心之钢/天才】弈子凑齐 4 张，勿提前卖光。",
    "DA_Zac19": "7级解锁前各留 1 张不同【海之歌/主宰】弈子凑齐 5 张，勿提前卖光。",
    "DA_Taliyah19": "需 1~5 费各留 1 张弈子开战时站进【海之歌】格子，切勿卖光低费卡！",
    "DA_BaronNashor19": "需留齐 5 个男爵乐团成员（或靠最强玛尔扎哈打满 6 万伤害），勿误卖成员。",
    "DA_Seraphine19_Indie": "2-3 选秀前务必主动 D 4 次，错过本阶段后无法补解！",
    "DA_Thresh19": "前中期尽早开出【古典乐】羁绊累计 275 秒沉醉，切勿太晚才挂古典乐。",
    "DA_Wukong19": "解锁完成前务必保持【霞】一直在场，切勿提前换下！",
    "DA_Janna19": "解锁完成前务必保持【霞】一直在场并吃利息，切勿提前换下！",
    "DA_LeeSin19": "解锁完成前务必保持【霞】一直在场，切勿提前换下！",
    "DA_Kobuko19": "解锁前勿卖【吉格斯】，先合成二星并挂 1 件装备触发解锁。",
    "DA_Tibbers19": "解锁前勿卖【安妮】，先合成二星并挂 1 件装备触发解锁。",
    "DA_Aphelios19": "优先追二星【拉露恩】或【永恩】触发解锁，未解前别卖掉。",
    "DA_Alistar19": "7级前留 1 件【锁子甲】临时挂给术师或射手即可解锁。",
    "DA_Pyke19": "7级后刻意卡一波 85+ 金币过回合触发解锁。",
    "DA_Vladimir19": "8级刻意仅放 1 个弈子在前两排过一回合即可解锁。",
    "DA_Smeech19": "9级凑 9 个及以上非单人羁绊，可用工具箱「史密奇求解器」一键配阵。",
    "DA_Akali_TrueDamage19": "前中期尽早开出【真实伤害】累计 320 珠光贵气，注意别先解了 K/DA 阿卡丽。",
    "DA_Gwen19": "前中期尽早开出【离子火花粉丝】累计 250 次应援进度。",
    "DA_Teemo19": "前中期尽早开出【高能流行】累计 900 热度进度。",
    "DA_Rakan19": "8级及以上达成 4 连胜或 3 连败即可解锁。",
    "DA_Sona19": "10级靠【合奏】触发 20 次灵光一闪，前中期先稳血冲高人口。",
}

_S19_KEY_RETENTION_UNLOCKS = frozenset({
    "DA_Mordekaiser19", "DA_AkaliKDA19", "DA_Yasuo19", "DA_Vayne19",
    "DA_Kayle19", "DA_Alune19", "DA_Zac19", "DA_Taliyah19",
    "DA_BaronNashor19", "DA_Seraphine19_Indie", "DA_Thresh19",
    "DA_Wukong19", "DA_Janna19", "DA_LeeSin19", "DA_Smeech19",
})


def _unlocked_unit_ids_from_scan(scan) -> set[str]:
    """Collect champion IDs already proven unlocked in the current match (on board/recap, bench, or seen in shop)."""
    if not isinstance(scan, dict):
        return set()
    out: set[str] = set()
    for uid in (scan.get("unlocked_units") or ()):
        if uid:
            out.add(str(uid))
    for row in (scan.get("recap_units") or ()):
        if isinstance(row, dict) and row.get("id"):
            out.add(str(row["id"]))
    for uid, st in (scan.get("unit_stars") or {}).items():
        if uid and isinstance(st, int) and st >= 1:
            out.add(str(uid))
    for uid in (scan.get("shop_units") or ()):
        if uid:
            out.add(str(uid))
    for uid, cnt in (scan.get("stage1_owned_counts") or {}).items():
        if uid and isinstance(cnt, int) and cnt >= 1:
            out.add(str(uid))
    return out


def build_comp_unlock_hints(units, catalog, *, early_board=None, stage=None, carry_id=None, tank_id=None, unlocked_ids=None) -> list[dict]:
    """Return concise S19 unlock condition & retention reminders for STILL-LOCKED unlockable champions in a comp."""
    if not catalog:
        return []
    mech = load_s19_mechanics()
    champs_mech = mech.get("champions") or {}
    stage_num, round_num = _parse_stage(stage)
    done_set = set(unlocked_ids or ())

    ordered_ids: list[str] = []
    seen: set[str] = set()
    for src in (
        units or [],
        (early_board or {}).get("early_units") or [],
        (early_board or {}).get("mid_units") or [],
    ):
        for item in src:
            uid = item.get("id") if isinstance(item, dict) else item
            if uid and uid not in seen:
                seen.add(uid)
                ordered_ids.append(uid)

    hints: list[dict] = []
    for uid in ordered_ids:
        if uid in done_set:
            continue
        cinfo = champs_mech.get(uid) or {}
        ulk = cinfo.get("unlock")
        if not isinstance(ulk, dict) or not ulk.get("condition"):
            continue
        name = catalog.name(uid)
        cost = int(cinfo.get("cost") or 1)
        lv_req = ulk.get("level_required")
        cond = str(ulk.get("condition") or "").strip().rstrip("。.")
        is_sera = (uid == SERAPHINE_ID)
        is_carry = bool(carry_id and uid == carry_id)
        is_core = bool(is_carry or (tank_id and uid == tank_id))
        caution = _S19_UNLOCK_CAUTIONS.get(uid, "")
        is_key = bool(is_core or cost >= 4 or uid in _S19_KEY_RETENTION_UNLOCKS)
        if is_sera:
            badge = "2-3前解锁"
        elif lv_req:
            badge = f"{lv_req}级解锁"
        else:
            badge = "随时可解"
        urgent = bool(
            (is_sera and stage_num == 2 and (round_num or 1) <= 3)
            or (not lv_req and (is_core or (stage_num in (1, 2) and cost <= 3) or (stage_num in (2, 3, 4) and cost >= 4)))
            or (lv_req and stage_num == 4 and cost >= 4 and int(lv_req) <= 8)
            or (is_core and uid in _S19_KEY_RETENTION_UNLOCKS)
        )
        hints.append({
            "id": uid,
            "name": name,
            "cost": cost,
            "level_required": lv_req,
            "condition": cond,
            "caution": caution,
            "badge": badge,
            "urgent": urgent,
            "is_key": is_key,
            "is_carry": is_carry,
            "is_core": is_core,
            "summary": f"{name}（{badge}）：{cond}",
        })

    hints.sort(key=lambda h: (
        not h["urgent"],
        not h["is_core"],
        not h["is_carry"],
        not h["is_key"],
        0 if h["id"] == SERAPHINE_ID else 1,
        0 if not h["level_required"] else int(h["level_required"]),
        -h["cost"],
        h["name"],
    ))
    return hints


def resolve_early_board(details, catalog):
    """Build Stage 2 (Lv4) & Stage 3 (Lv6) hex transition boards, active traits, transfers & stage tips."""
    if not details or not catalog:
        return None
    mech = load_s19_mechanics()
    row_map = _empirical_unit_rows(catalog)

    ref = details.get("reference") or {}
    source_name = details.get("name", "")
    from_custom = details.get("provider") == CUSTOM_PROVIDER and bool(ref.get("early_units"))
    from_academy = bool(ref.get("early_units")) and not from_custom
    if not ref.get("early_units") and details.get("related_academy"):
        rel = details["related_academy"]
        if _bridge_matches_comp(details, rel, catalog):
            guide = find_comp(catalog, rel.get("id"))
            if guide and guide.get("early_units"):
                ref = guide
                source_name = rel.get("name", source_name)
                from_academy = True

    early_raw = ref.get("early_units") or []
    flex_raw = ref.get("flex_units") or []

    def format_unit(u):
        uid = u.get("id")
        if not uid or uid not in catalog.entities["champions"]:
            return None
        info = catalog.entities["champions"][uid]
        carried = [{"id": iid, "name": catalog.name(iid)} for iid in (u.get("items") or []) if iid]
        bidx = u.get("board_index")
        return {
            "id": uid,
            "name": info["name"],
            "cost": info.get("cost", 1),
            "stars": u.get("stars", 1),
            "items": carried,
            "board_index": bidx if isinstance(bidx, int) and 0 <= bidx < 28 else None,
        }

    early_units = [row for row in (format_unit(u) for u in early_raw) if row]
    flex_units = [row for row in (format_unit(u) for u in flex_raw) if row]
    synthesized = False
    if not early_units:
        early_units = _synthesize_early_units(details, catalog, row_map, mech)
        synthesized = True
    if not early_units and not flex_units:
        return None

    mid_units = _build_mid_units(early_units, details, catalog, row_map, mech)
    early_cells = _layout_transition_cells(early_units, catalog, row_map, mech)
    mid_cells = _layout_transition_cells(mid_units, catalog, row_map, mech)
    early_traits = _active_trait_labels([u["id"] for u in early_units], mech)
    mid_traits = _active_trait_labels([u["id"] for u in mid_units], mech)

    holders = [u for u in early_units if u["items"]]
    carry_id, carry_name, _, tank_id, tank_name, _ = _extract_primary_carry_and_items(details, catalog)
    holder_transfers = []
    for h in holders[:2]:
        h_item_str = " ".join(str(it.get("id") or "").casefold() for it in h["items"])
        is_tank_items = any(k in h_item_str for k in _TANK_ITEM_HINTS) and not any(k in h_item_str for k in _AP_ITEM_HINTS)
        target_id = tank_id if (is_tank_items and tank_id) else carry_id
        target_nm = tank_name if (is_tank_items and tank_name) else carry_name
        same = bool(target_id and h["id"] == target_id)
        if same:
            txt = f"{h['name']} 直接穿过渡装（后期无需换装）"
        elif target_nm:
            txt = f"{h['name']} 带装打工 → 后期换给 {target_nm}"
        else:
            txt = f"{h['name']} 先带过渡装备稳血"
        holder_transfers.append({
            "holder_id": h["id"],
            "holder_name": h["name"],
            "items": list(h["items"]),
            "target_id": target_id,
            "target_name": target_nm,
            "same_unit": same,
            "text": txt,
        })

    unlock_preview = build_comp_unlock_hints(
        details.get("units"), catalog,
        early_board={"early_units": early_units, "mid_units": mid_units},
        carry_id=carry_id,
    )
    stage2_tip, stage3_tip = _build_stage_transition_tips(
        details, early_traits, mid_traits, holder_transfers, unlock_preview
    )

    if from_custom:
        source_label = "自建前期过渡（4级 / 6级）"
    elif from_academy:
        source_label = f"前期过渡与打工（参考 {source_name}）"
    elif synthesized:
        source_label = f"智能前期过渡（同羁绊 4级 / 6级推荐）"
    else:
        source_label = "前期过渡与打工"

    return {
        "source_label": source_label,
        "early_units": early_units,
        "early_cells": early_cells,
        "early_traits": early_traits,
        "mid_units": mid_units,
        "mid_cells": mid_cells,
        "mid_traits": mid_traits,
        "flex_units": flex_units,
        "item_holders": holders,
        "holder_transfers": holder_transfers,
        "stage2_tip": stage2_tip,
        "stage3_tip": stage3_tip,
        "synthesized": synthesized,
    }


def recommended_board_tab(scan, default_early: bool, early_board: dict | None) -> str:
    """Choose the best default board tab ('early' / 'mid' / 'final') for the current stage."""
    if not default_early or not early_board:
        return "final"
    stage_num, _ = _parse_stage((scan or {}).get("stage"))
    level = (scan or {}).get("level")
    if (stage_num == 3 or (isinstance(level, int) and level in (6, 7))) and early_board.get("mid_cells"):
        return "mid"
    return "early"


def early_transition_policy(scan, details, *, units=None, carry_id=None, tank_id=None,
                            early_board=None, pace_badge="", guide_title=""):
    """Dynamically taper early transition/item-holder hints as the target comp comes online.

    Returns (early_shop_ids, default_to_early_tab):
      - Stage 4-1+ or level >= 8 -> always off.
      - 5/6-level low-cost reroll comps -> off by Stage 3-3+ (or earlier once online at Lv6).
      - 7-level 3-cost reroll comps -> off by Stage 3-5+ at Lv7.
      - Any comp with >=4 final units (>=50% roster), both carry & tank owned, or >=3 matched
        active traits in Stage 3 -> considered online -> off.
      - Half-formed Stage 3 boards (2 matched traits or 2 final units) -> keep only key item_holders
        (and off immediately if the real main carry is already on board).
    """
    if not early_board:
        return [], False
    all_early = [u["id"] for u in (early_board.get("early_units") or []) if u.get("id")]
    if not all_early:
        return [], False

    scan = scan or {}
    stage_num, round_num = _parse_stage(scan.get("stage"))
    level = scan.get("level")
    if stage_num is not None and stage_num >= 4:
        return [], False
    if isinstance(level, int) and level >= 8:
        return [], False

    roster_ids = {u["id"] for u in (units or []) if isinstance(u, dict) and u.get("id")}
    board_ids = _infer_board_ids(scan, preferred_ids=roster_ids)
    owned_final = len(board_ids & roster_ids)
    carry_owned = bool(carry_id and carry_id in board_ids)
    tank_owned = bool(tank_id and tank_id in board_ids)
    completion_ratio = owned_final / max(1, min(8, len(roster_ids))) if roster_ids else 0.0

    # Match active traits on the left rail against this comp's target traits
    comp_traits = {str(t).strip().casefold() for t in ((details or {}).get("traits") or []) if t}
    matched_traits = 0
    max_matched_cnt = 0
    for tr in (scan.get("traits") or []):
        if not isinstance(tr, dict) or not tr.get("active", True):
            continue
        tname = str(tr.get("name") or "").strip().casefold()
        if tname and tname in comp_traits:
            matched_traits += 1
            max_matched_cnt = max(max_matched_cnt, int(tr.get("count") or 0))

    # 1. Archetype tempo milestones (e.g. 6-level reroll comes online around 3-2 / 3-3)
    tempo_text = f"{pace_badge} {guide_title}"
    is_low_reroll = any(k in tempo_text for k in ("1费", "2费", "5级", "6级", "低费"))
    is_mid_reroll = any(k in tempo_text for k in ("3费", "7级"))
    if is_low_reroll and stage_num is not None:
        if (stage_num, round_num or 0) >= (3, 3):
            return [], False
        if stage_num == 3 and isinstance(level, int) and level >= 6 and (
            owned_final >= 3 or carry_owned or matched_traits >= 3
        ):
            return [], False
    if is_mid_reroll and stage_num is not None:
        if (stage_num, round_num or 0) >= (3, 5) and isinstance(level, int) and level >= 7:
            return [], False

    # 2. Board completion checks (universal across all archetypes)
    if (owned_final >= 4
            or completion_ratio >= 0.50
            or (carry_owned and tank_owned)
            or (matched_traits >= 3 and (stage_num == 3 or max_matched_cnt >= 4))):
        return [], False

    # 3. Half-formed taper in Stage 3: drop generic early filler, keep only key item holders
    if stage_num == 3 and (owned_final >= 2 or matched_traits >= 2 or carry_owned):
        if carry_owned:
            return [], False
        holder_ids = [u["id"] for u in (early_board.get("item_holders") or []) if u.get("id")]
        return holder_ids, False

    if stage_num == 3:
        mid_ids = [u["id"] for u in (early_board.get("mid_units") or []) if u.get("id")]
        if mid_ids:
            return mid_ids, True
    return all_early, bool(stage_num is not None and stage_num <= 3)


_OPENER_TRUE_DAMAGE_ANCHORS = frozenset({"DA_Senna19", "DA_Ekko19"})
_OPENER_TRUE_DAMAGE_EMBLEM = "DA_TrueDamage19_Emblem"
_OPENER_TRUE_DAMAGE_LOW = frozenset({"DA_Kennen19", "DA_Qiyana19"})
_OPENER_ECONOMY = {
    "DA_Illaoi19": "大触掉钱",
}
_OPENER_FRONTLINE = {
    "DA_Taric19", "DA_Lillia19", "DA_Nasus19", "DA_Gragas19", "DA_Annie19", "DA_Jax19", "DA_Olaf19",
}
# Verified S19 1-cost champion that can reliably solo Stage 1-4 PvE minions naked to make 10g interest.
_OPENER_SOLO_14 = frozenset({"DA_Kennen19"})
_OPENER_HOLDERS = {
    "ad": ({"DA_Ashe19", "DA_Gnar19", "DA_Samira19", "DA_Yunara19", "DA_Renekton19",
            "DA_Ezreal19", "DA_Kayn19"}, "带物装打工"),
    "ap": ({"DA_Ziggs19", "DA_Zoe19", "DA_Karthus19", "DA_Annie19", "DA_Neeko19",
            "DA_Lucian19"}, "带法装打工"),
    "tank": (_OPENER_FRONTLINE, "带肉装前排"),
}
_OPENER_SLAMS = {
    "DA_GuinsoosRageblade": "ad", "DA_InfinityEdge": "ad", "DA_LastWhisper": "ad", "DA_RedBuff": "ad",
    "DA_JeweledGauntlet": "ap", "DA_SpearOfShojin": "ap", "DA_BlueBuff": "ap", "DA_Morellonomicon": "ap",
}


def _opener_item_bias(parts, catalog, slams):
    """Prefer a cluster of matching components, then the best available offensive slam."""
    recipes = (catalog.pack.get("academy") or {}).get("recipes") or catalog.pack.get("recipes", {})
    ad = parts["DA_Component_BFSword"] + parts["DA_Component_RecurveBow"]
    ap = parts["DA_Component_NeedlesslyLargeRod"] + parts["DA_Component_TearOfTheGoddess"]
    tank = parts["DA_Component_ChainVest"] + parts["DA_Component_GiantsBelt"] + parts["DA_Component_NegatronCloak"]

    # Flexible slams are ranked but limited to two items in the active comp pool.
    # Check the other opener recipes too, including recipes needing two of the same part.
    options = {}
    for slam in slams or ():
        iid = slam.get("id")
        if iid in _OPENER_SLAMS:
            options.setdefault(_OPENER_SLAMS[iid], slam.get("name") or catalog.name(iid))
    for iid, kind in _OPENER_SLAMS.items():
        recipe = recipes.get(iid) or ()
        if kind not in options and len(recipe) == 2 and Counter(recipe) <= parts:
            options[kind] = catalog.name(iid)

    if ad >= 2 and ad > ap:
        bias = "ad"
    elif ap >= 2 and ap > ad:
        bias = "ap"
    elif options:
        bias = next(iter(options))
    elif tank >= 2:
        bias = "tank"
    else:
        bias = None
    return bias, options.get(bias)


def build_stage1_opener_guide(scan, catalog, *, top_comps=None, slams=None, prefs=None) -> dict | None:
    """Suggest early purchases and a 2-1 direction while the player is still flexible."""
    cfg = {**DEFAULT_OVERLAY_PREFS, **(prefs or {})}
    if not cfg.get("opener_enabled", True):
        return None
    stage = (scan or {}).get("stage")
    if _parse_stage(stage)[0] != 1:
        return None

    allow_pair = bool(cfg.get("opener_pair", True))
    allow_econ = bool(cfg.get("opener_econ", True))
    allow_holder = bool(cfg.get("opener_holder", True))
    allow_frontline = bool(cfg.get("opener_frontline", True))

    parts = Counter(scan.get("inventory_components") or {})
    bias, slam_name = _opener_item_bias(parts, catalog, slams)
    holders, holder_tag = _OPENER_HOLDERS.get(bias, ((), ""))
    shop = (scan.get("shop_units") or [])[:5]
    counts = Counter(shop)
    board = {unit["id"] for unit in scan.get("recap_units") or () if unit.get("id")}
    bought_counts = {
        uid: int(cnt)
        for uid, cnt in (scan.get("stage1_owned_counts") or {}).items()
        if uid and isinstance(cnt, int) and cnt > 0
    }
    champions = catalog.entities["champions"]
    held_all_items = {
        base_item_id(x) for x in (
            list(scan.get("equipped_items") or ())
            + list(scan.get("bench_equipped_items") or ())
            + list(scan.get("inventory_items") or ())
            + list(scan.get("manual_owned_items") or ())
        ) if x
    }
    has_td_anchor = bool(
        ((board | set(bought_counts) | set(shop)) & _OPENER_TRUE_DAMAGE_ANCHORS)
        or (_OPENER_TRUE_DAMAGE_EMBLEM in held_all_items)
    )
    slots, frontline = [], []
    for idx, uid in enumerate(shop):
        unit = champions.get(uid, {})
        if not uid:
            continue
        cost = unit.get("cost", unit.get("tier"))
        slot = {"slot": idx, "id": uid, "name": catalog.name(uid)}
        if cost == 3:
            if allow_econ and uid in _OPENER_TRUE_DAMAGE_ANCHORS:
                slots.append({**slot, "priority": True, "style": "econ", "tag": "真伤收菜"})
            continue
        if cost not in (1, 2):
            continue
        owned_n = max(bought_counts.get(uid, 0), 1 if uid in board else 0)
        if allow_pair and owned_n < 3 and (counts[uid] >= 2 or owned_n >= 1):
            is_two_star = (owned_n == 2) or (owned_n == 1 and counts[uid] >= 2) or (counts[uid] >= 3)
            slots.append({**slot, "priority": True, "style": "pair", "tag": "★ 合二星" if is_two_star else "★ 对子"})
        elif allow_econ and (uid in _OPENER_ECONOMY or (has_td_anchor and uid in _OPENER_TRUE_DAMAGE_LOW)):
            tag = _OPENER_ECONOMY.get(uid, "真伤收菜")
            slots.append({**slot, "priority": True, "style": "econ", "tag": tag})
        elif allow_holder and uid in holders:
            slots.append({**slot, "priority": False, "style": "holder", "tag": holder_tag})
        elif allow_frontline and (uid in _OPENER_FRONTLINE or uid in _OPENER_SOLO_14):
            is_solo14 = uid in _OPENER_SOLO_14
            frontline.append({
                **slot,
                "priority": False,
                "style": "early",
                "tag": "单刷1-4" if is_solo14 else "优质前排",
                "_solo_prio": 0 if is_solo14 else 1,
            })
    if allow_frontline and len(slots) < 2:
        frontline.sort(key=lambda r: (r.get("_solo_prio", 1), r["slot"]))
        slots.extend(
            {k: v for k, v in r.items() if k != "_solo_prio"}
            for r in frontline[:max(0, 2 - len(slots))]
        )
    # Keep Stage 1 highlights crisp & uncluttered: at most 2 highest-priority shop picks (pairs/2★ > econ > holder > frontline).
    _style_prio = {"pair": 0, "econ": 1, "holder": 2, "early": 3}
    if len(slots) > 2:
        slots.sort(key=lambda row: (_style_prio.get(row.get("style"), 9), row["slot"]))
        # Preserve all copies of a single pair if they happen to share the same champion (e.g. 2x same unit), else cap at 2.
        top2 = slots[:2]
        if top2[0]["style"] == "pair":
            pair_id = top2[0]["id"]
            extras = [r for r in slots[2:] if r["id"] == pair_id and r["style"] == "pair"]
            slots = top2 + extras[:1]
        else:
            slots = top2
    slots.sort(key=lambda row: row["slot"])

    solo_hint = " · 单刷1-4吃利息：凯南" if stage in ("1-1", "1-2", "1-3", "1-4") else ""
    if bias:
        direction, augments = {
            "ad": ("物理攻速", "战力/攻速"),
            "ap": ("法强回蓝", "法强/回蓝"),
            "tank": ("前排防御", "坦度/续航"),
        }[bias]
        craft = f"（可合{slam_name}）" if slam_name else ""
        banner = f"{stage} 开局定调：散件偏{direction}{craft} · 2-1 优先{augments}海克斯"
        names = [c["name"] for c in (top_comps or ())[:2] if c.get("name")]
        if names:
            banner += "，关注 " + " / ".join(names)
        banner += solo_hint
    else:
        hints = []
        if allow_pair:
            hints.append("对子")
        if allow_econ:
            hints.append("真实伤害/大触经济卡")
        if allow_frontline:
            hints.append("优质前排")
        hint_txt = "、".join(hints) if hints else "高价值过渡卡"
        banner = f"{stage} 野怪开局：暂不锁阵 · 优先留{hint_txt}{solo_hint}"

    labels = dict.fromkeys(f"{s['name']}({s['tag'].replace(' ', '')})" for s in slots)
    bought_badges = [
        {"id": uid, "name": catalog.name(uid), "count": cnt}
        for uid, cnt in sorted(bought_counts.items(), key=lambda kv: (-kv[1], catalog.name(kv[0])))
        if uid in champions and champions[uid].get("cost", champions[uid].get("tier")) in (1, 2)
    ]
    return {
        "banner_line": banner,
        "shop_slots": slots,
        "shop_line": "开局留牌：" + " · ".join(labels) if labels else None,
        "bought_badges": bought_badges,
    }


def _confirmed_unit_stars(scan) -> dict[str, int]:
    """Collect effective star level per champion from stabilized unit_stars, recap_units, and manual overrides."""
    stars: dict[str, int] = {}
    for uid, st in ((scan or {}).get("unit_stars") or {}).items():
        if uid and isinstance(st, int) and st >= 1:
            stars[uid] = max(stars.get(uid, 0), st)
    for u in ((scan or {}).get("recap_units") or ()):
        if isinstance(u, dict) and u.get("id") and u.get("stars_known"):
            st = u.get("stars")
            if isinstance(st, int) and st >= 1:
                stars[u["id"]] = max(stars.get(u["id"], 0), st)
    # Explicit manual override (e.g. click portrait to stop highlight at 2★ or force resume at 1★) always wins.
    for uid, st in ((scan or {}).get("manual_unit_stars") or {}).items():
        if uid and isinstance(st, int) and st >= 1:
            stars[uid] = st
    return stars


# Dual-form S19 champions sharing a single shop card (K/DA Akali <-> True Damage Akali).
_SHOP_EQUIV_CHAMPS: dict[str, str] = {
    "DA_AkaliKDA19": "DA_Akali_TrueDamage19",
    "DA_Akali_TrueDamage19": "DA_AkaliKDA19",
}

# Evolved Seraphine traits (Rising Star / Superstar) are not attached to DA_Seraphine19_Indie
# in s19_mechanics.json, yet being active on the left rail guarantees Seraphine is on board.
_UNIQUE_TRAIT_EXTRA_CHAMPS: dict[str, str] = {
    "DA_Seraphine19_RisingStarTrait": "DA_Seraphine19_Indie",
    "DA_Seraphine19_SuperstarTrait": "DA_Seraphine19_Indie",
}


def _infer_board_ids(scan, *, preferred_ids=None) -> set[str]:
    """Collect confirmed on-board champion IDs from combat recap + exact left-rail trait deduction."""
    scan = scan or {}
    recap_ids = {
        u["id"] for u in (scan.get("recap_units") or ())
        if isinstance(u, dict) and u.get("id")
    }
    board_ids = set(recap_ids)
    raw_traits = list(scan.get("traits") or ())
    if raw_traits:
        # 1. Exact constraint backtracking from left-rail trait counts (works even with Damage Recap closed!)
        held_eq = list(scan.get("equipped_items") or ()) + list(scan.get("inventory_items") or ())
        bought_ids = {
            str(uid) for uid, cnt in (scan.get("match_bought_counts") or {}).items()
            if uid and isinstance(cnt, int) and cnt >= 1
        }
        bought_ids.update(
            str(uid) for uid, cnt in (scan.get("stage1_owned_counts") or {}).items()
            if uid and isinstance(cnt, int) and cnt >= 1
        )
        unlocked_ids = set(_unlocked_unit_ids_from_scan(scan))
        solved = infer_board_units_from_traits(
            raw_traits,
            level=scan.get("level"),
            seed_units=recap_ids,
            preferred_units=preferred_ids,
            bought_units=bought_ids,
            unlocked_units=unlocked_ids,
            equipped_items=held_eq,
        )
        solved_inferred = set(solved.get("inferred") or ())
        board_ids.update(solved_inferred)
        # 2. Direct unique-trait lookup backup (includes Seraphine evolved traits even if count OCR missed)
        all_trait_ids = {
            t.get("id") for t in raw_traits
            if isinstance(t, dict) and t.get("id")
        }
        mech_u = load_s19_mechanics()
        traits_u = mech_u.get("traits") or {}
        champs_u = mech_u.get("champions") or {}
        # Filter phantom recap_units (e.g. recording_mode pinned-detail panel portraits scanned on far right)
        # whenever an exact non-overflow trait solution exists and the extra unit has traits absent from the rail!
        if recap_ids and solved.get("mode") in ("exact", "inactive_2of3", "kda_star") and solved_inferred:
            for ruid in list(recap_ids):
                if ruid in solved_inferred:
                    continue
                ct = [t for t in ((champs_u.get(ruid) or {}).get("traits") or ()) if t in traits_u and t != "DA_Collab19"]
                if ct and any(t not in all_trait_ids for t in ct):
                    board_ids.discard(ruid)
        for tid_ex, cid_ex in _UNIQUE_TRAIT_EXTRA_CHAMPS.items():
            if tid_ex in all_trait_ids:
                board_ids.add(cid_ex)
        unique_tids = {t for t in all_trait_ids if (traits_u.get(t) or {}).get("is_unique")}
        if unique_tids:
            for cid_u, cinfo_u in champs_u.items():
                if unique_tids.intersection(cinfo_u.get("traits") or ()):
                    board_ids.add(cid_u)
    for bid in list(board_ids):
        alt_b = _SHOP_EQUIV_CHAMPS.get(bid)
        if alt_b:
            board_ids.add(alt_b)
    return board_ids


def _match_shop_equiv(uid: str, target_set: set[str]) -> str | None:
    if uid in target_set:
        return uid
    alt = _SHOP_EQUIV_CHAMPS.get(uid)
    if alt and alt in target_set:
        return alt
    return None


def _shop_highlight_slots(scan, roster_ids, three_star_ids, catalog, *, early_ids=None, prefs=None):
    cfg = {**DEFAULT_OVERLAY_PREFS, **(prefs or {})}
    allow_priority = bool(cfg.get("shop_hl_priority", True))
    allow_core = bool(cfg.get("shop_hl_core", True))
    allow_early = bool(cfg.get("shop_hl_early", True))
    shop = list((scan or {}).get("shop_units") or [])
    roster_set = set(roster_ids or ())
    star_set = set(three_star_ids or ())
    early_set = set(early_ids or ()) - roster_set
    unit_stars = _confirmed_unit_stars(scan)
    slots = []
    for idx, uid in enumerate(shop[:5]):
        if not uid:
            continue
        alt_uid = _SHOP_EQUIV_CHAMPS.get(uid)
        cur_stars = max(unit_stars.get(uid, 0), unit_stars.get(alt_uid, 0) if alt_uid else 0)
        matched_roster = _match_shop_equiv(uid, roster_set)
        if matched_roster:
            is_prio = matched_roster in star_set or uid in star_set
            if is_prio:
                if not allow_priority or cur_stars >= 3:
                    continue
            else:
                # Core unit that doesn't need 3-star: stop highlighting once already 2-star!
                if not allow_core or cur_stars >= 2:
                    continue
            slots.append({
                "slot": idx,
                "id": matched_roster,
                "name": catalog.name(matched_roster),
                "priority": is_prio,
                "style": "priority" if is_prio else "core",
            })
        elif allow_early:
            matched_early = _match_shop_equiv(uid, early_set)
            if not matched_early or cur_stars >= 2:
                continue
            slots.append({
                "slot": idx,
                "id": matched_early,
                "name": catalog.name(matched_early),
                "priority": False,
                "style": "early",
            })
    return slots


_CORE_IRREPLACEABLE_NOTES = {
    "DA_InfinityEdge": "★ 技能暴击核心（不可轻易平替；仅拿珠光莲花或纯平A主C时可用高攻装替）",
    "DA_JeweledGauntlet": "★ 技能暴击核心（不可轻易平替；仅拿珠光莲花时可用帽子/大天使替）",
    "DA_GuinsoosRageblade": "★ 无限叠攻速引擎（刚需成长位；缺件时仅次选红霸符/海妖过渡）",
    "DA_SpearOfShojin": "★ 普攻回蓝启动核（仅可用蓝霸符/适应性头盔/纳什等同系回蓝装互替）",
    "DA_BlueBuff": "★ 瞬发回蓝启动核（仅可用青龙刀/适应性头盔等同系回蓝装互替）",
    "DA_GargoyleStoneplate": "★ 单顶双抗核心（不可用纯血量装替代；缺件时按对手物/法伤害补反甲或龙牙）",
    "DA_LastWhisper": "★ 物理破甲位（仅队内已有薄暮法袍时可换纯增伤装）",
    "DA_VoidStaff": "★ 魔抗击碎位（仅队内已有离子火花或自带魔抗击碎时可换纯法伤装）",
    "DA_Morellonomicon": "★ 群体法系重伤位（仅可用红霸符/日炎同系重伤替代）",
}

# Strict slot compatibility matrix:
# Maps each core item -> (allowed_strict_subs, allowed_secondary_subs, role_label, secondary_label)
_STRICT_SLOT_RULES = {
    # Unique core anchors (heavily protected against false substitution)
    "DA_InfinityEdge": (
        set(),
        {"DA_HandOfJustice", "DA_StrikersFlail"},
        "技能暴击核",
        "仅珠光莲花/缺拳套次选",
    ),
    "DA_JeweledGauntlet": (
        set(),
        {"DA_HandOfJustice", "DA_StrikersFlail"},
        "技能暴击核",
        "仅珠光莲花/缺拳套次选",
    ),
    "DA_GuinsoosRageblade": (
        {"DA_RedBuff"},
        {"DA_KrakensFury", "DA_NashorsTooth", "DA_RunaansHurricane"},
        "攻速成长核",
        "攻速次选（非无限叠速）",
    ),
    "DA_SpearOfShojin": (
        {"DA_BlueBuff", "DA_AdaptiveHelm", "DA_NashorsTooth"},
        set(),
        "启动回蓝",
        None,
    ),
    "DA_BlueBuff": (
        {"DA_SpearOfShojin", "DA_AdaptiveHelm"},
        {"DA_NashorsTooth"},
        "启动回蓝",
        "回蓝次选",
    ),
    "DA_GargoyleStoneplate": (
        {"DA_BrambleVest", "DA_DragonsClaw", "DA_SteadfastHeart"},
        {"DA_ProtectorsVow"},
        "单抗分替（按对手物/法选）",
        "前排抗性次选",
    ),
    "DA_LastWhisper": (
        {"DA_Evenshroud"},
        {"DA_Deathblade", "DA_GiantSlayer", "DA_StrikersFlail", "DA_InfinityEdge", "DA_KrakensFury"},
        "护甲击碎",
        "队内有破甲时可换输出",
    ),
    "DA_VoidStaff": (
        {"DA_IonicSpark"},
        {"DA_ArchangelsStaff", "DA_RabadonsDeathcap", "DA_GiantSlayer", "DA_StrikersFlail", "DA_Morellonomicon"},
        "魔抗击碎",
        "队内有减魔抗时可换输出",
    ),
    "DA_Morellonomicon": (
        {"DA_RedBuff", "DA_SunfireCape"},
        {"DA_ArchangelsStaff", "DA_RabadonsDeathcap", "DA_GiantSlayer", "DA_HextechGunblade"},
        "重伤灼烧",
        "队内有重伤时可换输出",
    ),
    # Flexible 3rd-slot damage / sustain / frontline slots (natural 1-to-1 substitutes)
    "DA_Deathblade": (
        {"DA_GiantSlayer", "DA_StrikersFlail", "DA_KrakensFury", "DA_RunaansHurricane", "DA_RedBuff"},
        {"DA_GuinsoosRageblade", "DA_HandOfJustice", "DA_Bloodthirster", "DA_EdgeOfNight", "DA_InfinityEdge"},
        "物理面板/增伤",
        "物理输出变阵",
    ),
    "DA_RabadonsDeathcap": (
        {"DA_ArchangelsStaff", "DA_GiantSlayer", "DA_StrikersFlail"},
        {"DA_HextechGunblade", "DA_HandOfJustice", "DA_NashorsTooth", "DA_Morellonomicon"},
        "法术强度/增伤",
        "法系输出变阵",
    ),
    "DA_StrikersFlail": (
        {"DA_GiantSlayer", "DA_Deathblade", "DA_RabadonsDeathcap", "DA_ArchangelsStaff", "DA_HandOfJustice"},
        {"DA_HextechGunblade", "DA_NashorsTooth", "DA_KrakensFury", "DA_Bloodthirster", "DA_EdgeOfNight"},
        "伤害增幅",
        "第3件输出/续航变阵",
    ),
    "DA_GiantSlayer": (
        {"DA_StrikersFlail", "DA_Deathblade", "DA_RabadonsDeathcap", "DA_ArchangelsStaff"},
        {"DA_KrakensFury", "DA_HextechGunblade", "DA_HandOfJustice", "DA_RedBuff"},
        "伤害增幅",
        "第3件输出变阵",
    ),
    "DA_KrakensFury": (
        {"DA_GiantSlayer", "DA_Deathblade", "DA_StrikersFlail", "DA_RedBuff", "DA_RunaansHurricane"},
        {"DA_InfinityEdge", "DA_LastWhisper", "DA_Bloodthirster"},
        "攻速/物理输出",
        "物理输出变阵",
    ),
    "DA_Bloodthirster": (
        {"DA_HandOfJustice", "DA_HextechGunblade"},
        {"DA_EdgeOfNight", "DA_SteraksGage", "DA_Quicksilver"},
        "续航吸血",
        "战士容错变阵",
    ),
    "DA_HandOfJustice": (
        {"DA_Bloodthirster", "DA_HextechGunblade"},
        {"DA_StrikersFlail", "DA_GiantSlayer", "DA_EdgeOfNight"},
        "续航/暴击",
        "输出/容错变阵",
    ),
    "DA_TitansResolve": (
        {"DA_SteraksGage", "DA_EdgeOfNight", "DA_Quicksilver"},
        {"DA_Crownguard", "DA_ProtectorsVow", "DA_Bloodthirster"},
        "战士抗性/容错",
        "战士副装变阵",
    ),
    "DA_SteraksGage": (
        {"DA_TitansResolve", "DA_EdgeOfNight", "DA_Bloodthirster", "DA_WarmogsArmor"},
        {"DA_ProtectorsVow", "DA_SteadfastHeart", "DA_SpiritVisage"},
        "战士血量/容错",
        "前排坦度变阵",
    ),
    "DA_EdgeOfNight": (
        {"DA_Quicksilver", "DA_SteraksGage", "DA_Bloodthirster", "DA_HandOfJustice"},
        {"DA_TitansResolve", "DA_Deathblade", "DA_GiantSlayer"},
        "保命容错",
        "战士变阵",
    ),
    "DA_SpiritVisage": (
        {"DA_WarmogsArmor", "DA_SteadfastHeart"},
        {"DA_SunfireCape", "DA_Crownguard", "DA_ProtectorsVow", "DA_DragonsClaw"},
        "前排血量/续航",
        "前排坦度变阵",
    ),
    "DA_WarmogsArmor": (
        {"DA_SpiritVisage", "DA_SteadfastHeart", "DA_SunfireCape"},
        {"DA_Crownguard", "DA_ProtectorsVow", "DA_BrambleVest", "DA_DragonsClaw"},
        "前排血量",
        "前排坦度变阵",
    ),
    "DA_Crownguard": (
        {"DA_ProtectorsVow", "DA_WarmogsArmor", "DA_SpiritVisage", "DA_SunfireCape"},
        {"DA_SteadfastHeart", "DA_IonicSpark", "DA_BrambleVest", "DA_DragonsClaw"},
        "前排护盾/血量",
        "前排坦度变阵",
    ),
    "DA_ProtectorsVow": (
        {"DA_Crownguard", "DA_SteadfastHeart", "DA_SpiritVisage"},
        {"DA_WarmogsArmor", "DA_SunfireCape", "DA_BrambleVest", "DA_DragonsClaw"},
        "前排启动/护盾",
        "前排坦度变阵",
    ),
    "DA_SunfireCape": (
        {"DA_Morellonomicon", "DA_RedBuff", "DA_WarmogsArmor", "DA_SpiritVisage"},
        {"DA_BrambleVest", "DA_Crownguard", "DA_SteadfastHeart"},
        "前排重伤/血量",
        "前排坦度变阵",
    ),
}
_TEAM_UTILITY_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"DA_LastWhisper", "DA_Evenshroud"}),
    frozenset({"DA_VoidStaff", "DA_IonicSpark", "DA_Artifact_BlightingJewel", "DA_Artifact_StatikkShiv"}),
    frozenset({"DA_Morellonomicon", "DA_RedBuff", "DA_SunfireCape"}),
)
_PROTECTED_CORE_IDS = {
    "DA_InfinityEdge", "DA_JeweledGauntlet", "DA_GuinsoosRageblade",
    "DA_SpearOfShojin", "DA_BlueBuff", "DA_GargoyleStoneplate",
}


def item_irreplaceable_note(item_id):
    return _CORE_IRREPLACEABLE_NOTES.get(base_item_id(item_id or ""))


def _item_part_names(it):
    if isinstance(it.get("components"), list) and it["components"]:
        return {p.get("name") for p in it["components"] if isinstance(p, dict) and p.get("name")}
    recipe = str(it.get("recipe") or "")
    if "+" in recipe:
        return {tok.strip() for tok in recipe.split("+") if tok.strip()}
    return set()


def _match_replaced_primary(alt_item, primary_items, covered_slots):
    """Pick the functionally valid core slot that `alt_item` replaces, protecting unique-mechanic anchors."""
    if not primary_items:
        return None, None, None, False
    alt_id = base_item_id(alt_item.get("id") or "")
    if alt_id == "DA_ThiefsGloves":
        return None, None, "散件紧缺时整件偷盗", False
    alt_parts = _item_part_names(alt_item)

    best_idx = None
    best_score = -1.0
    best_label = None
    best_degraded = False

    for idx, p_it in enumerate(primary_items[:3]):
        p_id = base_item_id(p_it.get("id") or "")
        rule = _STRICT_SLOT_RULES.get(p_id)
        if not rule:
            continue
        strict_subs, sec_subs, strict_lbl, sec_lbl = rule
        is_protected = p_id in _PROTECTED_CORE_IDS
        score = None
        label = None
        degraded = False

        if alt_id in strict_subs:
            score = 8.0
            label = strict_lbl
        elif alt_id in sec_subs:
            # Strongly prefer substituting a non-protected 3rd slot over touching a protected core anchor
            score = 2.2 if is_protected else 5.0
            label = sec_lbl or strict_lbl
            degraded = is_protected
        else:
            continue

        # Shared component tie-breaker
        shared_parts = len(alt_parts & _item_part_names(p_it))
        score += 0.6 * shared_parts
        if idx not in covered_slots and not degraded:
            score += 0.5
        if score > best_score:
            best_score = score
            best_idx = idx
            best_label = label
            best_degraded = degraded

    if best_idx is None:
        return None, None, None, False
    target = primary_items[best_idx]
    return target.get("id"), target.get("name", ""), best_label, best_degraded


def gear_alternatives(group, primary_items, limit=3):
    """Extract top high-winrate alternative items paired strictly with functionally compatible core slots."""
    primaries = [it for it in (primary_items or ()) if it.get("id")][:3]
    primary_ids = {it["id"] for it in primaries}
    alts = []
    seen = set(primary_ids)
    covered_slots = set()
    for it in (group.get("choices") or ()):
        iid = it.get("id")
        if not iid or iid in seen or "Component_" in iid:
            continue
        seen.add(iid)
        rep_id, rep_name, role_hint, degraded = _match_replaced_primary(it, primaries, covered_slots)
        # Never force a bogus substitution pair onto an irreplaceable item when no valid slot matches
        if not rep_id:
            continue
        recipe = " + ".join(part["name"] for part in (it.get("components") or []))
        for idx, p_it in enumerate(primaries):
            if p_it.get("id") == rep_id:
                covered_slots.add(idx)
                break
        alts.append({
            "id": iid,
            "name": it.get("name", ""),
            "recipe": recipe,
            "replaces_id": rep_id,
            "replaces_name": rep_name,
            "role_hint": role_hint,
            "degraded": degraded,
        })
        if len(alts) >= limit:
            break
    return alts


# Emblems whose trait mechanic directly multiplies a non-trait Main Carry's stats/DPS
# (e.g. K/DA doubles spotlight hex HP/AD/AP on K/DA Seraphine; Pentakill/True Damage directly amp carry output).
_CARRY_PREFERRED_EMBLEMS = frozenset({"DA_KDA19", "DA_Pentakill19", "DA_TrueDamage19"})


def build_late_cap_and_emblem_hint(details, units, early_board, carry_id, tank_id, catalog):
    """Build concise Level-9/10 cap-out unit picks and emblem holder advice."""
    unit_ids = [u["id"] for u in (units or ()) if isinstance(u, dict) and u.get("id")]
    unit_set = set(unit_ids)
    # Baron Nashor occupies 2 board slots in S19.
    board_pop = len(unit_ids) + (1 if "DA_BaronNashor19" in unit_set else 0)

    if board_pop >= 10:
        cap_line = "大成上限：阵容已占满 10 人口，优先追二星五费或三星四费"
    else:
        cap_prefix = "10人口补强" if board_pop == 9 else ("8/9人口补强" if board_pop <= 7 else "9人口补强")
        # 1. Level 8/9/10 flex cap units (Academy high-cost flex_units first, else S19 5-cost exact breakpoint fillers)
        flex_names = []
        for fu in ((early_board or {}).get("flex_units") or ()):
            uid = fu.get("id")
            if uid and uid not in unit_set:
                cost = (catalog.entities.get("champions") or {}).get(uid, {}).get("cost") or 0
                if cost >= 4:
                    flex_names.append(fu["name"])
        if not flex_names and unit_ids:
            try:
                mech = load_s19_mechanics()
                champs = mech.get("champions") or {}
                ev = evaluate_board_traits(unit_ids, mechanics=mech)
                counts = ev.get("counts") or {}
                traits_meta = mech.get("traits") or {}
                near_bp = set()
                for tid, cnt in counts.items():
                    meta = traits_meta.get(tid) or {}
                    if meta.get("is_unique"):
                        continue
                    bps = meta.get("breakpoints") or []
                    for bp in bps:
                        if bp == cnt + 1:
                            near_bp.add(tid)
                            break
                scored = []
                for cid, info in champs.items():
                    if cid in unit_set or info.get("cost", 0) < 5 or info.get("unlock"):
                        continue
                    ctraits = [t for t in (info.get("traits") or []) if not (traits_meta.get(t) or {}).get("is_unique")]
                    bp_hits = sum(1 for t in ctraits if t in near_bp)
                    # Only recommend a specific 5-cost fallback when it genuinely activates a new trait breakpoint.
                    if bp_hits >= 1:
                        active_hits = sum(1 for t in ctraits if counts.get(t, 0) > 0)
                        scored.append((bp_hits * 3 + active_hits, info.get("cost", 5), info.get("name") or catalog.name(cid)))
                scored.sort(key=lambda row: (-row[0], -row[1], row[2]))
                flex_names = [row[2] for row in scored[:2]]
            except Exception:
                pass
        comp_nm = str((details or {}).get("name") or "")
        malz_is_core = (carry_id == "DA_Malzahar19") or ("玛尔扎哈" in comp_nm) or ("男爵" in comp_nm)
        if "DA_Malzahar19" in unit_set and "DA_BaronNashor19" not in unit_set and malz_is_core:
            baron_hint = (
                "纳什男爵（玛尔扎哈打满6万伤解锁·占2人口）"
                if board_pop <= 7
                else "纳什男爵（玛尔扎哈打满6万伤解锁·占2人口需腾1格或升10）"
            )
            flex_names = [baron_hint] + [n for n in flex_names if "纳什男爵" not in n]
        cap_line = (
            f"{cap_prefix}：优先挂 " + " / ".join(flex_names[:3])
            if flex_names
            else (
                "10人口补强：优先外挂强势二星五费单卡，或按已有转职补高阶羁绊"
                if board_pop == 9
                else f"{cap_prefix}：优先外挂高费控制或单挂强势 5 费补上限"
            )
        )

    # 2. Emblem advice (explicit conditional emblem first, else top synergy trait + valid non-trait holder)
    emblem_names = []
    for g in ((details or {}).get("gear") or ()):
        for it in (g.get("conditional") or ()):
            nm = it.get("name", "")
            if ("纹章" in nm or "转职" in nm) and nm not in emblem_names:
                emblem_names.append(nm)
    top_traits = [t for t in ((details or {}).get("traits") or [])[:2] if t]
    comp_title = str((details or {}).get("name") or "")
    primary_emb_tid = None
    try:
        mech_e = load_s19_mechanics()
        champs_e = mech_e.get("champions") or {}
        traits_e = mech_e.get("traits") or {}
        tname_to_id = {str(v.get("name") or ""): k for k, v in traits_e.items() if v.get("name")}
        # Always include a carry-preferred headline vertical emblem (e.g. K/DA Emblem for K/DA Seraphine)
        # even when live MetaTFT conditional items fluctuate and only list a secondary tank emblem.
        headline_tid = next(
            (
                tid for tname, tid in tname_to_id.items()
                if tid in _CARRY_PREFERRED_EMBLEMS and tname
                and (tname in comp_title or (top_traits and tname == top_traits[0]))
            ),
            None,
        )
        if headline_tid and carry_id and headline_tid not in set((champs_e.get(carry_id) or {}).get("traits") or ()):
            hl_name = f"{(traits_e.get(headline_tid) or {}).get('name', '')}纹章"
            if hl_name != "纹章" and hl_name not in emblem_names:
                emblem_names.insert(0, hl_name)
        if emblem_names:
            def _strip_emb_suffix(nm):
                s = str(nm or "").strip()
                for suf in ("纹章", "转职"):
                    if s.endswith(suf):
                        s = s[:-len(suf)].strip()
                return s

            orig_idx = {nm: i for i, nm in enumerate(emblem_names)}

            def _emb_sort_key(nm):
                raw_t = _strip_emb_suffix(nm)
                tid = tname_to_id.get(raw_t)
                in_title = 1 if (raw_t and raw_t in comp_title) else 0
                is_top0 = 1 if (top_traits and raw_t == top_traits[0]) else 0
                is_carry_pref = 1 if (tid in _CARRY_PREFERRED_EMBLEMS) else 0
                return (-in_title, -is_top0, -is_carry_pref, orig_idx.get(nm, 99))
            emblem_names.sort(key=_emb_sort_key)
            primary_emb_tid = tname_to_id.get(_strip_emb_suffix(emblem_names[0]))
        if not primary_emb_tid and top_traits:
            primary_emb_tid = tname_to_id.get(top_traits[0])
    except Exception:
        champs_e = {}

    def _has_primary_trait(uid):
        if not primary_emb_tid or not uid:
            return False
        return primary_emb_tid in set((champs_e.get(uid) or {}).get("traits") or ())

    holder_cand = None
    if primary_emb_tid in _CARRY_PREFERRED_EMBLEMS and carry_id and not _has_primary_trait(carry_id):
        holder_cand = next((u["name"] for u in (units or ()) if u.get("id") == carry_id), None) or catalog.name(carry_id)
    if not holder_cand:
        holder_cand = next(
            (
                u["name"] for u in (units or ())
                if u.get("id") not in (carry_id, tank_id)
                and not _has_primary_trait(u.get("id"))
                and (u.get("cost") or 0) >= 2
            ),
            None,
        ) or next(
            (u["name"] for u in (units or ()) if u.get("id") != carry_id and not _has_primary_trait(u.get("id"))),
            None,
        ) or next(
            (u["name"] for u in (units or ()) if u.get("id") not in (carry_id, tank_id) and (u.get("cost") or 0) >= 2),
            None,
        ) or next((u["name"] for u in (units or ()) if u.get("id") != carry_id), None)

    if emblem_names:
        emb_str = " / ".join(emblem_names[:2])
        if holder_cand:
            emblem_line = f"转职去向：拿到 {emb_str} 优先给【{holder_cand}】或外挂五费开高阶羁绊"
        else:
            emblem_line = f"转职去向：拿到 {emb_str} 优先给非主C挂件开高阶羁绊"
    else:
        trait_hint = f"（{' / '.join(top_traits)}转最优）" if top_traits else ""
        if holder_cand:
            emblem_line = f"转职去向：有对应纹章{trait_hint}优先给【{holder_cand}】或高费五费，腾出低费挂件位"
        else:
            emblem_line = f"转职去向：有对应纹章{trait_hint}优先给副坦/工具人开高羁绊"
    # 3. Overflow / redundant low-cost slot check (e.g. 6 Ocean Song w/ 1-cost Zoe, or 8 K/DA w/ 1-cost Neeko)
    flex_swap_line = None
    if unit_ids:
        try:
            mech_r = load_s19_mechanics()
            champs_r = mech_r.get("champions") or {}
            traits_r = mech_r.get("traits") or {}

            def _active_bp_map(uids):
                ev_r = evaluate_board_traits(uids, mechanics=mech_r)
                out_bp = {}
                for row in (ev_r.get("non_unique_active") or ()):
                    tid = row["id"]
                    bps = (traits_r.get(tid) or {}).get("breakpoints") or []
                    out_bp[tid] = max([b for b in bps if b <= row["count"]], default=0)
                for row in (ev_r.get("unique_active") or ()):
                    out_bp[row["id"]] = 1
                return out_bp, ev_r

            base_bp, base_ev = _active_bp_map(unit_ids)
            protected = {x for x in (carry_id, tank_id) if x}
            protected.update(u["id"] for u in ((details or {}).get("three_star_targets") or ()) if isinstance(u, dict) and u.get("id"))
            overflow_hits = []
            for u in (units or ()):
                if not isinstance(u, dict) or not u.get("id"):
                    continue
                uid = u["id"]
                cost = int(u.get("cost") or (champs_r.get(uid) or {}).get("cost") or 0)
                if uid in protected or cost >= 4:
                    continue
                rem_bp, _ = _active_bp_map([x for x in unit_ids if x != uid])
                if rem_bp != base_bp:
                    continue
                # Find the main active trait that is over its current breakpoint
                utraits = [t for t in ((champs_r.get(uid) or {}).get("traits") or ()) if not (traits_r.get(t) or {}).get("is_unique")]
                best_over = None
                for tid in utraits:
                    cnt = int((base_ev.get("counts") or {}).get(tid, 0))
                    bps = (traits_r.get(tid) or {}).get("breakpoints") or []
                    cur_bp = max([b for b in bps if b <= cnt], default=0)
                    nxt_bp = next((b for b in bps if b > cnt), None)
                    if cur_bp > 0 and cnt > cur_bp:
                        best_over = (tid, (traits_r.get(tid) or {}).get("name", tid), cnt, cur_bp, nxt_bp)
                        break
                if best_over:
                    overflow_hits.append((cost, u.get("name") or catalog.name(uid), best_over))
            if overflow_hits:
                overflow_hits.sort(key=lambda r: (r[0], r[1]))
                _, first_nm, (o_tid, o_tname, o_cnt, o_cur, o_nxt) = overflow_hits[0]
                same_trait_nms = [r[1] for r in overflow_hits if r[2][0] == o_tid][:2]
                nm_str = " / ".join(same_trait_nms)
                bp_desc = f"{o_cur}/{o_nxt}" if o_nxt else str(o_cur)
                if o_tid == "DA_OceanSong19" and o_cnt == 6:
                    flex_swap_line = (
                        f"可换挂件位：当前名单为 6 海之歌（断点 {bp_desc}），【{nm_str}】未触发新羁绊 → "
                        "没来塔莉垭前先挂着凑 5 海之歌，塔莉垭来了且无转职时 8/9 级可下掉换强力五费（有海之歌转再留冲 7）"
                    )
                elif o_tid == "DA_KDA19" and o_cnt >= 8:
                    flex_swap_line = (
                        f"可换挂件位：当前名单为 {o_cnt} K/DA（断点 {bp_desc}），【{nm_str}】未触发新羁绊 → "
                        "凑星级解锁阿卡丽后可直接下 1 张低费 K/DA 换强势高费单卡（有转职追 10 K/DA 除外）"
                    )
                elif o_tid in ("DA_KDA19", "DA_Pentakill19") and o_cnt == 6:
                    flex_swap_line = (
                        f"可换挂件位：当前名单为 6 {o_tname}（断点 {bp_desc}），【{nm_str}】未触发新羁绊 → "
                        f"前中期用于凑星级解锁高费，大成后若无{o_tname}转职（冲 7），可下掉换强力五费或补新羁绊"
                    )
                else:
                    flex_swap_line = (
                        f"可换挂件位：当前名单为 {o_cnt} {o_tname}（断点 {bp_desc}），【{nm_str}】未触发新羁绊 → "
                        f"无对应转职时可下掉换强势高费单卡或补羁绊"
                    )
        except Exception:
            pass

    return {"cap_line": cap_line, "emblem_line": emblem_line, "flex_swap_line": flex_swap_line}


def _build_comp_detail(comp_id, details, entry, cand, scan, catalog, source, is_target, slams=None, *, owned_augments=None):
    units = list((details or entry or {}).get("units") or [])
    three_star_ids = [u["id"] for u in ((details or entry or {}).get("three_star_targets") or [])]
    gear_raw = (details or entry or {}).get("gear") or []
    role_gear = list(core_gear(gear_raw))
    extra_gear = secondary_gear(gear_raw)

    provider = (details or entry or {}).get("provider", "MetaTFT")
    stats = (details or entry or {}).get("stats") or {}
    if provider == CUSTOM_PROVIDER:
        metrics_line = "自定义阵容 · 手动编辑站位 / 配装 / 运营笔记"
        sub_bottom = "我的阵容"
    elif provider == "TFT Academy":
        tier = (details or entry or {}).get("tier") or "?"
        diff = str((details or entry or {}).get("difficulty") or "")
        diff = {"EASY": "简单", "MEDIUM": "中等", "HARD": "困难"}.get(diff.upper(), diff)
        metrics_line = f"TFT Academy 专家评级 {tier}级" + (f" · 难度 {diff}" if diff else "")
        sub_bottom = f"专家 {tier}级"
    else:
        win = f"{stats['win']:.1%}" if type(stats.get("win")) in (int, float) else "—"
        top4 = f"{stats['top4']:.1%}" if type(stats.get("top4")) in (int, float) else "—"
        avg = f"{stats['avg']:.2f}" if type(stats.get("avg")) in (int, float) else "—"
        cnt = f"{stats['count']:,}" if type(stats.get("count")) in (int, float) else "—"
        metrics_line = f"吃鸡 {win} · 前四 {top4} · 均名 {avg} · 样本 {cnt}"
        sub_bottom = f"吃鸡 {win} · 前四 {top4}"

    lotus_active = has_jeweled_lotus(owned_augments, scan)
    gear_hints = craftable_and_carousel(scan, details, catalog, owned_augments=owned_augments)
    owned_pool = Counter(gear_hints.get("held_finished_counts") or {})
    hand_authored = provider in ("TFT Academy", CUSTOM_PROVIDER)
    builds = {b["unit"]["id"]: b["items"] for b in (details.get("source_builds") or [])} if details and hand_authored else {}
    popup_gear = []
    carry_id = None
    tank_id = None
    for role, group in role_gear:
        unit_obj = group.get("unit") or {}
        if role == "主C" and not carry_id:
            carry_id = unit_obj.get("id")
        elif role == "主坦" and not tank_id:
            tank_id = unit_obj.get("id")
        item_list = builds.get(unit_obj.get("id"), group.get("summary") or [])
        formatted_items = []
        for it in item_list[:3]:
            recipe = " + ".join(part["name"] for part in (it.get("components") or []))
            iid = it.get("id")
            biid = base_item_id(iid) if iid else None
            is_owned_it = bool(biid and owned_pool.get(biid, 0) > 0)
            if is_owned_it:
                owned_pool[biid] -= 1
            c_note = item_irreplaceable_note(iid)
            if lotus_active and biid in _SPELL_CRIT_CORE_ITEMS:
                c_note = "✦ 已有珠光莲花：技能已可暴击，无需再合此装（已自动改推纯面板替代装）"
            formatted_items.append({
                "id": iid,
                "name": it.get("name", ""),
                "recipe": recipe,
                "core_note": c_note,
                "owned": is_owned_it,
            })
        alts = gear_alternatives(group, formatted_items, limit=3)
        popup_gear.append({
            "role": role,
            "unit_id": unit_obj.get("id"),
            "unit_name": unit_obj.get("name", ""),
            "items": formatted_items,
            "alternatives": alts,
        })
    overflow_gear = []
    for role, group in extra_gear[:2]:
        unit_obj = group.get("unit") or {}
        item_list = builds.get(unit_obj.get("id"), group.get("summary") or [])
        formatted_items = []
        for it in item_list[:3]:
            recipe = " + ".join(part["name"] for part in (it.get("components") or []))
            formatted_items.append({
                "id": it.get("id"),
                "name": it.get("name", ""),
                "recipe": recipe,
                "core_note": item_irreplaceable_note(it.get("id")),
            })
        if formatted_items:
            overflow_gear.append({"role": role, "unit_id": unit_obj.get("id"), "unit_name": unit_obj.get("name", ""), "items": formatted_items})
    tactical_tips = build_comp_tactical_tips(
        [u["id"] for u in units if u.get("id")],
        primary_id=carry_id or (details or entry or {}).get("primary"),
        tank_id=tank_id,
        max_tips=3,
    )

    guide_summary = None
    if details:
        first_tip = details["tips"][0]["tip"] if details.get("tips") else details.get("guide", "")
        if first_tip:
            clean = first_tip.strip().replace("\n", " ")
            guide_summary = f"{details.get('guide_title', '玩法')}：{clean[:72]}" + ("…" if len(clean) > 72 else "")

    mini_board = resolve_positioning(details, catalog)
    early_board = resolve_early_board(details, catalog)
    pace_badge = (details or entry or {}).get("pace_badge", "")
    guide_title = (details or {}).get("guide_title", "")
    eff_carry_id = carry_id or (details or entry or {}).get("primary")
    late_cap = build_late_cap_and_emblem_hint(
        details, units, early_board,
        eff_carry_id,
        tank_id, catalog,
    )
    early_shop_ids, default_early = early_transition_policy(
        scan, details or entry,
        units=units, carry_id=eff_carry_id, tank_id=tank_id,
        early_board=early_board, pace_badge=pace_badge, guide_title=guide_title,
    )
    default_board_tab = recommended_board_tab(scan, default_early, early_board)
    unlocked_now = _unlocked_unit_ids_from_scan(scan)
    eff_tank_id = next((g["unit"]["id"] for r, g in role_gear if r == "主坦" and g.get("unit")), None)
    unlock_hints = build_comp_unlock_hints(
        units, catalog, early_board=early_board, stage=(scan or {}).get("stage"),
        carry_id=eff_carry_id, tank_id=eff_tank_id, unlocked_ids=unlocked_now,
    )
    team_code = encode_team_code(units, catalog.season, catalog=catalog) if units else None

    special = (details or entry or {}).get("special_condition")
    missing_names = [catalog.name(u) for u in ((cand or {}).get("missing_units") or [])]
    reasons = list((cand or {}).get("reasons") or [])
    tempo_plan = build_comp_tempo_plan(
        pace_badge,
        guide_title,
        units=units,
        three_star_ids=three_star_ids,
        catalog=catalog,
        stage=(scan or {}).get("stage"),
    )
    custom_tempo = str(((details or {}).get("reference") or {}).get("tempo_note") or "").strip()
    if provider == CUSTOM_PROVIDER and custom_tempo:
        tempo_plan["compact"] = custom_tempo
        tempo_plan["level_line"] = custom_tempo
    pacing = pacing_advice(
        (scan or {}).get("stage"), (scan or {}).get("level"), (scan or {}).get("gold"),
        pace_badge, guide_title, units=units, hp=(scan or {}).get("hp"),
    )

    detail = {
        "kind": "comp",
        "comp_id": comp_id,
        "is_target": is_target,
        "key": ("comp", comp_id, (cand or {}).get("fit_pct"), source, is_target, default_board_tab,
                (scan or {}).get("stage"),
                tuple(reasons), tuple(c["id"] for c in gear_hints["craftable_now"]),
                tuple(c["id"] for c in gear_hints["carousel_components"]),
                tuple(sorted((gear_hints.get("held_finished_counts") or {}).items())),
                gear_hints.get("reforge_line"),
                tuple(s["id"] for s in (slams or []))),
        "name": (details or entry or cand or {}).get("name", ""),
        "pace_badge": pace_badge,
        "metrics_line": metrics_line,
        "special_condition": special,
        "units": units,
        "three_star_ids": three_star_ids,
        "gear": popup_gear,
        "overflow_gear": overflow_gear,
        "tactical_tips": tactical_tips,
        "unlock_hints": unlock_hints,
        "tempo_plan": tempo_plan,
        "late_cap": late_cap,
        "reasons": reasons,
        "missing_names": missing_names,
        "guide_summary": guide_summary,
        "pacing_hint": pacing,
        "craftable_now": gear_hints["craftable_now"],
        "carousel_components": gear_hints["carousel_components"],
        "carousel_mode": gear_hints.get("carousel_mode", "components"),
        "carousel_label": gear_hints.get("carousel_label", "选秀抢"),
        "reforge_line": gear_hints.get("reforge_line"),
        "flexible_slams": list(slams or []),
        "mini_board": mini_board,
        "early_board": early_board,
        "early_shop_ids": early_shop_ids,
        "default_board_tab": default_board_tab,
        "team_code": team_code,
    }
    return detail, role_gear, units, three_star_ids, sub_bottom, gear_hints, pacing


def _library_for_target(catalog, target_id, preferred_source):
    comp = find_comp(catalog, target_id)
    if not comp:
        return None, None
    if comp.get("provider") == CUSTOM_PROVIDER or str(target_id).startswith("custom:"):
        source = "custom"
    else:
        source = "academy" if comp.get("provider") == "TFT Academy" else "metatft"
    try:
        lib = CompLibrary(catalog, source)
        if str(target_id) in lib.comps:
            return lib, source
    except Exception:
        pass
    try:
        lib = CompLibrary(catalog, preferred_source)
        if str(target_id) in lib.comps:
            return lib, preferred_source
    except Exception:
        pass
    return None, None


def build_held_emblem_advice(held_emblems, details, scan, catalog, *, candidates=None, is_late_formed=False):
    """Build concrete, actionable held-emblem placement, breakpoint-push & drop-unit advice."""
    if not held_emblems or not catalog:
        return None
    mech = load_s19_mechanics()
    champs_m = mech.get("champions") or {}
    traits_m = mech.get("traits") or {}

    if details:
        from .item_intelligence import emblem_stats_table, evaluate_emblem_for_comp
        all_lk_traits, _ = _comp_trait_name_sets(details, catalog)
        matching = [e for e in held_emblems if e["trait_name"] in all_lk_traits]
        non_matching = [e for e in held_emblems if e["trait_name"] not in all_lk_traits]
        if not matching or is_late_formed:
            return None

        emb_tbl = emblem_stats_table(catalog)
        parts = []
        used_holders: set[str] = set()
        for emb in matching[:2]:
            eid = emb.get("item_id") or ""
            inm = emb.get("item_name") or f"{emb.get('trait_name', '')}纹章"
            ev_e = evaluate_emblem_for_comp(
                catalog, eid, details, scan=scan, emblem_table=emb_tbl, exclude_holders=used_holders,
            )
            if ev_e.get("holder_name"):
                used_holders.add(ev_e["holder_name"])
            parts.append(f"【{inm}】{ev_e['summary']}")

        if non_matching and len(parts) < 2:
            nm0 = non_matching[0]
            parts.append(f"另持【{nm0['item_name']}】可挂1张凑2{nm0['trait_name']}或转阵")
        return "转职优化：" + " · ".join(parts)

    from .item_intelligence import best_comps_for_emblem, emblem_stats_table
    emb_tbl = emblem_stats_table(catalog)
    emb_names = " / ".join(e["item_name"] for e in held_emblems[:3])
    trait_set = {e["trait_name"] for e in held_emblems if e.get("trait_name")}
    trait_list = "/".join(e["trait_name"] for e in held_emblems[:2] if e.get("trait_name"))
    first_eid = held_emblems[0].get("item_id") or ""
    first_info = emb_tbl.get(first_eid) or {}
    pivots = best_comps_for_emblem(catalog, first_eid, limit=2, emblem_table=emb_tbl) if first_eid else []
    fit_comps = [p["name"] for p in pivots]
    if not fit_comps:
        for cand in (candidates or ()):
            cname = cand.get("name") or ""
            reasons_txt = " ".join(cand.get("reasons") or ())
            if any(t in cname or f"{t}纹章" in reasons_txt or t in reasons_txt for t in trait_set):
                if cname and cname not in fit_comps:
                    fit_comps.append(cname)
            if len(fit_comps) >= 2:
                break
    stat_tag = f"(均名{first_info['avg']:.2f})" if isinstance(first_info.get("avg"), (int, float)) else ""
    if fit_comps:
        return f"已持转职：{emb_names}{stat_tag} → 强适配：{' / '.join(fit_comps)}"
    return f"已持转职：{emb_names}{stat_tag} → 优先冲高{trait_list} / 对应变阵"


def build_overlay_payload(scan, catalog, *, source="metatft", goal="win", target_comp=None,
                          owned_augments=None, excluded_comps=None, allowed_comps=None,
                          library=None, age_seconds=0, force_list=False, direction_override=None,
                          prefs=None, last_auto_aug_round=None, pending_aug_pick=None):
    """Build complete UI-agnostic payload for AdviceOverlay + DetailPopup + ShopHighlight."""
    if not catalog:
        return None
    scan = scan or {}
    cfg = {**DEFAULT_OVERLAY_PREFS, **(prefs or {})}
    show_seraphine = bool(cfg.get("show_seraphine_alert", True))
    show_reforge = bool(cfg.get("show_reforge_hint", True))
    show_slam = bool(cfg.get("show_slam_hint", True))
    show_pacing = bool(cfg.get("show_pacing_hint", True))
    owned_augs = list(owned_augments or ())
    excluded = [str(c) for c in (excluded_comps or ()) if c]
    allowed = [str(c) for c in (allowed_comps or ()) if c]
    stale_tag = " · 待刷新" if age_seconds > 60 else ""

    # 1) Augment selection mode always takes priority when augment choices are on screen.
    aug_comp = scan.get("augment_comparison")
    raw_aug_choices = list(scan.get("augment_choices") or [])
    if not raw_aug_choices and aug_comp:
        raw_aug_choices = [row.get("id") or row.get("raw") or "" for row in (aug_comp.get("choices") or [])]
    if aug_comp or raw_aug_choices:
        stage = (aug_comp or {}).get("stage") or scan.get("stage") or None
        stage_lbl = stage or "?"
        hud_badge = f"海克斯 {stage_lbl}{stale_tag}"

        # Only adapt augment scoring to a comp when the player has explicitly locked target_comp.
        # When unlocked, rank purely by general tier, stage/owned-augment balance & special rules (e.g. Solo Leveling).
        active_target_id = str(target_comp) if (target_comp and find_comp(catalog, target_comp)) else None

        if raw_aug_choices and any(raw_aug_choices):
            aug_comp = compare_augments(
                catalog, raw_aug_choices, stage, active_target_id,
                bridge_academy=True, scan=scan, owned_augments=owned_augs,
                allowed_comps=allowed_comps,
            )

        ordered = list(aug_comp.get("ranked", [])) + [row for row in aug_comp.get("choices", []) if row.get("score") is None]
        owned_set = {catalog.resolve(a, "augments") or a for a in owned_augs}
        items = []
        for idx, row in enumerate(ordered[:3], 1):
            aug_id = row.get("id")
            name = row.get("name") or row.get("raw") or "未确认"
            tier = (row.get("rating") or {}).get("tier")
            tags = [f"{tier}级" if tier else "无评级"]
            fit_tag = row.get("fit_tag")
            fit_tone = row.get("fit_tone")
            if fit_tag:
                tags.append(fit_tag)
            elif row.get("required"):
                tags.append("核心")
            elif row.get("related"):
                tags.append("适配")
            is_owned = bool(aug_id and aug_id in owned_set)
            if is_owned:
                tags.append("已选")
            unlocks = row.get("unlocks_comp")
            unlocks_text = f"★ 解锁 {unlocks['name']}" + (f"（主C {unlocks['unit']}）" if unlocks.get("unit") else "") if unlocks else None
            rec_comps_line = row.get("recommended_comps_line") if (not active_target_id or unlocks or row.get("recommended_comps_line")) else None
            # When locked to a comp, keep the card clean unless this augment is a Hero Unlock or Prismatic/Emblem pivot
            if active_target_id and not unlocks and row.get("fit_tone") != "gold":
                rec_comps_line = None
            delta = row.get("comp_delta") or 0.0
            items.append({
                "id": aug_id,
                "name": name,
                "tags": " · ".join(tags),
                "fit_tag": fit_tag,
                "fit_tone": fit_tone,
                "fit_summary": row.get("fit_summary"),
                "recommended_comps_line": rec_comps_line,
                "comp_delta": delta,
                "is_owned": is_owned,
                "unlocks": f"★ {unlocks['unit'] or unlocks['name']}专属阵容" if unlocks else None,
                "unlocks_comp_id": unlocks["id"] if unlocks else None,
                "detail": {
                    "kind": "augment",
                    "augment_id": aug_id,
                    "is_owned": is_owned,
                    "unlocks_comp_id": unlocks["id"] if unlocks else None,
                    "key": ("aug", idx, aug_id or name, stage_lbl, aug_comp.get("target"), delta, is_owned, rec_comps_line),
                    "name": name,
                    "tier_label": " · ".join(tags),
                    "unlocks_text": unlocks_text,
                    "reasons": list(row.get("reasons") or ["本地评级参考"]),
                },
            })
        if active_target_id and aug_comp.get("target"):
            target_line = f"已锁阵适配：{aug_comp['target']}"
        else:
            target_line = "通用评级（未锁阵，锁阵后自动按目标阵容调权）"
        top_name = items[0]["name"] if items else "识别中"
        sig = ("augments", hud_badge, target_line, tuple((it["id"], it["name"], it["tags"], it["fit_summary"], it.get("recommended_comps_line"), it["is_owned"]) for it in items))
        return {
            "mode": "augments",
            "hud_badge": hud_badge,
            "target_line": target_line,
            "items": items,
            "default_detail": items[0]["detail"] if items else None,
            "shop_highlight_slots": [],
            "excluded_count": len(excluded),
            "collapsed_text": f"◆ 海克斯 · {stage_lbl}  |  ★ {top_name}",
            "footer": f"点击记录已选海克斯 · 悬停看理由 · {CAPTURE_HOTKEY} 刷新",
            "signature": sig,
        }

    # 1b) Armory / Anvil selection mode (Artifact / Radiant / Completed / Component / Emblem)
    raw_armory_choices = [a for a in (scan.get("armory_choices") or scan.get("artifact_choices") or []) if a]
    if len(raw_armory_choices) >= 2:
        from .artifacts import compare_armory_choices, is_component_item, is_radiant_item
        from .item_intelligence import is_emblem_item
        armory_kind = scan.get("armory_kind")
        if not armory_kind:
            if any(is_radiant_item(x) for x in raw_armory_choices):
                armory_kind = "radiant"
            elif any(is_component_item(x) for x in raw_armory_choices):
                armory_kind = "component"
            elif any(is_emblem_item(x, catalog) for x in raw_armory_choices):
                armory_kind = "emblem"
            elif scan.get("artifact_choices"):
                armory_kind = "artifact"
            else:
                armory_kind = "completed"
        _CHOICE_SUFFIX = {2: "二选一", 3: "三选一", 4: "四选一", 5: "五选一"}.get(
            len(raw_armory_choices),
            "五选一" if armory_kind == "radiant" else "四选一",
        )
        _ARMORY_UI = {
            "artifact": (f"神器{_CHOICE_SUFFIX}", "神器", "神器双源强度与定阵建议（未锁阵）"),
            "radiant": (f"光明{_CHOICE_SUFFIX}", "光明装", "光明装双源实力推荐（未锁阵）"),
            "completed": (f"成装{_CHOICE_SUFFIX}", "成装", "版本专家评级成装推荐（未锁阵）"),
            "component": (f"散件{_CHOICE_SUFFIX}", "散件", "通用核心散件推荐（未锁阵）"),
            "emblem": (f"纹章{_CHOICE_SUFFIX}", "纹章", "纹章双源强度与直通变阵推荐（未锁阵）"),
        }
        badge_title, kind_lbl, unlocked_title = _ARMORY_UI.get(armory_kind, _ARMORY_UI["artifact"])
        stage_lbl = scan.get("stage") or "?"
        hud_badge = f"{badge_title} · {stage_lbl}{stale_tag}"
        active_target_id = str(target_comp) if (target_comp and find_comp(catalog, target_comp)) else None
        art_cmp = compare_armory_choices(
            catalog, armory_kind, raw_armory_choices, active_target_id,
            source=source, scan=scan, owned_augments=owned_augs,
        )
        art_items = []
        for idx, row in enumerate(art_cmp.get("choices") or [], 1):
            aid = row.get("id") or ""
            tier = row.get("tier") or "?"
            avg = row.get("avg")
            if armory_kind in ("artifact", "radiant", "emblem") and isinstance(avg, (int, float)) and avg < 9:
                tag_parts = [f"{tier}级 {avg:.2f}"]
            else:
                tag_parts = [f"{tier}级"]
            if row.get("fit_tag"):
                tag_parts.append(row["fit_tag"])
            art_items.append({
                "id": aid,
                "name": row.get("name") or "未确认",
                "tags": " · ".join(tag_parts),
                "fit_tag": row.get("fit_tag"),
                "fit_tone": row.get("fit_tone"),
                "summary": row.get("summary") or "",
                "advice_line": row.get("advice_line"),
                "detail": {
                    "kind": "augment",
                    "augment_id": None,
                    "key": ("armory", armory_kind, idx, aid, active_target_id, row.get("advice_line")),
                    "name": f"{kind_lbl} · {row.get('name') or '未确认'}",
                    "tier_label": " · ".join(tag_parts),
                    "reasons": list(row.get("reasons") or []),
                },
            })
        target_line = (
            f"已锁阵{kind_lbl}适配：{art_cmp['target_name']}"
            if art_cmp.get("target_name")
            else unlocked_title
        )
        top_art = art_items[0]["name"] if art_items else "识别中"
        sig = (
            "artifacts", armory_kind, hud_badge, target_line,
            tuple((it["id"], it["tags"], it["summary"], it.get("advice_line")) for it in art_items),
        )
        return {
            "mode": "artifacts",
            "armory_kind": armory_kind,
            "hud_badge": hud_badge,
            "target_line": target_line,
            "items": art_items,
            "default_detail": art_items[0]["detail"] if art_items else None,
            "shop_highlight_slots": [],
            "excluded_count": len(excluded),
            "collapsed_text": f"◆ {badge_title} · ★ {top_art}",
            "footer": f"悬停看{kind_lbl}详情 · 选完自动返回盘面 · {CAPTURE_HOTKEY} 刷新",
            "signature": sig,
        }

    stage_str = scan.get("stage") or ""
    owned_aug_names = [catalog.display_name(a) for a in owned_augs if a]
    owned_aug_line = ("已选海克斯：" + " / ".join(owned_aug_names[-4:])) if owned_aug_names else None
    auto_round = last_auto_aug_round if isinstance(last_auto_aug_round, dict) else {}
    auto_picked = auto_round.get("picked")
    auto_choices = [c for c in (auto_round.get("choices") or ()) if c]
    owned_augment_chips = []
    for aid in owned_augs[-4:]:
        if not aid:
            continue
        switch_choices = (
            [{"id": cid, "name": catalog.display_name(cid)} for cid in auto_choices]
            if (aid == auto_picked and len(auto_choices) >= 2) else []
        )
        owned_augment_chips.append({
            "id": aid,
            "name": catalog.display_name(aid),
            "switch_choices": switch_choices,
        })
    held_emblems = sorted(detect_held_emblems(scan, catalog), key=lambda e: e["item_id"])
    unlocked_spat_line, _ = build_spatula_pan_advice(scan, catalog, details=None)
    base_emblem_line = (
        "已持转职：" + " / ".join(e["item_name"] for e in held_emblems[:3])
        + f" → 优先开高{held_emblems[0]['trait_name']} / 对应变阵"
        if held_emblems else None
    )
    if unlocked_spat_line and base_emblem_line:
        emblem_line = f"{unlocked_spat_line}  |  {base_emblem_line}"
    else:
        emblem_line = unlocked_spat_line or base_emblem_line
    pending_aug_opts = [
        {"id": cid, "name": catalog.name(cid)}
        for cid in ((pending_aug_pick or {}).get("choices") or ())
        if cid
    ] if isinstance(pending_aug_pick, dict) else []
    slams = flexible_item_slams(
        scan, catalog, source=source, goal=goal,
        excluded_comps=excluded, allowed_comps=allowed or None, library=library,
    ) if show_slam else []
    salvage_u = salvage_active_mode(scan, owned_augs)
    if slams:
        if salvage_u == "salvage_bin":
            slam_line = f"✂ 打捞桶·放心先合：{slams[0]['name']}({slams[0]['recipe']}) · 卖打工卡无损拆回"
        elif salvage_u in ("gwen_scissor", "gwen_encounter"):
            slam_line = f"✂ 格温打捞术·放心先合：{slams[0]['name']}({slams[0]['recipe']}) · 后续可剪回散件"
        else:
            slam_line = "万能合装：" + f"{slams[0]['name']}({slams[0]['recipe']}) · 适配{slams[0]['comp_count']}套阵"
    else:
        slam_line = None

    # 2) Locked Target Focus Mode
    if target_comp and not force_list:
        t_lib, t_source = _library_for_target(catalog, target_comp, source)
        if t_lib and str(target_comp) in t_lib.comps:
            tid = str(target_comp)
            entry = t_lib._entries.get(tid)
            details = t_lib.details(tid)
            rec_all = recommend_directions(scan, catalog, source=t_source, goal=goal, limit=3,
                                           owned_augments=owned_augs, excluded_comps=None)
            cand = rec_all["by_id"].get(tid)
            detail, role_gear, units, three_star_ids, sub_bottom, gear_hints, pacing = _build_comp_detail(
                tid, details, entry, cand, scan, catalog, t_source, is_target=True, slams=None,
                owned_augments=owned_augs,
            )
            roster_scan = scan
            if scan.get('roster_ids'):
                roster_scan = dict(scan, recap_units=[{'id': uid} for uid in scan['roster_ids']])
            board_ids = _infer_board_ids(roster_scan, preferred_ids={u["id"] for u in units if u.get("id")})
            stage_num_lk, _ = _parse_stage(stage_str)
            # In Stages 1-3, players frequently hold bought core roster copies on the bench before fielding them;
            # include shop-purchased roster units so locked portraits accurately reflect owned bench copies too!
            owned_roster_ids = set(board_ids)
            if stage_num_lk is None or stage_num_lk <= 3:
                for uid, cnt in (scan.get("match_bought_counts") or {}).items():
                    if uid and isinstance(cnt, int) and cnt >= 1:
                        owned_roster_ids.add(str(uid))
                for uid, cnt in (scan.get("stage1_owned_counts") or {}).items():
                    if uid and isinstance(cnt, int) and cnt >= 1:
                        owned_roster_ids.add(str(uid))
            three_set = set(three_star_ids)
            unit_stars = _confirmed_unit_stars(scan)
            early_shop_ids = list(detail.get("early_shop_ids") or [])
            shop_slots = _shop_highlight_slots(
                scan, [u["id"] for u in units], three_star_ids, catalog,
                early_ids=early_shop_ids, prefs=cfg,
            )
            needed_in_shop = {s["id"] for s in shop_slots}
            roster_status = []
            for unit in units[:10]:
                uid = unit["id"]
                roster_status.append({
                    **unit,
                    "owned": uid in owned_roster_ids,
                    "in_shop": uid in needed_in_shop,
                    "stars": unit_stars.get(uid, 0),
                    "is_three_star": uid in three_set,
                })
            shop_hit_labels = []
            seen_hit = set()
            for sl in shop_slots:
                lbl_name = sl["name"] + ("(打工)" if sl.get("style") == "early" else "")
                if lbl_name not in seen_hit:
                    seen_hit.add(lbl_name)
                    shop_hit_labels.append(lbl_name)
            craft_line = ("可立刻合：" + " / ".join(_fmt_craft_entry(c) for c in gear_hints["craftable_now"][:2])) if gear_hints["craftable_now"] else None
            idle_item_line = gear_hints.get("idle_item_line")
            craft_caution_line = gear_hints.get("craft_caution_line")
            tempo_slam_line = gear_hints.get("tempo_slam_line") if not craft_line else None
            carousel_lbl = gear_hints.get("carousel_label", "选秀抢")
            carousel_line = (
                f"{carousel_lbl}："
                + " · ".join(
                    f"{c['name']}(立合{c['instant_item']})" if c.get("instant_item") else c["name"]
                    for c in gear_hints["carousel_components"][:3]
                )
            ) if gear_hints["carousel_components"] else None
            reforge_line = gear_hints.get("reforge_line") if show_reforge else None
            if not show_reforge:
                detail["reforge_line"] = None
            missing_gear_line = ("待补核心装：" + " / ".join(m["name"] for m in gear_hints["missing_items"][:4])) if gear_hints["missing_items"] else "核心装备已齐"
            shop_line = ("商店命中：" + "、".join(shop_hit_labels[:4])) if shop_hit_labels else None
            owned_cnt = sum(1 for u in roster_status if u["owned"])
            total_cnt = len(roster_status)
            missing_roster = [u["name"] for u in roster_status if not u["owned"]]
            if owned_roster_ids and total_cnt:
                roster_progress_line = (
                    f"成型 {owned_cnt}/{total_cnt} · 缺：" + " / ".join(missing_roster[:4])
                    + ("…" if len(missing_roster) > 4 else "")
                    if missing_roster else f"成型 {owned_cnt}/{total_cnt} · 阵容已齐"
                )
                if scan.get('roster_cached'):
                    roster_progress_line = f"上次統計 · {roster_progress_line}"
            else:
                roster_progress_line = None

            # Locked-comp 3-tier emblem banner:
            # 1) Always surface actionable Spatula/Frying Pan craft advice when holding Spat/Pan.
            # 2) If holding an emblem that matches the locked comp's traits (and not yet late-formed),
            #    show in-comp placement guidance instead of "pivot".
            # 3) Suppress unrelated emblems and late-formed Stage 5+ / >=75% roster emblem pivot noise.
            comp_ratio = (owned_cnt / total_cnt) if (owned_roster_ids and total_cnt) else 0.0
            is_late_formed = (stage_num_lk is not None and stage_num_lk >= 5) or (comp_ratio >= 0.75)
            locked_spat_line = gear_hints.get("spat_pan_line")
            lk_emb_line = build_held_emblem_advice(
                held_emblems, details, scan, catalog, is_late_formed=is_late_formed,
            )
            if locked_spat_line and lk_emb_line:
                locked_emblem_line = f"{locked_spat_line}  |  {lk_emb_line}"
            else:
                locked_emblem_line = locked_spat_line or lk_emb_line

            # Held Artifact automatic advice banner (holder + standard item replacement).
            # Auto-hide in Stage 5+ once core items are already complete to keep the late-game overlay compact.
            from .artifacts import artifact_stats_table, is_artifact_item, recommend_artifact_for_comp
            held_arts = list(dict.fromkeys(
                iid for iid in (
                    list(scan.get("equipped_items") or [])
                    + list(scan.get("bench_equipped_items") or [])
                    + list(scan.get("inventory_items") or [])
                ) if is_artifact_item(iid)
            ))
            locked_artifact_line = None
            core_gear_done_late = (
                (not gear_hints["missing_items"])
                and (stage_num_lk is not None and stage_num_lk >= 5)
            )
            if held_arts and not core_gear_done_late:
                art_tbl = artifact_stats_table(catalog)
                parts_art = []
                for aid in held_arts[:2]:
                    ev = recommend_artifact_for_comp(catalog, aid, details, stats_table=art_tbl)
                    if ev.get("holder_name"):
                        rep_s = f"（替 {ev['replaces_name']}）" if ev.get("replaces_name") else ""
                        parts_art.append(f"【{ev['name']}】→ 给{ev['holder_role']} {ev['holder_name']}{rep_s}")
                    else:
                        parts_art.append(f"【{ev['name']}】· {ev.get('tag', '')}")
                locked_artifact_line = "持有神器：" + " / ".join(parts_art)

            hud_badge = f"{stage_str}{stale_tag}" if stage_str else ("待刷新" if stale_tag else "")
            collapsed_extra = (f" · 店有{shop_hit_labels[0]}" if shop_hit_labels
                               else f" · 可合{gear_hints['craftable_now'][0]['name']}" if gear_hints["craftable_now"]
                               else "")
            stage_prefix = f" · {stage_str}" if stage_str else ""
            collapsed_text = f"◆ ★ {details['name']}{stage_prefix}{collapsed_extra}"
            in_combat = bool(scan.get("in_combat"))
            unlocked_sig = tuple(sorted(_unlocked_unit_ids_from_scan(scan)))
            sera_unlocked = SERAPHINE_ID in unlocked_sig
            sera_hl = seraphine_card_highlight(scan.get("stage"), units, is_rank_one=True) if (show_seraphine and not sera_unlocked) else None
            sera_alert = (detail.get("tempo_plan") or {}).get("seraphine_alert") if (show_seraphine and not sera_unlocked) else None
            # Surface actionable still-locked champion unlock requirements directly on the main locked card
            # (auto-clears as soon as the champion is unlocked; skips Seraphine if sera_hl already shows it).
            cur_lv_lk = scan.get("level")
            actionable_unlocks = []
            for uh in (detail.get("unlock_hints") or []):
                if sera_hl and uh.get("id") == SERAPHINE_ID:
                    continue
                lv_req = uh.get("level_required")
                if not lv_req:
                    actionable_unlocks.append(uh)
                elif isinstance(cur_lv_lk, int):
                    if cur_lv_lk >= int(lv_req):
                        actionable_unlocks.append(uh)
                elif stage_num_lk is not None and stage_num_lk >= 4 and int(lv_req) <= 8:
                    actionable_unlocks.append(uh)
            unlock_line = (
                "需解锁：" + " · ".join(h["summary"] for h in actionable_unlocks[:2])
            ) if actionable_unlocks else None
            eff_pacing = pacing if show_pacing else None
            eff_tempo = (detail.get("tempo_plan") or {}).get("compact") if show_pacing else None
            sig = ("locked", tid, hud_badge, in_combat, tuple((u["id"], u["owned"], u["in_shop"], u.get("stars", 0)) for u in roster_status),
                   tuple((s["slot"], s["id"], s.get("style")) for s in shop_slots),
                   unlock_line, idle_item_line,
                   craft_line, craft_caution_line, tempo_slam_line, carousel_line, reforge_line, missing_gear_line, roster_progress_line,
                   locked_emblem_line, locked_artifact_line, unlocked_sig,
                   eff_pacing, eff_tempo, owned_aug_line,
                   tuple((c["id"], len(c["switch_choices"])) for c in owned_augment_chips),
                   tuple(p["id"] for p in pending_aug_opts),
                   (sera_hl or {}).get("tone"), (sera_hl or {}).get("label"), len(excluded))
            return {
                "mode": "locked",
                "is_stage1": bool(stage_num_lk == 1),
                "comp_id": tid,
                "name": details["name"],
                "pace_badge": details.get("pace_badge", ""),
                "fit_pct": cand["fit_pct"] if cand else None,
                "sub_bottom": sub_bottom,
                "hud_badge": hud_badge,
                "roster": roster_status,
                "roster_progress_line": roster_progress_line,
                "unlock_line": unlock_line,
                "has_board_evidence": bool(owned_roster_ids),
                "in_combat": in_combat,
                "shop_line": shop_line,
                "idle_item_line": idle_item_line,
                "craft_line": craft_line,
                "craft_caution_line": craft_caution_line,
                "slam_line": tempo_slam_line,
                "carousel_line": carousel_line,
                "reforge_line": reforge_line,
                "emblem_line": locked_emblem_line,
                "artifact_line": locked_artifact_line,
                "missing_gear_line": missing_gear_line,
                "pacing_hint": eff_pacing,
                "tempo_compact": eff_tempo,
                "seraphine_alert": sera_alert,
                "seraphine_highlight": sera_hl,
                "owned_aug_line": owned_aug_line,
                "owned_augment_chips": owned_augment_chips,
                "pending_aug_pick": pending_aug_opts,
                "shop_highlight_slots": shop_slots,
                "excluded_count": len(excluded),
                "detail": detail,
                "default_detail": detail,
                "collapsed_text": collapsed_text,
                "footer": f"点顶部「固定详情」常驻站位/过渡 · {CAPTURE_HOTKEY} 刷新 · {QUICK_LOOKUP_HOTKEY} 快查",
                "signature": sig,
            }

    # 3) Top 3 Direction Recommendations Mode
    rec = direction_override if direction_override is not None else recommend_directions(
        scan, catalog, source=source, goal=goal, limit=3,
        owned_augments=owned_augs, excluded_comps=excluded, allowed_comps=allowed or None,
    )
    hud_badge = f"{stage_str}{stale_tag}" if stage_str else ("待刷新" if stale_tag else "")
    lib = library if (library and library.source == source) else CompLibrary(catalog, source)
    custom_lib = None

    items = []
    top_craft_line = None
    top_carousel_line = None
    top_reforge_line = None
    top_seraphine_alert = None
    top_roster_ids = []
    top_three_star_ids = []
    top_early_shop_ids = []
    candidates = rec["candidates"]
    for idx, cand in enumerate(candidates[:3]):
        cid = cand["id"]
        cand_lib = lib
        cand_source = source
        if (not lib or cid not in lib.comps) and str(cid).startswith("custom:"):
            if custom_lib is None:
                try:
                    custom_lib = CompLibrary(catalog, "custom")
                except Exception:
                    custom_lib = False
            if custom_lib and cid in custom_lib.comps:
                cand_lib = custom_lib
                cand_source = "custom"
        entry = cand_lib._entries.get(cid) if cand_lib else None
        details = cand_lib.details(cid) if cand_lib and cid in cand_lib.comps else None
        is_target = bool(target_comp and str(target_comp) == str(cid))
        detail, role_gear, units, three_star_ids, sub_bottom, gear_hints, pacing = _build_comp_detail(
            cid, details, entry, cand, scan, catalog, cand_source, is_target=is_target,
            slams=None if is_target else slams, owned_augments=owned_augs,
        )
        if not show_reforge:
            detail["reforge_line"] = None
        if show_seraphine and not top_seraphine_alert and (detail.get("tempo_plan") or {}).get("seraphine_alert"):
            top_seraphine_alert = detail["tempo_plan"]["seraphine_alert"]
        if idx == 0:
            top_roster_ids = [u["id"] for u in units if u.get("id")]
            top_three_star_ids = list(three_star_ids)
            top_early_shop_ids = list(detail.get("early_shop_ids") or [])
            if gear_hints["craftable_now"]:
                top_craft_line = "可立刻合：" + " / ".join(_fmt_craft_entry(c) for c in gear_hints["craftable_now"][:2])
            if gear_hints["carousel_components"]:
                c_lbl = gear_hints.get("carousel_label", "选秀抢")
                top_carousel_line = f"{c_lbl}：" + " · ".join(
                    f"{c['name']}(立合{c['instant_item']})" if c.get("instant_item") else c["name"]
                    for c in gear_hints["carousel_components"][:3]
                )
            top_reforge_line = gear_hints.get("reforge_line") if show_reforge else None

        priority_ids = [group["unit"]["id"] for _, group in role_gear if group.get("unit")]
        priority_ids.extend(three_star_ids)
        seen = set()
        key_units = []
        by_uid = {u["id"]: u for u in units}
        for uid in priority_ids:
            if uid in by_uid and uid not in seen:
                seen.add(uid)
                key_units.append(by_uid[uid])
        for u in sorted(units, key=lambda row: -(row.get("cost") or 0)):
            if u["id"] not in seen:
                seen.add(u["id"])
                key_units.append(u)
            if len(key_units) >= 5:
                break

        carry_name = role_gear[0][1]["unit"]["name"] if role_gear and role_gear[0][1].get("unit") else None
        shop_hits = cand.get("shop_hits") or []
        if shop_hits:
            sub_top = "可拿 " + "、".join(catalog.name(u) for u in shop_hits[:2])
            sub_top_highlight = True
        elif carry_name:
            sub_top = f"主C {carry_name}"
            sub_top_highlight = False
        else:
            sub_top = ""
            sub_top_highlight = False

        special = (details or entry or {}).get("special_condition")
        sera_unlocked_u = SERAPHINE_ID in _unlocked_unit_ids_from_scan(scan)
        sera_hl = seraphine_card_highlight(scan.get("stage"), units, is_rank_one=(idx == 0)) if (show_seraphine and not sera_unlocked_u) else None
        items.append({
            "id": cid,
            "name": cand["name"],
            "fit_pct": cand["fit_pct"],
            "pace_badge": (details or entry or {}).get("pace_badge", ""),
            "special_badge": special["badge"] if special else None,
            "seraphine_highlight": sera_hl,
            "is_target": is_target,
            "key_units": key_units[:5],
            "three_star_ids": three_star_ids,
            "sub_top": sub_top,
            "sub_top_highlight": sub_top_highlight,
            "sub_bottom": sub_bottom,
            "detail": detail,
        })

    top_shop = candidates[0].get("shop_hits") if candidates else []
    base_emblem_line = build_held_emblem_advice(
        held_emblems, None, scan, catalog, candidates=candidates,
    )
    if unlocked_spat_line and base_emblem_line:
        emblem_line = f"{unlocked_spat_line}  |  {base_emblem_line}"
    else:
        emblem_line = unlocked_spat_line or base_emblem_line
    shop_line = ("商店可拿：" + "、".join(catalog.name(u) for u in top_shop[:4])) if top_shop else None
    opener = build_stage1_opener_guide(
        scan, catalog, top_comps=candidates, slams=slams, prefs=cfg,
    ) if not target_comp else None
    opener_banner = opener["banner_line"] if opener else None
    opener_bought_badges = opener.get("bought_badges", []) if opener else []
    stage_num_u, _ = _parse_stage(stage_str)
    top_fit_pct = int((candidates[0].get("fit_pct") or 0)) if candidates else 0
    if opener:
        shop_slots = opener["shop_slots"]
    elif not target_comp and top_roster_ids and stage_num_u is not None and stage_num_u >= 2 and top_fit_pct >= 45:
        # In Stage 2+ unlocked mode with a clear #1 direction (>=45% fit), still highlight #1's shop cards
        # so players who haven't clicked "锁" yet still get shop highlights matching "商店可拿".
        shop_slots = _shop_highlight_slots(
            scan, top_roster_ids, top_three_star_ids, catalog,
            early_ids=top_early_shop_ids, prefs=cfg,
        )
    else:
        shop_slots = []
    if opener and opener["shop_line"]:
        shop_line = opener["shop_line"]
    # Stage 1 declutter: hide the 3 jittery low-fit late-game comp cards until Stage 2-1 or explicit lock/expand.
    is_stage1 = bool(stage_num_u == 1)
    stage1_compact = bool(opener is not None and not target_comp and not force_list)
    preview_names = [it["name"] for it in items[:2] if it.get("name")]
    stage1_preview_line = (
        "参考方向：" + " / ".join(preview_names) + "（2-1 拿首个海克斯后展开）"
        if (stage1_compact and preview_names) else None
    )
    # Held Artifact banner when unlocked: show signature pivot comps & auto-boost notice
    from .artifacts import _best_comps_for_artifact, artifact_stats_table, is_artifact_item
    held_arts_u = list(dict.fromkeys(
        iid for iid in (
            list(scan.get("equipped_items") or [])
            + list(scan.get("bench_equipped_items") or [])
            + list(scan.get("inventory_items") or [])
        ) if is_artifact_item(iid)
    ))
    artifact_line = None
    if held_arts_u:
        art_tbl_u = artifact_stats_table(catalog)
        a0 = held_arts_u[0]
        a_info = art_tbl_u.get(a0) or {}
        a_nm = a_info.get("name", catalog.name(a0))
        a_avg = a_info.get("avg")
        a_grade = a_info.get("power_grade", "situational")
        extra = f" 等{len(held_arts_u)}件" if len(held_arts_u) > 1 else ""
        avg_s = f"({a_avg:.2f})" if isinstance(a_avg, (int, float)) else ""
        if a_grade == "weak":
            artifact_line = f"持有神器【{a_nm}】{extra}{avg_s} · 数据偏弱，仅作过渡补位勿强定阵"
        elif a_grade == "specialist":
            emp_nms = "、".join(u["unit_name"] for u in (a_info.get("empirical_units") or [])[:2])
            pivots = _best_comps_for_artifact(catalog, a0, a_info, source=source, limit=2)
            ptxt = " / ".join(p["name"] for p in pivots) if pivots else (emp_nms or a_info.get("tag", ""))
            artifact_line = f"持有特化神器【{a_nm}】{extra}{avg_s} → 仅特化：{ptxt}"
        elif a_grade == "commit":
            pivots = _best_comps_for_artifact(catalog, a0, a_info, source=source, limit=2)
            ptxt = " / ".join(p["name"] for p in pivots) if pivots else a_info.get("tag", "强势适配")
            artifact_line = f"持有定阵神器【{a_nm}】{extra}{avg_s} → 推荐直通：{ptxt}"
        else:
            pivots = _best_comps_for_artifact(catalog, a0, a_info, source=source, limit=2)
            ptxt = " / ".join(p["name"] for p in pivots) if pivots else a_info.get("tag", "顺手补强")
            artifact_line = f"持有顺手神器【{a_nm}】{extra}{avg_s} → 顺手配：{ptxt}（不必强定阵）"

    top_label = f"#1 {items[0]['name']} {items[0]['fit_pct']}%" if items else "待识别"
    collapsed_text = f"◆ {stage_str}  |  {top_label}" if stage_str else f"◆ {top_label}"
    pool_prefix = f"自定义池 {len(allowed)} 套 · " if allowed else ""
    sig = ("comps", hud_badge, source, goal, target_comp, is_stage1, stage1_compact, stage1_preview_line,
           shop_line, top_craft_line, slam_line,
           top_carousel_line, top_reforge_line, emblem_line, artifact_line, owned_aug_line,
           tuple(sorted(_unlocked_unit_ids_from_scan(scan))),
           tuple((c["id"], len(c["switch_choices"])) for c in owned_augment_chips),
           tuple(p["id"] for p in pending_aug_opts),
           tuple(excluded), tuple(sorted(allowed)),
           opener_banner, tuple((b["id"], b["count"]) for b in opener_bought_badges),
           tuple((s.get("slot"), s.get("id"), s.get("style"), s.get("priority"), s.get("tag")) for s in shop_slots),
           tuple((it["id"], it["fit_pct"], it["sub_top"], it["is_target"],
                  (it.get("seraphine_highlight") or {}).get("tone")) for it in items))
    return {
        "mode": "comps",
        "hud_badge": hud_badge,
        "has_target": bool(target_comp),
        "is_stage1": is_stage1,
        "stage1_compact": stage1_compact,
        "stage1_preview_line": stage1_preview_line,
        "items": items,
        "opener_banner": opener_banner,
        "opener_bought_badges": opener_bought_badges,
        "shop_line": shop_line,
        "craft_line": top_craft_line,
        "slam_line": slam_line,
        "carousel_line": top_carousel_line,
        "reforge_line": top_reforge_line,
        "emblem_line": emblem_line,
        "artifact_line": artifact_line,
        "owned_aug_line": owned_aug_line,
        "owned_augment_chips": owned_augment_chips,
        "pending_aug_pick": pending_aug_opts,
        "seraphine_alert": top_seraphine_alert,
        "shop_highlight_slots": shop_slots,
        "excluded_count": len(excluded),
        "pool_count": len(allowed),
        "default_detail": items[0]["detail"] if items else None,
        "collapsed_text": collapsed_text,
        "footer": f"{pool_prefix}悬停看详情 · 点顶部「固定详情」看站位 · {CAPTURE_HOTKEY} 刷新",
        "signature": sig,
    }
