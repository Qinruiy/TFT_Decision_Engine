"""Local, inspectable composition plans and comp-aware augment comparisons. No model calls."""
from collections import Counter
import re

from .academy import augment_rating, reference, translate_academy_name
from .custom_comps import load_custom_comps
from .data import normalized
from .s19_mechanics import evaluate_board_traits
from .visual_attributes import base_item_id


_AD_ITEM_KEYWORDS = (
    "无尽之刃", "死亡之刃", "最后的轻语", "鬼索的狂暴之刃",
    "海妖之怒", "卢安娜的飓风", "红霸符", "夜之锋刃",
)
_AP_ITEM_KEYWORDS = (
    "珠光护手", "蓝霸符", "灭世者的死亡之帽", "大天使之杖",
    "纳什之牙", "莫雷洛秘典", "海克斯科技枪刃", "拉露恩的虚空之杖",
    "虚空之杖", "适应性头盔",
)
_TANK_ITEM_KEYWORDS = (
    "石像鬼石板甲", "狂徒铠甲", "棘刺背心", "巨龙之爪", "日炎斗篷",
    "振奋盔甲", "坚定之心", "圣盾使的誓约", "冰霜之心", "冕卫",
    "离子火花", "薄暮法袍", "斯特拉克的挑战护手",
)
_AD_AUG_WORDS = (
    "攻击力", "物理伤害", "物理加成", "攻击速度", "暴风大剑", "反曲之弓", "无尽之刃", "死亡之刃",
    "最后的轻语", "鬼索", "射手学徒", "剑匠", "大剑溢流", "备用长弓",
)
_AP_AUG_WORDS = (
    "法术强度", "魔法伤害", "法术加成", "法力值", "法力回复", "无用大棒", "女神之泪",
    "珠光护手", "灭世者的死亡之帽", "大天使", "法师学徒", "法杖", "法杖溢流",
)
_REROLL_AUG_WORDS = (
    "免费刷新", "刷新商店", "商店刷新", "棱彩门票", "黄金门票", "次级英雄复制器",
    "微型英雄复制器", "1费", "2费", "升至3星", "三星", "等待得值", "英勇福袋",
    "滚雪球", "贸易", "D个痛快",
)
_FAST_LEVEL_AUG_WORDS = (
    "经验值", "购买经验", "升至8级", "升至9级", "4费", "5费", "后期专家",
    "耐心学习", "清晰头脑", "纷乱头脑", "漫游", "纪元", "时间跳跃", "升级咯",
    "志存高远", "四之力",
)

# Special pre-condition tables for "独自升级" (DA_SoloLeveling):
# Grants +525 HP, +80% Durability (5x EHP on HP/shields/heals), +150% AS, +50 AD/AP, +30% Amp, +20% Omnivamp.
_SOLO_3COST_T0 = frozenset({"DA_Briar19", "DA_Swain19"})
_SOLO_3COST_T1 = frozenset({"DA_Viego19"})
_SOLO_2COST_T0 = frozenset({"DA_Jax19", "DA_Renekton19"})
_SOLO_2COST_T1 = frozenset({"DA_Nasus19", "DA_Gragas19", "DA_Qiyana19", "DA_Camille19"})
_SOLO_1COST_2STAR_T0 = frozenset({"DA_Olaf19", "DA_Sett19"})
_SOLO_1COST_2STAR_T1 = frozenset({"DA_Elise19", "DA_Kayn19", "DA_Katarina19"})
_SOLO_T0_ITEMS = (
    "DA_Bloodthirster", "DA_SteraksGage", "DA_TitansResolve",
    "DA_WarmogsArmor", "DA_SpiritVisage", "DA_SunfireCape", "DA_IonicSpark",
)
_SOLO_T1_ITEMS = (
    "DA_HandOfJustice", "DA_HextechGunblade", "DA_Quicksilver", "DA_GargoyleStoneplate",
)


def _evaluate_solo_leveling(catalog, scan, profile=None):
    """Evaluate 2-1 pre-conditions for '独自升级' (DA_SoloLeveling) from live units, items & comp pace."""
    delta = 0.0
    reasons = []
    short_notes = []
    has_conflict = False

    if profile and profile.get("pace") == "low_reroll":
        delta -= 0.85
        has_conflict = True
        reasons.append("⚠ 与低费赌狗冲突：击杀给大量经验会强行推高人口，冲没 4~5 级追三概率窗口")
        short_notes.append("⚠与低费赌狗冲突")

    if not isinstance(scan, dict):
        if not reasons:
            reasons.append("需满足强单兵（贝蕾亚/斯维因/贾克斯/雷克顿/2★奥拉夫）+ 护盾/血量/续航装才建议拿")
            short_notes.append("看单兵与血量/续航装")
        return delta, reasons, short_notes, (None if not has_conflict else "条件不足"), (None if not has_conflict else "warn")

    # Collect unit star levels across board recap, stabilized unit_stars, and Stage 1 bench tracker
    unit_stars = {}
    for uid, st in (scan.get("unit_stars") or {}).items():
        if uid and isinstance(st, int) and st >= 1:
            unit_stars[uid] = max(unit_stars.get(uid, 0), st)
    for row in (scan.get("recap_units") or ()):
        if isinstance(row, dict) and row.get("id"):
            uid = row["id"]
            st = row.get("stars") if row.get("stars_known") and isinstance(row.get("stars"), int) else 1
            unit_stars[uid] = max(unit_stars.get(uid, 0), st)
    for uid, cnt in (scan.get("stage1_owned_counts") or {}).items():
        if uid and isinstance(cnt, int) and cnt >= 1:
            inferred_star = 2 if cnt >= 3 else 1
            unit_stars[uid] = max(unit_stars.get(uid, 0), inferred_star)
    shop_ids = {u for u in (scan.get("shop_units") or ()) if u}
    has_unit_evidence = bool(unit_stars or shop_ids)

    # 1. Carrier quality check
    best_unit = None
    best_tier = 0  # 3 = S-tier owned, 2 = A-tier owned/shop, 1 = backup
    best_desc = ""
    for uid, st in unit_stars.items():
        nm = catalog.name(uid)
        if uid in _SOLO_3COST_T0:
            if best_tier < 3:
                best_tier, best_unit, best_desc = 3, uid, f"{st}★{nm}(T0单挑王)"
        elif uid in (_SOLO_2COST_T0 | _SOLO_2COST_T1 | _SOLO_3COST_T1) and st >= 2:
            if best_tier < 3:
                best_tier, best_unit, best_desc = 3, uid, f"2★{nm}(T0单挑王)"
        elif uid in (_SOLO_1COST_2STAR_T0 | _SOLO_1COST_2STAR_T1) and st >= 2:
            tier = 3 if uid in _SOLO_1COST_2STAR_T0 else 2
            if best_tier < tier:
                best_tier, best_unit, best_desc = tier, uid, f"2★{nm}"
        elif uid in (_SOLO_3COST_T1 | _SOLO_2COST_T0 | _SOLO_2COST_T1):
            if best_tier < 2:
                best_tier, best_unit, best_desc = 2, uid, f"1★{nm}"
    if best_tier < 2:
        for uid in shop_ids:
            if uid in (_SOLO_3COST_T0 | _SOLO_2COST_T0):
                best_tier, best_unit, best_desc = 2, uid, f"商店可买{catalog.name(uid)}"
                break

    if best_tier >= 3:
        delta += 0.65
        reasons.append(f"★ 单挑卡天胡：已有「{best_desc}」，吃满 80% 减伤与 +150% 攻速易打 5 连胜吃经验")
        short_notes.append(f"单挑王{best_desc}")
    elif best_tier == 2:
        delta += 0.30
        reasons.append(f"可用单挑卡：「{best_desc}」，建议配 1 件血量/护盾/续航装稳过 2-5~2-6")
        short_notes.append(f"可用{best_desc}")
    elif has_unit_evidence:
        delta -= 0.55
        reasons.append("⚠ 缺强力单挑卡：未检测到贝蕾亚/斯维因/贾克斯/雷克顿或 2★奥拉夫/瑟提，强拿易 5 连败")
        short_notes.append("⚠缺强单挑卡")

    # 2. Item synergy check (owned completed OR immediately craftable from bench components)
    recipes = (catalog.pack.get("academy") or {}).get("recipes") or catalog.pack.get("recipes", {})
    parts = Counter(scan.get("inventory_components") or {})
    held_finished = {
        base_item_id(x) for x in (
            list(scan.get("equipped_items") or [])
            + list(scan.get("bench_equipped_items") or [])
            + list(scan.get("inventory_items") or [])
            + list(scan.get("manual_owned_items") or [])
        )
        if x and "Component_" not in str(x)
    }
    has_item_evidence = bool(parts.total() >= 2 or held_finished)

    def _find_ready_item(pool):
        for iid in pool:
            if iid in held_finished:
                return iid, "已有"
        for iid in pool:
            rec = recipes.get(iid) or []
            if len(rec) == 2 and Counter(rec) <= parts:
                return iid, "可直合"
        return None, ""

    t0_item, t0_how = _find_ready_item(_SOLO_T0_ITEMS)
    t1_item, t1_how = _find_ready_item(_SOLO_T1_ITEMS) if not t0_item else (None, "")
    if t0_item:
        inm = catalog.name(t0_item)
        delta += 0.45
        reasons.append(f"★ 装备极配：{t0_how}「{inm}」（血量/护盾/回复受 80% 减伤 5 倍放大，后期零浪费）")
        short_notes.append(f"{t0_how}{inm}")
    elif t1_item:
        inm = catalog.name(t1_item)
        delta += 0.20
        reasons.append(f"装备可用：{t1_how}「{inm}」补足单兵续航或免控")
        short_notes.append(f"{t1_how}{inm}")
    elif has_item_evidence:
        delta -= 0.35
        reasons.append("⚠ 装备偏脆/不搭：现有散件合不出饮血/血手/泰坦/狂徒/振奋/日炎/离子，2-5 易断连胜")
        short_notes.append("⚠缺血量/续航装")

    if not has_unit_evidence and not has_item_evidence and not has_conflict:
        reasons.append("需有强单挑卡（贝蕾亚/斯维因/贾克斯/雷克顿/2★奥拉夫）+ 血量/护盾/续航装才建议拿")
        short_notes.append("看单兵与血量/续航装")

    fit_tag, fit_tone = None, None
    if has_conflict or delta <= -0.45:
        fit_tag, fit_tone = "慎拿·条件不足", "warn"
    elif delta >= 0.75:
        fit_tag, fit_tone = "天胡可拿", "gold"
    elif delta >= 0.25:
        fit_tag, fit_tone = "条件达标", "good"
    return round(delta, 2), reasons, short_notes, fit_tag, fit_tone


def _synth_gold_amount(augment_id) -> int | None:
    if isinstance(augment_id, str) and augment_id.startswith("SYNTH_GOLD_"):
        tail = augment_id[len("SYNTH_GOLD_"):]
        if tail.isdigit():
            return int(tail)
    return None


def _effective_augment_rating(catalog, augment_id, stage=None):
    amt = _synth_gold_amount(augment_id)
    if amt is not None:
        # Dynamic pure-gold cashout fallback cards (e.g. 获得21金币 / 获得28金币).
        tier = "S" if amt >= 30 else ("A" if amt >= 20 else "B")
        return {"tier": tier, "stage": stage or "通用", "provider": "动态金币保底", "category": None}
    return augment_rating(catalog, augment_id, stage)


def _augment_tags(catalog, augment_id):
    if _synth_gold_amount(augment_id) is not None:
        return {"econ"}
    raw_tiers = ((catalog.pack.get("raw") or {}).get("tiers") or {})
    inner = (raw_tiers.get("content") or {}).get("content") or {}
    tag_map = inner.get("tags") or raw_tiers.get("tags") or {}
    raw = tag_map.get(augment_id)
    if not isinstance(raw, str) or not raw.strip():
        return set()
    return {tok.strip().casefold() for tok in raw.split(",") if tok.strip()}


def _strip_html(text):
    return re.sub(r"<[^>]+>", " ", str(text or "")).strip()


def _infer_comp_pace(catalog, comp):
    text = " ".join(str(comp.get(k) or "") for k in ("pace_badge", "style", "guide_title", "tempo_note"))
    if any(k in text for k in ("5级", "6级", "1费", "2费", "1-Cost", "2-Cost", "低费")):
        return "low_reroll"
    if any(k in text for k in ("7级", "3费", "3-Cost")):
        return "mid_reroll"
    if any(k in text for k in ("速9", "升9", "9级", "Fast 9", "5-Cost")):
        return "fast9"
    if any(k in text for k in ("速8", "升8", "8级", "Fast 8", "4-Cost")):
        return "fast8"
    # Fallback: infer from primary carry cost & 3-star targets
    builds = comp.get("builds") or []
    primary = builds[0].get("unit") if builds else None
    stars3 = [u for u in (comp.get("position_units") or comp.get("final_units") or []) if u.get("stars") == 3]
    if primary and primary in catalog.entities.get("champions", {}):
        cost = int(catalog.entities["champions"][primary].get("cost") or 3)
        if cost <= 2 or len(stars3) >= 2:
            return "low_reroll"
        if cost == 3 and (stars3 or len(comp.get("units") or []) <= 8):
            return "mid_reroll"
        if cost >= 5:
            return "fast9"
        if cost == 4:
            return "fast8"
    return "flex"


def _infer_damage_profile(catalog, comp):
    builds = comp.get("builds") or []
    if not builds:
        return "hybrid"
    ad_score = 0
    ap_score = 0
    for b_idx, b in enumerate(builds[:3]):
        items = [catalog.name(iid) for iid in (b.get("items") or [])[:4] if iid]
        if not items:
            continue
        tank_hits = sum(1 for nm in items if any(k in nm for k in _TANK_ITEM_KEYWORDS))
        # Skip frontline tanks when inferring carry damage type
        if b_idx > 0 and tank_hits >= 2:
            continue
        weight = 2 if b_idx == 0 else 1
        for nm in items:
            if any(k in nm for k in _AD_ITEM_KEYWORDS):
                ad_score += 2 * weight
            elif any(k in nm for k in _AP_ITEM_KEYWORDS):
                ap_score += 2 * weight
    if ad_score >= ap_score + 2 and ad_score >= 4:
        return "ad"
    if ap_score >= ad_score + 2 and ap_score >= 4:
        return "ap"
    return "hybrid"


def _extract_comp_profile(catalog, comp, *, scan=None, bridge_academy=False):
    if not comp:
        return None
    preferred, required, bridged = _target_augment_sets(catalog, comp, bridge_academy=bridge_academy)
    unit_ids = list(dict.fromkeys(
        [u for u in (comp.get("units") or []) if u]
        + [u.get("id") for u in (comp.get("position_units") or comp.get("final_units") or []) if isinstance(u, dict) and u.get("id")]
    ))
    unit_names = {catalog.name(u) for u in unit_ids if u in catalog.entities.get("champions", {})}
    builds = comp.get("builds") or []
    primary_id = builds[0].get("unit") if builds else (unit_ids[0] if unit_ids else None)
    tank_id = builds[1].get("unit") if len(builds) > 1 else None

    trait_counts = {}
    core_traits = set()
    all_traits = set()
    try:
        ev = evaluate_board_traits(unit_ids)
        for row in (list(ev.get("non_unique_active") or []) + list(ev.get("unique_active") or [])):
            nm = row.get("name")
            if nm:
                trait_counts[nm] = max(trait_counts.get(nm, 0), int(row.get("count") or 1))
                core_traits.add(nm)
                all_traits.add(nm)
        for row in (ev.get("non_unique_pending") or []):
            nm = row.get("name")
            if nm:
                trait_counts[nm] = max(trait_counts.get(nm, 0), int(row.get("count") or 1))
                all_traits.add(nm)
    except Exception:
        pass
    for t in (comp.get("traits") or []):
        tname = t.get("name") if isinstance(t, dict) else str(t or "")
        if tname:
            trait_counts.setdefault(tname, 2)
            core_traits.add(tname)
            all_traits.add(tname)

    # Missing core items & components (deducting already-owned equipped + bench items/components from live scan)
    recipes = reference(catalog).get("recipes") or catalog.pack.get("recipes", {})
    held_finished = Counter()
    for key in ("equipped_items", "bench_equipped_items", "inventory_items", "inventory_finished_items", "manual_owned_items"):
        for iid in ((scan or {}).get(key) or []):
            if iid and "Component_" not in str(iid):
                held_finished[base_item_id(iid)] += 1
    held_parts = Counter({
        k: v for k, v in ((scan or {}).get("inventory_components") or {}).items()
        if isinstance(v, int) and v > 0
    })
    wanted_items = set()
    wanted_parts = Counter()
    primary_wanted_parts = Counter()
    rem_finished = Counter(held_finished)
    for b_idx, b in enumerate(builds[:2]):
        for iid in (b.get("items") or [])[:3]:
            if not iid or "Component_" in iid:
                continue
            bid = base_item_id(iid)
            if rem_finished[bid] > 0:
                rem_finished[bid] -= 1
                continue
            wanted_items.add(bid)
            rec = recipes.get(bid) or []
            if len(rec) == 2:
                wanted_parts.update(rec)
                if b_idx == 0:
                    primary_wanted_parts.update(rec)
    missing_parts = {p for p, c in (wanted_parts - held_parts).items() if c > 0}
    primary_missing_parts = {p for p, c in (primary_wanted_parts - held_parts).items() if c > 0}

    return {
        "id": str(comp.get("id") or ""),
        "name": comp.get("name") or "",
        "unit_ids": set(unit_ids),
        "unit_names": unit_names,
        "primary_id": primary_id,
        "tank_id": tank_id,
        "trait_counts": trait_counts,
        "core_traits": core_traits,
        "all_traits": all_traits,
        "pace": _infer_comp_pace(catalog, comp),
        "damage_profile": _infer_damage_profile(catalog, comp),
        "wanted_items": wanted_items,
        "missing_parts": missing_parts,
        "primary_missing_parts": primary_missing_parts,
        "preferred": preferred,
        "required": required,
        "bridged": bridged,
    }


def _analyze_augment(catalog, augment_id):
    synth_gold = _synth_gold_amount(augment_id)
    if synth_gold is not None:
        return {
            "name": f"获得{synth_gold}金币",
            "desc": f"获得{synth_gold}金币",
            "tags": {"econ"},
            "linked_traits": [],
            "is_emblem_or_tour": False,
            "is_trait_specific": False,
            "is_burst_econ": synth_gold >= 18,
            "granted_items": [],
            "granted_parts": [],
            "granted_units": [],
            "damage_bias": "neutral",
            "pace_bias": "fast_level" if synth_gold >= 20 else "neutral",
            "is_reroll": False,
            "is_fast_level": synth_gold >= 20,
        }
    entry = catalog.entities.get("augments", {}).get(augment_id) or {}
    name = entry.get("name") or catalog.name(augment_id)
    desc = _strip_html(entry.get("description") or "")
    tags = set(_augment_tags(catalog, augment_id))
    # Backfill missing tags for untagged combat duo augments (e.g. DA_19_HundredPercentChanceOfSlay)
    if not tags and any(w in desc for w in ("攻击速度", "法术强度", "攻击力", "护盾", "治疗", "伤害", "每次攻击", "暴击")):
        tags.add("combat")
    brackets = [b.strip() for b in re.findall(r"【([^】]+)】", desc) if b.strip()]

    # 1. Detect linked S19 traits from brackets + title
    trait_names = [
        info["name"] for info in catalog.entities.get("traits", {}).values()
        if info.get("name")
    ]
    trait_names.sort(key=len, reverse=True)
    linked_traits = []

    def _add_trait(tn):
        if tn and tn not in linked_traits:
            linked_traits.append(tn)

    for tok in brackets:
        cleaned = re.sub(r"^\(\d+\)", "", tok).strip()
        cleaned_no_emb = re.sub(r"(纹章|转职)$", "", cleaned).strip()
        for tn in trait_names:
            if cleaned == tn or cleaned_no_emb == tn:
                _add_trait(tn)
                break
    # Check title patterns like 「法师之环」「K/DA之冕」「棱彩巡演：心之钢」
    if any(k in name for k in ("之环", "之冕", "纹章", "转职", "棱彩巡演")):
        for tn in trait_names:
            if tn in name:
                _add_trait(tn)
                break
    # Fallback for trait-tagged augments whose description mentions a trait name inside 【...】 or text
    if "trait" in tags and not linked_traits:
        for tn in trait_names:
            if len(tn) >= 2 and tn in desc:
                _add_trait(tn)

    # 2. Detect granted non-emblem items & components & units from 【...】
    granted_items = []
    granted_parts = []
    granted_units = []
    for tok in brackets:
        if tok.endswith(("纹章", "转职")):
            continue
        iid = catalog.resolve(tok, "items")
        if iid:
            if "Component_" in iid:
                if iid not in granted_parts:
                    granted_parts.append(iid)
            else:
                bid = base_item_id(iid)
                if bid not in granted_items:
                    granted_items.append(bid)
            continue
        uid = catalog.resolve(tok, "champions")
        if uid and uid not in granted_units:
            granted_units.append(uid)

    # 1b. Infer trait exclusivity from trait-prefixed augment IDs & shared traits of granted units
    id_matched_trait = False
    if not linked_traits:
        for tid, tinfo in (catalog.entities.get("traits") or {}).items():
            tn = tinfo.get("name")
            if tid and tn and augment_id.startswith(f"{tid}_"):
                _add_trait(tn)
                id_matched_trait = True
    if not linked_traits and ("trait" in tags or "CombatAugment" in augment_id):
        if "Classical19" in augment_id:
            _add_trait("古典乐")
            id_matched_trait = True
        elif len(granted_units) >= 2:
            # Intersect non-unique traits across all granted champions (e.g. Katarina + Renata -> 古典乐)
            from .s19_mechanics import load_s19_mechanics
            c_mech = (load_s19_mechanics() or {}).get("champions") or {}
            sets = [set((c_mech.get(uid) or {}).get("traits") or ()) for uid in granted_units]
            if sets and all(sets):
                common = sorted(set.intersection(*sets))
                for tn in common:
                    _add_trait(tn)
                    id_matched_trait = True

    is_emblem_or_tour = any(k in name for k in ("之环", "之冕", "纹章", "转职", "棱彩巡演")) or any(
        b.endswith(("纹章", "转职")) for b in brackets
    )
    is_trait_specific = bool(linked_traits) and ("trait" in tags or is_emblem_or_tour or id_matched_trait)

    # 2b. Distinguish immediate burst econ, duplicators, instant free rerolls, +1 team size crowns,
    #     random-craft smiths, anti-3-star deals, and high-risk HP-drain/double-damage augments.
    im_gold = [int(m) for m in re.findall(r"(?:立刻|立即)?获得\s*(\d+)\s*金币", desc)]
    pr_gold = [int(m) for m in re.findall(r"每回合[^。；\n]{0,16}获得\s*(\d+)\s*金币", desc)]
    im_xp = [int(m) for m in re.findall(r"获得\s*(\d+)\s*经验", desc)]
    im_rolls = [int(m) for m in re.findall(r"(?:立刻|立即)?获得\s*(\d+)\s*次免费(?:商店)?刷新", desc)]
    val_units = [int(m) for m in re.findall(r"价值\s*(\d+)\s*金币的", desc)]
    forbids_3star = ("不能再将弈子升至3星" in desc) or (augment_id == "DA_DuplicatorDeal")
    has_duplicator = ("复制器" in desc) and not forbids_3star
    dup_count = sum(int(m) for m in re.findall(r"(\d+)\s*个【(?:次级|微型)?英雄复制器】", desc))
    if has_duplicator and dup_count == 0:
        dup_count = 1
    is_instant_reroll = bool(im_rolls and max(im_rolls) >= 8)
    is_team_size = any(w in desc for w in ("最大队伍规模", "金铲铲冠冕", "金锅铲冠冕"))
    is_hp_risk = any(w in desc for w in ("2倍的玩家伤害", "双倍伤害", "消耗玩家生命值", "生命值来购买"))
    is_random_craft = bool(re.search(r"由【[^】]+】合成的随机成装", desc))
    is_burst_econ = bool(
        (
            "econ" in tags
            and (
                (im_gold and max(im_gold) >= 18)
                or (pr_gold and max(pr_gold) >= 5)
                or (im_xp and max(im_xp) >= 20)
                or (val_units and max(val_units) >= 16)
                or is_instant_reroll
                or has_duplicator
                or forbids_3star
                or any(k in name for k in ("摇钱树", "投资++", "投资+", "对冲基金", "四喜临门", "扩展包++", "扩展包+"))
            )
        )
        or has_duplicator
        or is_instant_reroll
    )

    # 3. Damage bias (AD vs AP) — only when clearly one-sided
    combined = f"{name} {desc}"
    has_ad = any(w in combined for w in _AD_AUG_WORDS)
    has_ap = any(w in combined for w in _AP_AUG_WORDS)
    if has_ad and not has_ap:
        damage_bias = "ad"
    elif has_ap and not has_ad:
        damage_bias = "ap"
    else:
        damage_bias = "neutral"

    # 4. Pace bias (low-cost reroll vs fast 8/9 leveling)
    has_reroll = any(w in combined for w in _REROLL_AUG_WORDS)
    has_fast = any(w in combined for w in _FAST_LEVEL_AUG_WORDS)
    if forbids_3star:
        # e.g. DA_DuplicatorDeal ("3 Champion Duplicators, cannot star up to 3★"): Fast 8/9 god-tier, NEVER reroll!
        pace_bias = "fast_level"
    elif has_reroll and not has_fast:
        pace_bias = "reroll"
    elif has_fast and not has_reroll:
        pace_bias = "fast_level"
    else:
        pace_bias = "neutral"

    return {
        "name": name,
        "desc": desc,
        "tags": tags,
        "linked_traits": linked_traits,
        "is_trait_specific": is_trait_specific,
        "is_emblem_or_tour": is_emblem_or_tour,
        "granted_items": granted_items,
        "granted_parts": granted_parts,
        "granted_units": granted_units,
        "damage_bias": damage_bias,
        "pace_bias": pace_bias,
        "is_burst_econ": is_burst_econ,
        "has_duplicator": has_duplicator,
        "dup_count": dup_count,
        "forbids_3star": forbids_3star,
        "is_instant_reroll": is_instant_reroll,
        "is_team_size": is_team_size,
        "is_hp_risk": is_hp_risk,
        "is_random_craft": is_random_craft,
    }


_JEWELED_LOTUS_IDS = frozenset({"DA_JeweledLotus_I", "DA_JeweledLotus_II"})
_SPELL_CRIT_ITEMS = ("DA_InfinityEdge", "DA_JeweledGauntlet")


def _evaluate_jeweled_lotus(catalog, augment_id, scan, profile=None):
    """Detect IE/JG overlap dilution and single-carry limitations for Jeweled Lotus I/II."""
    is_gold = (augment_id == "DA_JeweledLotus_I")
    delta = 0.0
    reasons = []
    short_notes = []
    fit_tag, fit_tone = None, None

    overlap = []
    if isinstance(scan, dict):
        ignored = {base_item_id(x) for x in (scan.get("manual_ignored_items") or ()) if x}
        held_finished = {
            base_item_id(x) for x in (
                list(scan.get("equipped_items") or [])
                + list(scan.get("bench_equipped_items") or [])
                + list(scan.get("inventory_items") or [])
                + list(scan.get("manual_owned_items") or [])
            )
            if x and "Component_" not in str(x) and base_item_id(x) not in ignored
        }
        overlap = [iid for iid in _SPELL_CRIT_ITEMS if iid in held_finished]

    if overlap:
        names = " / ".join(catalog.name(iid) for iid in overlap)
        delta -= 0.95 if is_gold else 0.70
        reasons.append(f"⚠ 已有「{names}」：技能暴击重叠仅转 10% 暴伤，珠光战力收益大幅稀释，慎选")
        short_notes.append(f"⚠已有{names}·收益稀释")
        fit_tag, fit_tone = "收益稀释", "warn"
    else:
        wanted = set((profile or {}).get("wanted_items") or ())
        if profile and profile.get("pace") == "low_reroll":
            delta -= 0.30 if is_gold else 0.15
            reasons.append("单核低费赌狗对「全队技能暴击」利用率偏低，且无坦度回复")
            short_notes.append("单核利用率偏低")
        elif profile and "DA_GuinsoosRageblade" in wanted and not (wanted & set(_SPELL_CRIT_ITEMS)):
            delta -= 0.25 if is_gold else 0.10
            reasons.append("偏平A攻速主C对技能暴击收益一般，可优先看攻速/坦度类海克斯")
            short_notes.append("平A核收益一般")
        else:
            reasons.append("尚未合无尽/法爆：拿后可省下暴击装备格，主C直接做帽子/大天使/青龙刀等纯面板装")
            short_notes.append("省无尽/法爆格·多核强")

    return round(delta, 2), reasons, short_notes, fit_tag, fit_tone


def _extract_pool_profile(catalog, allowed_comps) -> dict | None:
    """Summarize the user's enabled Comp Pool (comp IDs, core/all traits, hero units, fast8/9 ratio)."""
    if not catalog or not allowed_comps:
        return None
    pool_ids = {str(cid) for cid in allowed_comps if cid}
    if not pool_ids:
        return None
    all_traits: set[str] = set()
    hero_units: set[str] = set()
    bridged_ids: set[str] = set(pool_ids)
    fast_cnt = 0
    total_cnt = 0
    for cid in pool_ids:
        comp = find_comp(catalog, cid)
        if not comp:
            continue
        total_cnt += 1
        pace = _infer_comp_pace(catalog, comp)
        if pace in ("fast8", "fast9"):
            fast_cnt += 1
        for t in (comp.get("traits") or ()):
            tid = t.get("id") if isinstance(t, dict) else t
            tnm = catalog.name(tid) if tid else None
            if tnm:
                all_traits.add(tnm)
        # Also infer traits from roster units so trait matching is 100% complete across providers
        from .s19_mechanics import load_s19_mechanics
        mech = load_s19_mechanics()
        champs_m = mech.get("champions") or {}
        traits_m = mech.get("traits") or {}
        trait_counts: dict[str, int] = {}
        for u in (comp.get("units") or ()):
            uid = u.get("id") if isinstance(u, dict) else u
            if not uid:
                continue
            unm = catalog.name(uid)
            if unm:
                hero_units.add(unm)
            for tid in ((champs_m.get(uid) or {}).get("traits") or ()):
                tinfo = traits_m.get(tid) or {}
                if tinfo.get("name"):
                    trait_counts[tinfo["name"]] = trait_counts.get(tinfo["name"], 0) + 1
        for tnm, cnt in trait_counts.items():
            if cnt >= 2:
                all_traits.add(tnm)
        # Include bridged Academy guide ID if present
        if comp.get("provider") != "TFT Academy":
            try:
                from .comp_library import CompLibrary
                lib = CompLibrary(catalog, "metatft")
                if str(comp["id"]) in lib.comps:
                    rel = lib.details(str(comp["id"])).get("related_academy")
                    if rel and rel.get("id"):
                        bridged_ids.add(str(rel["id"]))
            except Exception:
                pass
    if total_cnt == 0:
        return None
    return {
        "pool_ids": bridged_ids,
        "pool_traits": all_traits,
        "hero_units": hero_units,
        "fast_ratio": fast_cnt / total_cnt,
        "count": total_cnt,
    }


def score_augment_for_comp(
    catalog,
    augment_id,
    profile,
    *,
    stage=None,
    owned_augments=None,
    unlocks=None,
    scan=None,
    pool_profile=None,
):
    """Compute transparent comp-aware score adjustment, fit tag, and concise Chinese reasons."""
    feat = _analyze_augment(catalog, augment_id)
    delta = 0.0
    reasons = []
    short_notes = []
    tags = feat["tags"]
    pure_econ = ("econ" in tags) and not (tags & {"combat", "items", "trait"})

    # Special pre-condition rules:
    # 1) "独自升级" (DA_SoloLeveling): 2-1 carrier + craftable tank/sustain items + low-reroll conflict
    # 2) "珠光莲花 I/II" (DA_JeweledLotus_*): IE/JG spell-crit overlap dilution warning
    solo_tag, solo_tone = None, None
    if augment_id == "DA_SoloLeveling":
        s_delta, s_reasons, s_notes, solo_tag, solo_tone = _evaluate_solo_leveling(catalog, scan, profile)
        delta += s_delta
        reasons.extend(s_reasons)
        short_notes.extend(s_notes)
    elif augment_id in _JEWELED_LOTUS_IDS:
        j_delta, j_reasons, j_notes, solo_tag, solo_tone = _evaluate_jeweled_lotus(catalog, augment_id, scan, profile)
        delta += j_delta
        reasons.extend(j_reasons)
        short_notes.extend(j_notes)

    if profile:
        related = augment_id in profile["preferred"]
        essential = augment_id in profile["required"]
        if essential:
            delta += 1.6
            reasons.append("目标阵容标注的特殊强化条件；拿到后才支持该条路线")
            short_notes.append("目标必拿条件")
        elif related:
            delta += 0.85
            reasons.append(
                f"相近 Academy 攻略（{profile['bridged']}）推荐强化"
                if profile["bridged"]
                else "TFT Academy 将其列入目标阵容的相关强化"
            )
            short_notes.append("攻略推荐")

        # 1. Trait & emblem alignment / mismatch
        if feat["is_trait_specific"]:
            matched_core = [t for t in feat["linked_traits"] if t in profile["core_traits"]]
            matched_splash = [t for t in feat["linked_traits"] if t in profile["all_traits"] and t not in matched_core]
            if matched_core:
                bonus = 0.45 if (related or essential) else 1.15
                delta += bonus
                t_lbl = "、".join(matched_core[:2])
                reasons.append(f"契合目标阵容核心羁绊「{t_lbl}」")
                short_notes.append(f"契合「{t_lbl}」")
            elif matched_splash:
                bonus = 0.2 if (related or essential) else 0.45
                delta += bonus
                t_lbl = "、".join(matched_splash[:2])
                reasons.append(f"可补足目标阵容外挂羁绊「{t_lbl}」")
                short_notes.append(f"可补「{t_lbl}」")
            elif not essential and not related:
                # Off-trait emblem / trait-exclusive augment does NOT fit the active comp!
                delta -= 1.60
                t_lbl = "、".join(feat["linked_traits"][:2])
                reasons.append(f"⚠ 羁绊不符：属于「{t_lbl}」体系，与当前「{profile['name']}」不搭")
                short_notes.append(f"⚠「{t_lbl}」与当前阵不搭")

        # 2. Hero augment unlock conflict when already locked into a different comp
        if unlocks and not essential:
            if str(unlocks.get("id")) != profile["id"]:
                delta -= 0.75
                label = f"「{unlocks['unit']}」专属" if unlocks.get("unit") else unlocks["name"]
                reasons.append(f"⚠ 英雄专属强化与当前方向冲突（仅在准备换阵走{label}时选）")
                short_notes.append(f"换阵走{label}才拿")

        # 3. Pace / archetype synergy (Reroll vs Fast 8/9)
        pace = profile["pace"]
        if pace in ("low_reroll", "mid_reroll"):
            if feat.get("forbids_3star"):
                delta -= 1.45
                reasons.append("⚠ 禁止将弈子升至 3 星，与赌狗追三路线完全冲突")
                short_notes.insert(0, "⚠禁升3星·赌狗勿拿")
            elif feat.get("has_duplicator"):
                dup_boost = 0.80 if (feat.get("dup_count", 1) >= 2) else 0.55
                delta += dup_boost
                reasons.append("★ 复制器直冲三星核心：当回合即可转化为三星质变战力")
                short_notes.append("复制器追三质变")
            elif feat["pace_bias"] == "reroll":
                delta += 0.55
                reasons.append("契合赌狗节奏：加速追出三星核心")
                short_notes.append("契合赌狗追三")
            elif feat["pace_bias"] == "fast_level" and pace == "low_reroll":
                delta -= 0.55
                reasons.append("偏高费速人口收益，与低费赌狗节奏偏离")
                short_notes.append("偏速人口·与赌狗不搭")
        elif pace in ("fast8", "fast9"):
            cur_hp_early = scan.get("hp") if isinstance(scan, dict) else None
            low_hp_early = bool(isinstance(cur_hp_early, int) and 1 <= cur_hp_early <= 35 and stage in ("3-2", "4-2"))
            if feat.get("forbids_3star"):
                delta += 0.85
                reasons.append("★ 3个大复制器直追二星四/五费核心，高费运营绝配（无需追三无副作用）")
                short_notes.append("大复制器追二星高费")
            elif (feat["pace_bias"] == "fast_level" or (pure_econ and stage in ("2-1", "3-2", None))) and not (
                low_hp_early and pure_econ and not feat.get("is_burst_econ")
            ):
                if pace == "fast9":
                    delta += 0.95 if stage in ("2-1", None) else 0.70
                    reasons.append("速9体系刚需经济/经验：加速拉 9 找五费核心")
                    short_notes.append("速9刚需经济")
                else:
                    delta += 0.65 if stage in ("2-1", None) else 0.50
                    reasons.append("契合速8运营：提速升 8 找四费核心")
                    short_notes.append("契合速8运营")
            elif feat["pace_bias"] == "reroll" and any(w in feat["desc"] for w in ("1费", "2费", "3星")):
                delta -= 0.60
                reasons.append("偏低费赌狗追三，与高费运营节奏不符")
                short_notes.append("偏低费赌狗·不搭")

        # 4. Damage profile alignment (AD vs AP)
        dmg = profile["damage_profile"]
        dmg_conflict = False
        if dmg == "ad" and feat["damage_bias"] == "ad":
            delta += 0.40
            reasons.append("契合物理/攻速主C输出曲线")
            short_notes.append("契合物理主C")
        elif dmg == "ad" and feat["damage_bias"] == "ap" and not (related or essential):
            delta -= 0.65
            dmg_conflict = True
            reasons.append("偏法强/法力增益，与物理主C契合度较低")
            short_notes.append("偏法系·与物理主C不搭")
        elif dmg == "ap" and feat["damage_bias"] == "ap":
            delta += 0.40
            reasons.append("契合法系/回蓝主C输出曲线")
            short_notes.append("契合法系主C")
        elif dmg == "ap" and feat["damage_bias"] == "ad" and not (related or essential):
            delta -= 0.65
            dmg_conflict = True
            reasons.append("偏物理/攻速增益，与法系主C契合度较低")
            short_notes.append("偏物理·与法系主C不搭")

        # 5. Direct core item / component / champion grants
        if not dmg_conflict:
            hit_items = [iid for iid in feat["granted_items"] if iid in profile["wanted_items"]]
            if hit_items:
                delta += 0.50
                inm = catalog.name(hit_items[0])
                reasons.append(f"直接赠送核心需求成装「{inm}」")
                short_notes.append(f"送核心装「{inm}」")
            else:
                hit_parts = [pid for pid in feat["granted_parts"] if pid in profile["missing_parts"]]
                if hit_parts:
                    pnm = catalog.name(hit_parts[0])
                    if feat.get("is_random_craft"):
                        primary_hit = any(pid in (profile.get("primary_missing_parts") or set()) for pid in hit_parts)
                        if primary_hit:
                            delta += 0.15
                            reasons.append(f"随机「{pnm}」系成装，有机会补主C缺件")
                            short_notes.append(f"随机{pnm}系成装")
                        else:
                            delta += 0.05
                            reasons.append(f"随机「{pnm}」系成装（偏补副C/功能装）")
                            short_notes.append(f"补副C随机{pnm}装")
                    else:
                        delta += 0.25
                        reasons.append(f"直接补齐核心散件「{pnm}」")
                        short_notes.append(f"补散件「{pnm}」")
        hit_units = [uid for uid in feat["granted_units"] if uid in profile["unit_ids"]]
        if hit_units and not feat["is_trait_specific"]:
            delta += 0.20
            unm = catalog.name(hit_units[0])
            reasons.append(f"附赠体系棋子「{unm}」")

    # Comp-Pool guard when NOT locked into a single comp yet:
    # If user enabled a fixed Comp Pool, strongly pass Hero Augments & single-trait augments outside their pool!
    if not profile and pool_profile:
        if unlocks:
            u_id = str(unlocks.get("id") or "")
            u_unit = str(unlocks.get("unit") or "")
            in_pool = (u_id in pool_profile["pool_ids"]) or (u_unit and u_unit in pool_profile["hero_units"] and any(u_unit in (find_comp(catalog, cid) or {}).get("name", "") for cid in pool_profile["pool_ids"]))
            if not in_pool:
                delta -= 1.75
                label = f"「{u_unit}」专属" if u_unit else f"「{unlocks.get('name', '')}」"
                reasons.append(f"⚠ {label}不在你的常用推荐池内（建议直接跳过，避免拿完池内无匹配阵容）")
                short_notes.insert(0, "不在推荐池·跳过")
                solo_tag, solo_tone = "不在推荐池", "warn"
        elif feat["is_trait_specific"] and feat["linked_traits"]:
            if not any(t in pool_profile["pool_traits"] for t in feat["linked_traits"]):
                delta -= 1.50
                t_lbl = "、".join(feat["linked_traits"][:2])
                reasons.append(f"⚠ 「{t_lbl}」体系不在你的常用推荐池内（建议跳过）")
                short_notes.insert(0, "不在推荐池·跳过")
                solo_tag, solo_tone = "不在推荐池", "warn"

    # 6. Stage, HP & owned-augment Econ vs Combat balance (applies both locked and unlocked!)
    cur_hp = scan.get("hp") if isinstance(scan, dict) else None
    low_hp_emergency = bool(isinstance(cur_hp, int) and 1 <= cur_hp <= 35 and stage in ("3-2", "4-2"))
    is_immediate_power_econ = bool(feat.get("has_duplicator") or feat.get("is_instant_reroll") or feat.get("forbids_3star"))
    is_econ_or_xp = bool(
        (pure_econ or feat.get("pace_bias") == "fast_level" or ("econ" in tags and "combat" not in tags))
        and not feat.get("is_team_size")
    )
    if low_hp_emergency:
        if feat.get("is_hp_risk"):
            delta -= 0.85
            reasons.append(f"⚠️ 血量告急(HP {cur_hp})：高风险双倍扣血/卖血类海克斯极易暴毙，强烈慎拿")
            short_notes.insert(0, "⚠残血慎拿·易暴毙")
        elif "combat" in tags or "items" in tags or feat.get("is_team_size"):
            delta += 0.55
            reasons.append(f"🩸 血量告急(HP {cur_hp})：优先即战力/成装/人口锁血苟分")
            short_notes.insert(0, "残血·优先即战力")
        elif is_immediate_power_econ:
            delta += 0.25
            reasons.append(f"🩸 血量告急(HP {cur_hp})：复制器/立刻免费刷新可当回合 D 出星级锁血")
            short_notes.insert(0, "残血·当回合追星锁血")
        elif pure_econ and not feat.get("is_burst_econ"):
            delta -= 0.75
            reasons.append(f"⚠️ 血量告急(HP {cur_hp})：慎拿慢热型经济，避免来不及兑现直接出局")
            short_notes.insert(0, "残血·慎拿慢经济")

    # Unlocked 2-1 econ baseline: avoid blindly recommending Combat-Combat-Combat before comp lock!
    if not profile and stage in ("2-1", None) and is_econ_or_xp and not low_hp_emergency and solo_tone != "warn":
        if pool_profile and pool_profile.get("fast_ratio", 0.0) >= 0.5:
            delta += 0.70
            reasons.append("你的推荐池以速8/速9运营为主，2-1 拿经济/经验海克斯更易拉高人口")
            short_notes.append("池偏运营·拿经济")
        else:
            delta += 0.35
            reasons.append("2-1 优质经济/经验开局，能大幅提升中后期运营与换阵上限")
            short_notes.append("2-1 优质经济开局")

    if profile or owned_augments:
        owned_econ = 0
        owned_combat = 0
        for aid in (owned_augments or ()):
            otags = _augment_tags(catalog, aid)
            ofeat = _analyze_augment(catalog, aid)
            # Crown / +1 team size augments (e.g. DA_Royalties) grant immediate board power, not pure passive econ!
            if ofeat.get("is_team_size"):
                owned_combat += 1
            elif ("econ" in otags and "combat" not in otags) or ofeat.get("pace_bias") == "fast_level":
                owned_econ += 1
            elif "combat" in otags:
                owned_combat += 1
        cur_lv = scan.get("level") if isinstance(scan, dict) else None
        comp_pace = profile.get("pace") if profile else None
        if stage == "4-2":
            if "combat" in tags or feat.get("is_team_size"):
                if not (low_hp_emergency and feat.get("is_hp_risk")):
                    delta += 0.30
                    reasons.append("4-2 决战阶段优先补即战力/人口上限")
                    if not short_notes:
                        short_notes.append("4-2 战力补强")
            elif pure_econ and not low_hp_emergency:
                if is_immediate_power_econ:
                    # Duplicators & instant 8+ free rerolls convert immediately into 2★/3★ combat power at 4-2!
                    if feat.get("has_duplicator") and comp_pace in ("low_reroll", "mid_reroll"):
                        delta += 0.25
                        reasons.append("4-2 复制器可当回合直接追出三星锁血，不属于慢热经济")
                        short_notes.append("4-2 复制器即时质变")
                    elif feat.get("forbids_3star") and comp_pace in ("fast8", "fast9"):
                        delta += 0.25
                        reasons.append("4-2 大复制器立刻捏出二星四/五费，即战力拉满")
                    elif feat.get("is_instant_reroll"):
                        delta += 0.15
                        reasons.append("4-2 立刻大量免费刷新可直接补齐核心二/三星")
                        short_notes.append("4-2 立刻D牌质变")
                elif owned_econ == 0 and (feat.get("is_burst_econ") or feat.get("pace_bias") == "fast_level") and (
                    comp_pace in ("fast8", "fast9") or (isinstance(cur_lv, int) and cur_lv <= 7)
                ):
                    delta += 0.65 if comp_pace == "fast9" else 0.45
                    reasons.append("当前 0 经济海克斯且需拉高人口，4-2 即时/高现金流经济能直接提供升人口与 D 牌启动资金")
                    short_notes.append("0经济·补高费启动金")
                elif owned_econ == 0 and feat.get("is_burst_econ"):
                    delta += 0.15
                    reasons.append("当前 0 经济海克斯，4-2 即时/高现金流经济可直接提速成型")
                    short_notes.append("0经济·即时现金流")
                elif owned_econ == 0 and comp_pace in ("fast8", "fast9") and isinstance(cur_lv, int) and cur_lv <= 7:
                    delta -= 0.10
                    reasons.append("4-2 仍需拉人口，慢热型经济收益略偏晚")
                    short_notes.append("4-2 经济偏慢")
                else:
                    delta -= 0.45
                    reasons.append("4-2 阶段纯经济类收益偏晚")
                    short_notes.append("4-2 纯经济偏晚")
        if owned_econ >= 1:
            if pure_econ and not is_immediate_power_econ:
                delta -= 0.55
                reasons.append("已拿过经济海克斯，避免连续经济导致中后期战力不足")
                short_notes.append("已有经济·慎叠")
            elif ("combat" in tags or feat.get("is_team_size")) and not (low_hp_emergency and feat.get("is_hp_risk")):
                delta += 0.30
                reasons.append("已有经济海克斯，本轮补战力更均衡")
                if not short_notes:
                    short_notes.append("补足战力")
        elif owned_econ == 0 and stage in ("3-2", None) and not low_hp_emergency:
            if is_econ_or_xp and comp_pace == "fast9":
                boost = 0.85 if owned_combat >= 1 else 0.45
                delta += boost
                reasons.append("速9阵容前两轮 0 经济极难上 9，本轮强烈建议补经济/经验海克斯")
                short_notes.insert(0, "0经济速9·必补经济")
            elif is_econ_or_xp and comp_pace == "fast8" and owned_combat >= 1:
                delta += 0.55
                reasons.append("速8阵容 2-1 已拿战力，3-2 补经济/升级海克斯可大幅提速上 8 启动")
                short_notes.insert(0, "0经济速8·补启动金")
            elif owned_combat >= 1 and is_econ_or_xp:
                boost = 0.70 if (pool_profile and pool_profile.get("fast_ratio", 0.0) >= 0.5) else 0.55
                delta += boost
                reasons.append("2-1 已拿战力海克斯，3-2 补经济/经验可避免后期拉不上人口")
                short_notes.insert(0, "0经济·3-2补经济")

    delta = round(max(-2.2, min(2.2, delta)), 2)
    fit_tag, fit_tone = solo_tag, solo_tone
    if profile and fit_tag is None:
        if augment_id in profile["required"]:
            fit_tag, fit_tone = "核心必拿", "gold"
        elif delta >= 0.80:
            fit_tag, fit_tone = "极配阵容", "good"
        elif delta >= 0.25:
            fit_tag, fit_tone = "适配阵容", "good"
        elif delta <= -0.50:
            fit_tag, fit_tone = "与阵不搭", "warn"

    return {
        "delta": delta,
        "reasons": reasons,
        "fit_tag": fit_tag,
        "fit_tone": fit_tone,
        "fit_summary": " · ".join(short_notes[:2]) if short_notes else None,
        "features": feat,
    }


def _target_comps(catalog):
    # Explicit targets retain their source ID, even when the default rankings
    # use Academy. Never substitute a similar guide for a MetaTFT target.
    yield from load_custom_comps(season=catalog.season if catalog else None)
    yield from reference(catalog).get("comps", [])
    yield from catalog.pack.get("comps", [])


def comp_choices(catalog):
    choices = []
    for comp in _target_comps(catalog):
        units = " / ".join(catalog.name(build["unit"]) for build in comp.get("builds", [])[:3])
        label = " · ".join(filter(None, (comp["name"], units, comp.get("provider", "MetaTFT"))))
        choices.append((str(comp["id"]), label))
    return choices


def find_comp(catalog, identifier):
    if identifier is None:
        return None
    identifier = str(identifier)
    return next((comp for comp in _target_comps(catalog) if str(comp["id"]) == identifier), None)


def component_plan(catalog, identifier, owned=None, carriers=None):
    """Count the source example exactly, including duplicate completed items."""
    comp = find_comp(catalog, identifier)
    if not comp:
        raise ValueError("该阵容不在当前赛季资料中")
    owned = owned or {}
    if any(key not in catalog.entities["items"] or type(value) is not int or not 0 <= value <= 99 for key, value in owned.items()):
        raise ValueError("已有散件数量应为0–99的整数")
    recipes = reference(catalog).get("recipes") or catalog.pack.get("recipes", {})
    needed, item_counts, unknown = Counter(), Counter(), []
    for build in comp.get("builds", []):
        if carriers is not None and build["unit"] not in carriers:
            continue
        for item in build.get("items", []):
            item_counts[item] += 1
            recipe = recipes.get(item)
            if not recipe or len(recipe) != 2:
                unknown.append({"unit": build["unit"], "item": item})
            else:
                needed.update(recipe)
    missing = needed - Counter(owned)
    return {"required": dict(needed), "missing": dict(missing), "items": dict(item_counts), "unknown": unknown,
            "source": "TFT Academy" if reference(catalog).get("recipes") else catalog.pack.get("recipe_source", "本地配方资料"),
            "notice": "按勾选携带者的来源示例计算；各装备方案可能共享散件，重复装备计入多份，不要求照搬整套配装。"}


def positioning(catalog, identifier):
    comp = find_comp(catalog, identifier)
    if not comp:
        return {"cells": [], "unplaced": [], "duplicates": []}
    cells, unplaced, seen, duplicates = [], [], set(), []
    units = comp.get("position_units", comp.get("final_units", []))
    for unit in units:
        index = unit.get("board_index")
        identifier = unit.get("id")
        row = {**unit, "name": catalog.name(identifier) if identifier else unit.get("source_id", "未映射单位")}
        if type(index) is not int or not 0 <= index < 28:
            unplaced.append(row)
        elif index in seen:
            duplicates.append(row)
        else:
            seen.add(index)
            cells.append({**row, "row": index // 7, "column": index % 7})
    return {"cells": cells, "unplaced": unplaced, "duplicates": duplicates,
            "source_url": comp.get("source_url"), "notice": "上方朝向敌方；按原站格号展示我方4行×7列示例，临场需根据对手调整。"}


def augment_search(catalog, query="", stage=None, target=None, limit=120, *,
                   bridge_academy=True, scan=None, owned_augments=None):
    comp = find_comp(catalog, target)
    direct_preferred = set((comp or {}).get("recommended_augments", [])) | set((comp or {}).get("required_augments", []))
    profile = _extract_comp_profile(catalog, comp, scan=scan, bridge_academy=bridge_academy) if comp else None
    terms = [normalized(term) for term in query.split() if normalized(term)]
    tier_map = {"S": 4.0, "A": 3.0, "B": 2.0, "C": 1.0, "D": 0.0}
    rows = []
    for identifier, entry in catalog.entities["augments"].items():
        description = re.sub(r"<[^>]+>", "", entry.get("description", ""))
        aliases = getattr(catalog, 'tw_names', {}).get('augments', {}).get(identifier, ())
        tw_description = re.sub(r'<[^>]+>', '', catalog.tw_descriptions.get(identifier, ''))
        haystack = normalized(' '.join([entry['name'], description, tw_description, *aliases]))
        if not all(term in haystack for term in terms):
            continue
        rating = augment_rating(catalog, identifier, stage)
        base = tier_map.get(rating.get("tier"), 0.0)
        adj = score_augment_for_comp(
            catalog, identifier, profile, stage=stage, owned_augments=owned_augments, scan=scan,
        ) if (profile or owned_augments or scan) else {"delta": 0.0, "fit_tag": None, "fit_tone": None, "fit_summary": None, "reasons": []}
        rows.append({
            "id": identifier,
            "name": catalog.display_name(identifier),
            "description": tw_description or description,
            "rating": rating,
            "related": identifier in direct_preferred,
            "comp_delta": adj["delta"],
            "fit_tag": adj["fit_tag"],
            "fit_tone": adj["fit_tone"],
            "fit_summary": adj["fit_summary"],
            "score": round(base + adj["delta"], 2) if rating else None,
        })
    if profile:
        return sorted(
            rows,
            key=lambda row: (
                -(row["score"] if row["score"] is not None else -9.0),
                not row["related"],
                row["name"],
            ),
        )[:limit]
    return sorted(
        rows,
        key=lambda row: (
            not row["related"],
            -{"S": 4, "A": 3, "B": 2, "C": 1}.get(row["rating"].get("tier"), 0),
            row["name"],
        ),
    )[:limit]


def hero_augment_unlock(catalog, augment_id):
    """Return the X-tier conditional comp unlocked by this augment, if any."""
    if not augment_id:
        return None
    for guide in reference(catalog).get("comps", []):
        if guide.get("tier") == "X" and augment_id in guide.get("required_augments", []):
            primary = guide["builds"][0].get("unit") if guide.get("builds") else None
            return {"id": str(guide["id"]), "name": translate_academy_name(guide, catalog, primary),
                    "unit": catalog.name(primary) if primary else "", "tier": "X"}
    return None


_PACE_CN_LABELS = {
    "fast9": "速9",
    "fast8": "速8",
    "reroll_1": "5级赌",
    "reroll_2": "6级赌",
    "reroll_12": "低费赌",
    "reroll_3": "7级赌",
}


def recommend_comps_for_special_augment(
    catalog,
    augment_id,
    feat=None,
    *,
    unlocks=None,
    allowed_comps=None,
    limit=2,
):
    """Recommend concrete target comps when picking a Prismatic Quest, Emblem/Circlet/Crown, Trait-Exclusive, or Hero Augment."""
    if not catalog or not augment_id:
        return []
    feat = feat if isinstance(feat, dict) else _analyze_augment(catalog, augment_id)
    linked_traits = list(feat.get("linked_traits") or ())
    is_special = bool(
        unlocks
        or feat.get("is_emblem_or_tour")
        or (feat.get("is_trait_specific") and linked_traits)
    )
    if not is_special:
        return []

    allowed_set = {str(cid) for cid in (allowed_comps or ()) if cid} if allowed_comps else None
    results = []
    seen_names = set()

    if unlocks and unlocks.get("name"):
        uid_c = str(unlocks.get("id") or "")
        in_pool = (allowed_set is None) or (uid_c in allowed_set)
        results.append({
            "id": uid_c,
            "name": unlocks["name"],
            "pace": "专属",
            "top4": None,
            "avg": None,
            "in_pool": in_pool,
        })
        seen_names.add(unlocks["name"])

    if linked_traits:
        from .s19_mechanics import load_s19_mechanics
        mech = load_s19_mechanics() or {}
        c_mech = mech.get("champions") or {}
        t_mech = mech.get("traits") or {}
        name_to_tids: dict[str, set[str]] = {}
        for tid, tinfo in t_mech.items():
            tn = tinfo.get("name")
            if tn:
                name_to_tids.setdefault(tn, set()).add(tid)
        for tid, tinfo in (catalog.entities.get("traits") or {}).items():
            tn = tinfo.get("name")
            if tn:
                name_to_tids.setdefault(tn, set()).add(tid)

        target_tids = set()
        for tn in linked_traits:
            target_tids.update(name_to_tids.get(tn, ()))

        scored = []
        # Prefer MetaTFT live comps (with top4/avg stats), plus custom comps if present
        all_comps = list(catalog.pack.get("comps", [])) + list(load_custom_comps(season=catalog.season))
        for comp in all_comps:
            cid = str(comp.get("id") or "")
            cname = str(comp.get("name") or "").strip()
            if not cid or not cname or cname in seen_names:
                continue
            units = [
                (u.get("id") if isinstance(u, dict) else u)
                for u in (comp.get("units") or ())
                if u
            ]
            name_hit = any(tn in cname for tn in linked_traits)
            trait_units = 0
            if target_tids:
                for uid in units:
                    ut = set((c_mech.get(uid) or {}).get("traits") or ())
                    if ut & target_tids:
                        trait_units += 1
            # Require either explicit trait name in comp title OR >=2 units sharing the linked trait.
            if not name_hit and trait_units < 2:
                continue
            # Also skip comps with weak 1-off mention unless title explicitly anchors the trait.
            if not name_hit and feat.get("is_emblem_or_tour") and trait_units < 3:
                continue

            top4 = comp.get("top4")
            avg = comp.get("avg")
            cnt = int(comp.get("count") or 0)
            in_pool = (allowed_set is None) or (cid in allowed_set)
            pace_key = _infer_comp_pace(catalog, comp)
            pace_lbl = _PACE_CN_LABELS.get(pace_key, "")
            # Ranking: pool match first (when pool active), then title match + trait depth, then top4 / avg.
            eff_avg = float(avg) if isinstance(avg, (int, float)) and avg > 0 else 4.45
            eff_top4 = float(top4) if isinstance(top4, (int, float)) else 0.50
            rank_key = (
                1 if (allowed_set is not None and in_pool) else 0,
                1 if name_hit else 0,
                min(trait_units, 6),
                round(eff_top4, 3),
                -round(eff_avg, 3),
                min(cnt, 50000),
            )
            scored.append((rank_key, {
                "id": cid,
                "name": cname,
                "pace": pace_lbl,
                "top4": eff_top4 if isinstance(top4, (int, float)) else None,
                "avg": eff_avg if isinstance(avg, (int, float)) else None,
                "in_pool": in_pool,
            }))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        for _, item in scored:
            if item["name"] in seen_names:
                continue
            seen_names.add(item["name"])
            results.append(item)
            if len(results) >= limit:
                break

        # Fallback to TFT Academy guides if MetaTFT returned nothing (e.g. brand-new or rare trait comp)
        if not results:
            for guide in reference(catalog).get("comps", []):
                gid = str(guide.get("id") or "")
                primary = guide["builds"][0].get("unit") if guide.get("builds") else None
                gname = translate_academy_name(guide, catalog, primary)
                if not gname or gname in seen_names:
                    continue
                if any(tn in gname for tn in linked_traits) or augment_id in (guide.get("required_augments") or ()) or augment_id in (guide.get("recommended_augments") or ()):
                    seen_names.add(gname)
                    results.append({
                        "id": gid,
                        "name": gname,
                        "pace": guide.get("tier") or "",
                        "top4": None,
                        "avg": None,
                        "in_pool": (allowed_set is None) or (gid in allowed_set),
                    })
                    if len(results) >= limit:
                        break

    return results[:limit]


def _format_recommended_comps_line(rec_comps: list[dict], *, has_pool: bool = False) -> str | None:
    if not rec_comps:
        return None
    parts = []
    for c in rec_comps[:2]:
        nm = c.get("name") or ""
        if not nm:
            continue
        meta = []
        if c.get("pace"):
            meta.append(c["pace"])
        if isinstance(c.get("top4"), (int, float)):
            meta.append(f"前四{c['top4']:.0%}")
        if has_pool and not c.get("in_pool"):
            meta.append("池外")
        suffix = f"（{' · '.join(meta)}）" if meta else ""
        parts.append(f"{nm}{suffix}")
    if not parts:
        return None
    return "🎯 推荐走：" + " / ".join(parts)


def _target_augment_sets(catalog, comp, *, bridge_academy=False):
    preferred = set((comp or {}).get("recommended_augments", []))
    required = set((comp or {}).get("required_augments", []))
    bridged = None
    if bridge_academy and comp and not preferred and not required and comp.get("provider") != "TFT Academy":
        from .comp_library import CompLibrary
        try:
            library = CompLibrary(catalog, "metatft")
            related = library.details(str(comp["id"])).get("related_academy") if str(comp["id"]) in library.comps else None
            if related:
                guide = find_comp(catalog, related["id"])
                if guide:
                    preferred = set(guide.get("recommended_augments", []))
                    required = set(guide.get("required_augments", []))
                    guide_primary = guide["builds"][0].get("unit") if guide.get("builds") else None
                    bridged = translate_academy_name(guide, catalog, guide_primary)
        except (KeyError, ValueError):
            pass
    return preferred, required, bridged


def compare_augments(catalog, choices, stage=None, target=None, *,
                     bridge_academy=False, scan=None, owned_augments=None, allowed_comps=None):
    """Compare observed/user-entered augment choices with full comp-aware & comp-pool-aware dynamic adjustments."""
    comp = find_comp(catalog, target)
    profile = _extract_comp_profile(catalog, comp, scan=scan, bridge_academy=bridge_academy) if comp else None
    pool_profile = _extract_pool_profile(catalog, allowed_comps) if (not profile and allowed_comps) else None
    preferred = profile["preferred"] if profile else set()
    required = profile["required"] if profile else set()
    rows, seen = [], set()
    for index, value in enumerate(choices[:3]):
        identifier = catalog.resolve(value, "augments") if isinstance(value, str) and value.strip() else None
        if not identifier or identifier in seen:
            rows.append({"slot": index + 1, "raw": value, "id": None, "status": "unknown" if not identifier else "duplicate",
                         "reason": "名称未确认，请手动选择" if not identifier else "与另一选项重名，请核对截图"})
            continue
        seen.add(identifier)
        rating = _effective_augment_rating(catalog, identifier, stage)
        tier_score = {"S": 4.0, "A": 3.0, "B": 2.0, "C": 1.0, "D": 0.0}.get(rating.get("tier"))
        related, essential = identifier in preferred, identifier in required
        unlocks = hero_augment_unlock(catalog, identifier)
        adj = score_augment_for_comp(
            catalog, identifier, profile,
            stage=stage, owned_augments=owned_augments, unlocks=unlocks, scan=scan,
            pool_profile=pool_profile,
        )
        reasons = [
            f"{rating['provider']} {rating['tier']}级（{rating.get('stage') or '通用'}）"
            if rating else "本阶段暂无来源评级，保留为待比较选项"
        ]
        reasons.extend(adj["reasons"])
        if unlocks and (not profile or str(unlocks.get("id")) == profile["id"]) and adj.get("fit_tag") != "不在推荐池":
            label = f"「{unlocks['unit']}」专属阵容" if unlocks["unit"] else unlocks["name"]
            reasons.append(f"★ 英雄专属强化：拿到可直接走{label}")
        rec_comps = []
        rec_comps_line = None
        if adj.get("fit_tag") != "不在推荐池":
            rec_comps = recommend_comps_for_special_augment(
                catalog,
                identifier,
                feat=adj.get("features"),
                unlocks=unlocks,
                allowed_comps=allowed_comps,
                limit=2,
            )
            rec_comps_line = _format_recommended_comps_line(rec_comps, has_pool=bool(allowed_comps))
            if rec_comps_line and (not profile or (adj.get("features") or {}).get("is_emblem_or_tour") or unlocks):
                reasons.append(rec_comps_line)
        if comp and not adj["reasons"]:
            reasons.append("与当前阵容偏中性百搭，可按基础评级与血量抉择")
        score = round(tier_score + adj["delta"], 2) if tier_score is not None else None
        rows.append({
            "slot": index + 1,
            "id": identifier,
            "name": catalog.display_name(identifier),
            "status": "matched",
            "rating": rating,
            "related": related,
            "required": essential,
            "unlocks_comp": unlocks,
            "recommended_comps": rec_comps,
            "recommended_comps_line": rec_comps_line,
            "comp_delta": adj["delta"],
            "fit_tag": adj["fit_tag"],
            "fit_tone": adj["fit_tone"],
            "fit_summary": adj["fit_summary"],
            "reasons": reasons,
            "score": score,
        })
    eligible = [row for row in rows if row.get("score") is not None]
    ranked = sorted(eligible, key=lambda row: (-row["score"], row["slot"]))
    complete = len(rows) == 3 and all(row.get("id") for row in rows)
    fully_rated = complete and len(eligible) == 3
    best = ranked[0] if ranked else None
    ties = [row for row in ranked if best and row["score"] == best["score"]]
    action = (("并列比较「" + " / ".join(row["name"] for row in ties) + "」") if len(ties) > 1 else
              "优先比较「" + best["name"] + "」") if best else "先核对选项与来源评级"
    if best and not fully_rated:
        action = "已评级选项中" + action
    return {
        "choices": rows,
        "ranked": ranked,
        "best": best,
        "complete": complete,
        "fully_rated": fully_rated,
        "ties": [row["id"] for row in ties],
        "stage": stage,
        "target": comp["name"] if comp else None,
        "target_id": str(comp["id"]) if comp else None,
        "action": action,
        "notice": "已按当前阵容羁绊、主C伤害类型、节奏与装备缺口动态调权（并参考已选海克斯与阶段战力需求）。",
    }
