"""Four-source statistical intelligence layer for S19 Artifacts, Radiants, Craftables, and Emblems.

Data sources (all already synced in catalog.pack):
  1. MetaTFT items_stats: 8-place distributions for Artifacts, Radiants, and Emblems (same-stage
     acquisition, low survivorship bias; Bayesian-smoothed toward 4.5 with prior=100 games).
  2. TFT Academy item_tiers: daily expert S/A/B/C/D ratings across craftables, ornns, radiants,
     and emblems (eliminates late-game carousel survivorship bias on craftable standard items).
  3. MetaTFT unit_items: empirical Top-10 item lists for all 94 S19 champions (identifies
     champion-specific specialist artifacts such as Rapid Firecannon on Mordekaiser).
  4. MetaTFT cluster_details: per-comp item averages (build_items) and 3-item build place_change
     deltas across 68 meta comps (empirical in-comp item & emblem deltas).
"""
from __future__ import annotations

from collections import Counter
import re

from .comp_library import CompLibrary
from .s19_mechanics import evaluate_board_traits, load_s19_mechanics
from .visual_attributes import base_item_id


_ACADEMY_TIER_SCORE: dict[str, float] = {
    "S": 1.00,
    "A": 0.72,
    "B": 0.42,
    "C": 0.15,
    "D": 0.00,
}

_CRAFTABLE_TIER_SCORE: dict[str, float] = {
    "S": 1.00,
    "A": 0.70,
    "B": 0.35,
    "C": 0.15,
    "D": 0.00,
}

_SUB_QUALITY_BY_TIER: dict[str, float] = {
    "S": 1.00,
    "A": 0.72,
    "B": 0.42,
    "C": 0.20,
    "D": 0.10,
}

# Vertical / carry-stat emblems where equipping the emblem on the Main Carry (when lacking the trait)
# is genuinely strong rather than a wasted carry item slot.
CARRY_PREFERRED_EMBLEMS: frozenset[str] = frozenset({
    "DA_KDA19",
    "DA_Pentakill19",
    "DA_TrueDamage19",
    "DA_OceanSong19",
    "DA_Swiftstriker19",
    "DA_Trickshot19",
    "DA_Mosher19",
    "DA_DemonVision19",
    "DA_Arcanist19",
    "DA_Renegade19",
    "DA_Hitmaker19",
    "DA_IonicSpark19",
    "DA_IllBeats19",
})

_PACK_CACHE: dict[tuple, dict] = {}


def _cache_bucket(catalog) -> dict:
    if not catalog or not isinstance(getattr(catalog, "pack", None), dict):
        return {}
    key = (id(catalog.pack), catalog.snapshot, catalog.patch, len(catalog.entities.get("items") or {}))
    bucket = _PACK_CACHE.get(key)
    if bucket is None:
        if len(_PACK_CACHE) >= 6:
            _PACK_CACHE.clear()
        bucket = {}
        _PACK_CACHE[key] = bucket
    return bucket


def _clip01(x: float) -> float:
    return max(0.0, min(1.0, float(x)))


def _strip_html(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(text or ""))).strip()


def is_emblem_item(item_id: str | None, catalog=None) -> bool:
    """Return True if item_id is a playable S19 trait emblem."""
    s = str(item_id or "")
    if not s or "Component_" in s or "Augment" in s or "DA_18_" in s:
        return False
    if "Emblem" in s:
        return True
    if catalog:
        nm = str(catalog.name(s) or "")
        if nm.endswith(("纹章", "转职")) and "冠冕" not in nm:
            return True
    return False


def emblem_trait_id(item_id: str | None, catalog=None) -> str | None:
    """Resolve an S19 emblem item ID to its corresponding S19 trait ID."""
    if not item_id or not catalog:
        return None
    iid = base_item_id(str(item_id))
    traits_map = catalog.entities.get("traits") or {}
    if iid.endswith("_Emblem"):
        cand = iid[:-7]
        if cand in traits_map:
            return cand
    nm = str(catalog.name(iid) or "")
    for suf in ("纹章", "转职", "之徽", "之冕"):
        if nm.endswith(suf):
            stripped = nm[:-len(suf)].strip()
            resolved = catalog.resolve(stripped, "traits")
            if resolved:
                return resolved
    for tid, ent in traits_map.items():
        tnm = str(ent.get("name") or "")
        if tnm and len(tnm) >= 2 and tnm in nm:
            return tid
    return None


def academy_item_tiers(catalog) -> dict[str, dict]:
    """Return TFT Academy item_tiers map {item_id: {tier, category, score}}."""
    bucket = _cache_bucket(catalog)
    if "academy_tiers" in bucket:
        return bucket["academy_tiers"]
    raw_tiers = ((getattr(catalog, "pack", None) or {}).get("academy") or {}).get("item_tiers") or {}
    out: dict[str, dict] = {}
    for iid, row in raw_tiers.items():
        if not isinstance(row, dict):
            continue
        tier = str(row.get("tier") or "").upper()
        if tier not in _ACADEMY_TIER_SCORE:
            continue
        cat_name = str(row.get("category") or "").lower()
        out[iid] = {
            "tier": tier,
            "category": cat_name,
            "score": _ACADEMY_TIER_SCORE[tier],
            "craftable_score": _CRAFTABLE_TIER_SCORE[tier],
            "sub_quality": _SUB_QUALITY_BY_TIER[tier],
        }
    bucket["academy_tiers"] = out
    return out


def metatft_item_stats(catalog) -> dict[str, dict]:
    """Return Bayesian-smoothed MetaTFT placement statistics for all items in items_stats."""
    bucket = _cache_bucket(catalog)
    if "metatft_items" in bucket:
        return bucket["metatft_items"]
    raw_results = (((getattr(catalog, "pack", None) or {}).get("raw") or {}).get("items_stats") or {}).get("results") or []
    out: dict[str, dict] = {}
    for row in raw_results:
        if not isinstance(row, dict):
            continue
        iid = row.get("itemName")
        places = row.get("places")
        if not iid or not isinstance(places, list) or len(places) != 8:
            continue
        cnt = int(sum(int(c or 0) for c in places))
        if cnt <= 0:
            continue
        weighted = sum((idx + 1) * int(c or 0) for idx, c in enumerate(places))
        raw_avg = weighted / cnt
        bayes_avg = (weighted + 4.5 * 100.0) / (cnt + 100.0)
        top4 = sum(int(c or 0) for c in places[:4]) / cnt
        win = int(places[0] or 0) / cnt
        out[str(iid)] = {
            "avg": round(bayes_avg, 3),
            "raw_avg": round(raw_avg, 3),
            "top4": round(top4, 4),
            "win": round(win, 4),
            "count": cnt,
        }
    bucket["metatft_items"] = out
    return out


def empirical_unit_items_index(catalog) -> dict[str, list[dict]]:
    """Map item_id -> S19 champions that empirically carry it in MetaTFT unit_items Top-10."""
    bucket = _cache_bucket(catalog)
    if "unit_items_idx" in bucket:
        return bucket["unit_items_idx"]
    units_raw = (((getattr(catalog, "pack", None) or {}).get("raw") or {}).get("unit_items") or {}).get("units") or {}
    known_champs = (getattr(catalog, "entities", None) or {}).get("champions") or {}
    out: dict[str, list[dict]] = {}
    for uid, uinfo in units_raw.items():
        if not isinstance(uinfo, dict) or uid not in known_champs:
            continue
        u_avg = float(uinfo.get("avg") or 4.5)
        u_cnt = int(uinfo.get("count") or 0)
        uname = catalog.name(uid)
        for rank_idx, it in enumerate(uinfo.get("items") or [], start=1):
            iid = it.get("itemName") if isinstance(it, dict) else None
            if not iid:
                continue
            out.setdefault(str(iid), []).append({
                "unit_id": uid,
                "unit_name": uname,
                "rank": rank_idx,
                "unit_avg": round(u_avg, 2),
                "unit_count": u_cnt,
            })
    for rows in out.values():
        rows.sort(key=lambda r: (r["rank"], r["unit_avg"], -r["unit_count"]))
    bucket["unit_items_idx"] = out
    return out


def _cluster_intelligence(catalog) -> dict:
    """Index MetaTFT cluster_details for per-comp item deltas and empirical emblem builds."""
    bucket = _cache_bucket(catalog)
    if "cluster_intel" in bucket:
        return bucket["cluster_intel"]

    raw_clusters = (
        (((getattr(catalog, "pack", None) or {}).get("raw") or {}).get("comps") or {})
        .get("results", {})
        .get("data", {})
        .get("cluster_details")
        or {}
    )
    comp_name_by_cid: dict[str, str] = {}
    comp_units_by_cid: dict[str, set[str]] = {}
    for c in ((getattr(catalog, "pack", None) or {}).get("comps") or ()):
        if isinstance(c, dict) and c.get("id"):
            cid_s = str(c["id"])
            comp_name_by_cid[cid_s] = str(c.get("name") or cid_s)
            comp_units_by_cid[cid_s] = set(c.get("units") or ())

    by_cluster: dict[str, dict] = {}
    emblem_builds: dict[str, list[dict]] = {}
    item_comp_usage: Counter[str] = Counter()

    for cid_raw, cinfo in raw_clusters.items():
        if not isinstance(cinfo, dict):
            continue
        cid = str(cinfo.get("Cluster") or cid_raw)
        c_avg = (cinfo.get("overall") or {}).get("avg")
        c_avg_f = float(c_avg) if isinstance(c_avg, (int, float)) else None
        cname = comp_name_by_cid.get(cid) or str(cinfo.get("name_string") or cid)

        item_map: dict[str, dict] = {}
        bi = cinfo.get("build_items") or {}
        if isinstance(bi, dict):
            for iid_raw, row in bi.items():
                if not isinstance(row, dict):
                    continue
                iid = base_item_id(str(row.get("itemNames") or iid_raw))
                i_avg = row.get("avg")
                cnt = int(row.get("count") or 0)
                if isinstance(i_avg, (int, float)) and c_avg_f is not None and cnt >= 200:
                    raw_delta = float(i_avg) - c_avg_f
                    shrunk = raw_delta * (cnt / (cnt + 1500.0))
                    item_map[iid] = {
                        "avg": round(float(i_avg), 3),
                        "delta": round(raw_delta, 3),
                        "shrunk_delta": round(shrunk, 3),
                        "count": cnt,
                    }

        c_units_set = comp_units_by_cid.get(cid, set())
        has_smeech = "DA_Smeech19" in c_units_set or "DA_Smeech19" in str(cinfo.get("units_string") or "")
        c_emb_builds: list[dict] = []
        for b in (cinfo.get("builds") or ()):
            if not isinstance(b, dict):
                continue
            b_items = [str(x) for x in (b.get("buildName") or ()) if x]
            for bi_id in b_items:
                item_comp_usage[base_item_id(bi_id)] += 1
            b_cnt = int(b.get("count") or 0)
            b_delta = b.get("place_change")
            b_avg = b.get("avg")
            b_unit = str(b.get("unit") or "")
            if not b_unit or b_cnt < 80 or not isinstance(b_delta, (int, float)):
                continue
            for bi_id in b_items:
                if is_emblem_item(bi_id, catalog):
                    e_tid = emblem_trait_id(bi_id, catalog)
                    e_tnm = catalog.name(e_tid) if e_tid else ""
                    is_headline = bool(e_tnm and e_tnm in cname)
                    # Smeech (7-cost Lv9 unlock) prints emblems of inactive traits -> late-game survivorship bias!
                    smeech_biased = bool(has_smeech and not is_headline)
                    rec = {
                        "emblem_id": bi_id,
                        "comp_id": cid,
                        "comp_name": cname,
                        "unit_id": b_unit,
                        "unit_name": catalog.name(b_unit),
                        "avg": round(float(b_avg), 2) if isinstance(b_avg, (int, float)) else None,
                        "delta": round(float(b_delta), 3),
                        "count": b_cnt,
                        "build_ids": b_items,
                        "smeech_biased": smeech_biased,
                    }
                    c_emb_builds.append(rec)
                    emblem_builds.setdefault(bi_id, []).append(rec)

        by_cluster[cid] = {
            "comp_id": cid,
            "comp_name": cname,
            "comp_avg": round(c_avg_f, 3) if c_avg_f is not None else None,
            "items": item_map,
            "emblem_builds": c_emb_builds,
        }

    for rows in emblem_builds.values():
        rows.sort(key=lambda r: (r["delta"], r["avg"] if r["avg"] is not None else 9.0, -r["count"]))

    intel = {
        "by_cluster": by_cluster,
        "emblem_builds": emblem_builds,
        "item_comp_usage": dict(item_comp_usage),
    }
    bucket["cluster_intel"] = intel
    return intel


def comp_item_delta(catalog, comp_details: dict | None, item_id: str) -> dict | None:
    """Return shrunk empirical in-comp item delta {avg, delta, shrunk_delta, count} if available."""
    if not catalog or not comp_details or not item_id:
        return None
    intel = _cluster_intelligence(catalog)
    cid = str(comp_details.get("id") or "")
    entry = intel["by_cluster"].get(cid)
    if not entry:
        return None
    return entry["items"].get(base_item_id(str(item_id)))


# Mechanical build-signature rules for data-driven champion affinity mining from MetaTFT unit_items.
# Each entry maps artifact_id -> (all_of_sets, min_hits_in_top5, exclude_any_in_top3)
# A champion matches if every tuple in all_of_sets has >=1 item in the champion's top-5 MetaTFT items
# (and none of exclude_any_in_top3 appear in top-3), with >= 40,000 real games.
_ARTIFACT_ITEM_SIGNATURES: dict[str, tuple[tuple[tuple[str, ...], ...], tuple[str, ...]]] = {
    "DA_Artifact_BlightingJewel": (
        (("DA_VoidStaff",), ("DA_Morellonomicon", "DA_RedBuff")),
        ("DA_InfinityEdge", "DA_Bloodthirster", "DA_GargoyleStoneplate"),
    ),
    "DA_Artifact_TitanicHydra": (
        (("DA_Bloodthirster", "DA_SteraksGage", "DA_TitansResolve"), ("DA_TitansResolve", "DA_SteraksGage", "DA_HandOfJustice", "DA_EdgeOfNight")),
        ("DA_JeweledGauntlet", "DA_VoidStaff", "DA_RabadonsDeathcap", "DA_Morellonomicon"),
    ),
    "DA_Artifact_HellfireHatchet": (
        (("DA_Bloodthirster", "DA_SteraksGage", "DA_TitansResolve"), ("DA_TitansResolve", "DA_SteraksGage", "DA_HandOfJustice", "DA_EdgeOfNight")),
        ("DA_JeweledGauntlet", "DA_VoidStaff", "DA_RabadonsDeathcap", "DA_Morellonomicon"),
    ),
    "DA_Artifact_GamblersBlade": (
        (("DA_GuinsoosRageblade",), ("DA_KrakensFury", "DA_LastWhisper", "DA_RedBuff", "DA_InfinityEdge")),
        ("DA_GargoyleStoneplate", "DA_WarmogsArmor"),
    ),
    "DA_Artifact_NavoriFlickerblade": (
        (("DA_GuinsoosRageblade",), ("DA_KrakensFury", "DA_LastWhisper", "DA_RedBuff", "DA_InfinityEdge")),
        ("DA_GargoyleStoneplate", "DA_WarmogsArmor"),
    ),
    "DA_Artifact_StatikkShiv": (
        (("DA_GuinsoosRageblade", "DA_VoidStaff"), ("DA_RedBuff", "DA_NashorsTooth", "DA_GuinsoosRageblade", "DA_Morellonomicon")),
        ("DA_GargoyleStoneplate", "DA_WarmogsArmor", "DA_InfinityEdge"),
    ),
    "DA_Artifact_GoldCollector": (
        (("DA_InfinityEdge",), ("DA_LastWhisper", "DA_Deathblade", "DA_StrikersFlail", "DA_GiantSlayer")),
        ("DA_GargoyleStoneplate", "DA_WarmogsArmor", "DA_VoidStaff"),
    ),
    "DA_Artifact_LichBane": (
        (("DA_SpearOfShojin", "DA_BlueBuff", "DA_NashorsTooth"), ("DA_JeweledGauntlet", "DA_RabadonsDeathcap", "DA_ArchangelsStaff")),
        ("DA_GargoyleStoneplate", "DA_WarmogsArmor", "DA_InfinityEdge"),
    ),
    "DA_Artifact_Dawncore": (
        (("DA_SpearOfShojin", "DA_BlueBuff"), ("DA_JeweledGauntlet", "DA_Morellonomicon", "DA_ArchangelsStaff", "DA_VoidStaff")),
        ("DA_GargoyleStoneplate", "DA_WarmogsArmor", "DA_InfinityEdge"),
    ),
    "DA_Artifact_EternalPact": (
        (("DA_SpearOfShojin", "DA_BlueBuff", "DA_ArchangelsStaff"), ("DA_Morellonomicon", "DA_JeweledGauntlet", "DA_VoidStaff", "DA_RabadonsDeathcap")),
        ("DA_GargoyleStoneplate", "DA_WarmogsArmor", "DA_InfinityEdge", "DA_Bloodthirster"),
    ),
    "DA_Artifact_LightshieldCrest": (
        (("DA_GargoyleStoneplate",), ("DA_SpiritVisage", "DA_WarmogsArmor", "DA_Crownguard", "DA_ProtectorsVow")),
        ("DA_InfinityEdge", "DA_GuinsoosRageblade", "DA_JeweledGauntlet"),
    ),
    "DA_Artifact_MogulsMail": (
        (("DA_GargoyleStoneplate", "DA_WarmogsArmor"), ("DA_SpiritVisage", "DA_WarmogsArmor")),
        ("DA_InfinityEdge", "DA_GuinsoosRageblade", "DA_JeweledGauntlet"),
    ),
    "DA_Item_Artifact_TalismanOfAscension": (
        (("DA_WarmogsArmor",), ("DA_SpiritVisage", "DA_GargoyleStoneplate", "DA_SteraksGage")),
        ("DA_InfinityEdge", "DA_GuinsoosRageblade", "DA_JeweledGauntlet"),
    ),
    "DA_Artifact_TheIndomitable": (
        (("DA_WarmogsArmor", "DA_GargoyleStoneplate"), ("DA_SpiritVisage", "DA_Crownguard")),
        ("DA_InfinityEdge", "DA_GuinsoosRageblade", "DA_JeweledGauntlet"),
    ),
    "DA_Artifact_VoidGauntlet": (
        (("DA_WarmogsArmor",), ("DA_SpiritVisage", "DA_GargoyleStoneplate")),
        ("DA_InfinityEdge", "DA_GuinsoosRageblade", "DA_JeweledGauntlet"),
    ),
    "DA_Artifact_WitsEnd": (
        (("DA_GuinsoosRageblade", "DA_TitansResolve"), ("DA_Bloodthirster", "DA_HandOfJustice", "DA_KrakensFury", "DA_GuinsoosRageblade")),
        ("DA_GargoyleStoneplate", "DA_WarmogsArmor"),
    ),
    "DA_Artifact_InfinityForce": (
        (("DA_HandOfJustice", "DA_SteraksGage", "DA_TitansResolve"), ("DA_Bloodthirster", "DA_EdgeOfNight", "DA_JeweledGauntlet", "DA_InfinityEdge")),
        ("DA_GargoyleStoneplate", "DA_WarmogsArmor"),
    ),
    "DA_Artifact_Manazane": (
        (("DA_SpearOfShojin", "DA_BlueBuff"), ("DA_Morellonomicon", "DA_JeweledGauntlet", "DA_ArchangelsStaff")),
        ("DA_GargoyleStoneplate", "DA_WarmogsArmor", "DA_InfinityEdge"),
    ),
}


def mine_signature_holders(catalog, artifact_id: str, *, limit: int = 8) -> list[str]:
    """Automatically mine high-playrate S19 champions whose MetaTFT unit_items match an artifact's build signature."""
    sig = _ARTIFACT_ITEM_SIGNATURES.get(artifact_id)
    if not sig or not catalog:
        return []
    bucket = _cache_bucket(catalog)
    cache_key = ("sig_holders", artifact_id, limit)
    if cache_key in bucket:
        return bucket[cache_key]

    all_of_sets, exclude_top3 = sig
    units_raw = (((getattr(catalog, "pack", None) or {}).get("raw") or {}).get("unit_items") or {}).get("units") or {}
    known_champs = (getattr(catalog, "entities", None) or {}).get("champions") or {}
    excl_set = set(exclude_top3)

    # Prefer champions that actually appear as itemized builds in MetaTFT comps
    comp_itemized: Counter[str] = Counter()
    for c in ((getattr(catalog, "pack", None) or {}).get("comps") or ()):
        for b in (c.get("builds") or ()):
            u = b.get("unit")
            if u:
                comp_itemized[u] += 1

    hits: list[tuple[float, str]] = []
    for uid, uinfo in units_raw.items():
        if not isinstance(uinfo, dict) or uid not in known_champs:
            continue
        cnt = int(uinfo.get("count") or 0)
        if cnt < 40_000 and comp_itemized.get(uid, 0) < 2:
            continue
        items_list = [str(it.get("itemName") or "") for it in (uinfo.get("items") or []) if isinstance(it, dict)]
        top3 = set(items_list[:3])
        top5 = items_list[:5]
        top5_set = set(top5)
        if top3 & excl_set:
            continue
        # Every required group must appear in top5, and at least 2 distinct signature items must match!
        matched_items: set[str] = set()
        ok = True
        rank_bonus = 0.0
        for grp in all_of_sets:
            grp_hits = [x for x in grp if x in top5_set]
            if not grp_hits:
                ok = False
                break
            best_pos = min(top5.index(x) for x in grp_hits)
            rank_bonus += (5 - best_pos) * 0.35
            matched_items.update(grp_hits)
        if not ok or len(matched_items) < 2:
            continue
        u_avg = float(uinfo.get("avg") or 4.5)
        comp_w = min(4.0, comp_itemized.get(uid, 0) * 0.45)
        score = rank_bonus + comp_w + max(0.0, (4.70 - u_avg) * 1.2)
        hits.append((score, uid))

    hits.sort(key=lambda r: (-r[0], r[1]))
    res = [uid for _, uid in hits[:limit]]
    bucket[cache_key] = res
    return res


def classify_artifact_power(catalog, artifact_id: str) -> dict:
    """Compute dual-source power score, empirical unit proofs, and 5-tier power grade for an artifact."""
    m_stats = metatft_item_stats(catalog).get(artifact_id)
    ac_info = academy_item_tiers(catalog).get(artifact_id)
    emp_units = empirical_unit_items_index(catalog).get(artifact_id) or []

    avg = float(m_stats["avg"]) if m_stats else 4.35
    top4 = float(m_stats["top4"]) if m_stats else 0.52
    win = float(m_stats["win"]) if m_stats else 0.13
    count = int(m_stats["count"]) if m_stats else 0

    ac_tier = ac_info["tier"] if ac_info else None
    ac_norm = ac_info["score"] if ac_info else _clip01((4.55 - avg) / 0.60)
    meta_norm = _clip01((4.55 - avg) / 0.60)
    power_score = round(0.60 * meta_norm + 0.40 * ac_norm, 3)

    if power_score >= 0.74 and avg <= 4.16 and (ac_tier in ("S", "A") or ac_tier is None):
        grade = "commit"
        grade_label = "定阵T0"
        tier = "S"
    elif power_score >= 0.56 and avg <= 4.26:
        grade = "strong"
        grade_label = "顺手T1"
        tier = "A" if ac_tier != "S" else "S"
    elif emp_units and power_score < 0.56:
        grade = "specialist"
        grade_label = "特化T2*"
        tier = "B" if avg <= 4.42 else "C"
    elif power_score >= 0.45 and avg <= 4.30:
        grade = "situational"
        grade_label = "补位T2"
        tier = "B"
    else:
        grade = "weak"
        grade_label = "偏弱T3"
        tier = "C" if (avg >= 4.34 or ac_tier == "C") else "B"

    ac_txt = f"专家{ac_tier}级" if ac_tier else f"{tier}级"
    emp_names = [u["unit_name"] for u in emp_units[:3]]
    if grade == "commit":
        verdict = f"版本定阵级神器（均名 {avg:.2f} · {ac_txt}），值得围绕其定阵"
    elif grade == "strong":
        verdict = f"顺手强装（均名 {avg:.2f} · {ac_txt}），打工/补强好用，不必强行定阵"
    elif grade == "specialist":
        who = "、".join(emp_names)
        verdict = f"极度特化神器（全场均名 {avg:.2f} · {ac_txt}），仅实证适配【{who}】，其余慎拿"
    elif grade == "situational":
        verdict = f"常规补位神器（均名 {avg:.2f} · {ac_txt}），缺装过渡可用、不建议定阵"
    else:
        verdict = f"版本数据偏弱（均名 {avg:.2f} · {ac_txt}，0英雄实证前10），优先选更强神器"

    return {
        "avg": round(avg, 2),
        "top4": round(top4, 4),
        "win": round(win, 4),
        "count": count,
        "academy_tier": ac_tier,
        "meta_norm": round(meta_norm, 3),
        "power_score": power_score,
        "power_grade": grade,
        "grade_label": grade_label,
        "tier": tier,
        "empirical_units": emp_units,
        "empirical_unit_ids": [u["unit_id"] for u in emp_units],
        "verdict_unlocked": verdict,
    }


def radiant_stats_table(catalog) -> dict[str, dict]:
    """Compute dual-source real stats for all S19 Radiant items (replacing hardcoded tables)."""
    bucket = _cache_bucket(catalog)
    if "radiant_table" in bucket:
        return bucket["radiant_table"]
    if not catalog:
        return {}
    m_all = metatft_item_stats(catalog)
    ac_all = academy_item_tiers(catalog)
    out: dict[str, dict] = {}
    for iid, ent in (catalog.entities.get("items") or {}).items():
        s = str(iid or "")
        if "Radiant" not in s or "Chest" in s or "Component_" in s or "DA_18_" in s or "Potion18" in s:
            continue
        m = m_all.get(s)
        ac = ac_all.get(s)
        if not m and not ac:
            continue
        avg = float(m["avg"]) if m else 4.12
        top4 = float(m["top4"]) if m else 0.57
        win = float(m["win"]) if m else 0.15
        count = int(m["count"]) if m else 0
        ac_tier = ac["tier"] if ac else None
        meta_norm = _clip01((4.45 - avg) / 0.70)
        ac_norm = ac["score"] if ac else meta_norm
        power = round(0.60 * meta_norm + 0.40 * ac_norm, 3)
        if power >= 0.72:
            tier = "S"
        elif power >= 0.52:
            tier = "A"
        elif power >= 0.34:
            tier = "B"
        else:
            tier = "C"
        ac_str = f" · 专家{ac_tier}级" if ac_tier else ""
        if tier == "S":
            tip = f"版本顶级光明装（均名 {avg:.2f}{ac_str}），数值质变优先度极高"
        elif tier == "A":
            tip = f"强力光明装（均名 {avg:.2f}{ac_str}），适配核心时收益优秀"
        elif tier == "B":
            tip = f"常规光明装（均名 {avg:.2f}{ac_str}），优先拿与主C/主坦缺口契合的 S/A 光明"
        else:
            tip = f"光明版本数据偏弱（均名 {avg:.2f}{ac_str}），非急需不建议优先拿"
        out[s] = {
            "id": s,
            "base_id": base_item_id(s),
            "name": ent.get("name") or catalog.name(s),
            "description": _strip_html(ent.get("description") or ""),
            "avg": round(avg, 2),
            "top4": round(top4, 4),
            "win": round(win, 4),
            "count": count,
            "academy_tier": ac_tier,
            "power_score": power,
            "tier": tier,
            "tip": tip,
        }
    bucket["radiant_table"] = out
    return out


def craftable_stats_table(catalog) -> dict[str, dict]:
    """Compute survivorship-bias-free strength ratings for all 36 S19 craftable standard items."""
    bucket = _cache_bucket(catalog)
    if "craftable_table" in bucket:
        return bucket["craftable_table"]
    if not catalog:
        return {}
    ac_all = academy_item_tiers(catalog)
    recipes = (catalog.pack.get("recipes") or {})
    usage: Counter[str] = Counter()
    for c in (catalog.pack.get("comps") or ()):
        for b in (c.get("builds") or ()):
            for iid in (b.get("items") or ()):
                usage[base_item_id(iid)] += 1

    out: dict[str, dict] = {}
    for iid, rec in recipes.items():
        if not isinstance(rec, list) or len(rec) != 2:
            continue
        if is_emblem_item(iid, catalog) or "Tactician" in iid:
            continue
        ent = (catalog.entities.get("items") or {}).get(iid) or {}
        ac = ac_all.get(iid)
        use_n = int(usage.get(iid, 0))
        if ac:
            tier = ac["tier"]
            power = ac["craftable_score"]
            sub_q = ac["sub_quality"]
        else:
            if use_n >= 10:
                tier, power, sub_q = "S", 0.90, 0.95
            elif use_n >= 4:
                tier, power, sub_q = "A", 0.68, 0.72
            else:
                tier, power, sub_q = "B", 0.38, 0.45
        if tier == "S":
            tip = f"版本 S 级顶级成装（{use_n}套主流阵核心），合成/锻造器优先级最高"
        elif tier == "A":
            tip = f"版本 A 级优质成装（{use_n}套主流阵使用），适配核心或稳血过渡好用"
        else:
            tip = f"版本 {tier} 级偏弱/特化成装（仅{use_n}套主流阵使用），非刚需或残血苟分不建议硬合"
        out[iid] = {
            "id": iid,
            "name": ent.get("name") or catalog.name(iid),
            "description": _strip_html(ent.get("description") or ""),
            "recipe": list(rec),
            "recipe_names": [catalog.name(p) for p in rec],
            "academy_tier": ac["tier"] if ac else None,
            "tier": tier,
            "power_score": round(power, 3),
            "sub_quality": round(sub_q, 3),
            "usage": use_n,
            "tip": tip,
        }
    bucket["craftable_table"] = out
    return out


def emblem_stats_table(catalog) -> dict[str, dict]:
    """Compute dual-source stats + empirical Delta builds + exclusive comps for all S19 Emblems."""
    bucket = _cache_bucket(catalog)
    if "emblem_table" in bucket:
        return bucket["emblem_table"]
    if not catalog:
        return {}

    m_all = metatft_item_stats(catalog)
    ac_all = academy_item_tiers(catalog)
    intel = _cluster_intelligence(catalog)
    recipes = catalog.pack.get("recipes") or {}
    mech = load_s19_mechanics()
    traits_m = mech.get("traits") or {}

    # Index Academy comps that explicitly require an emblem
    ac_exclusive: dict[str, list[dict]] = {}
    for g in ((catalog.pack.get("academy") or {}).get("comps") or ()):
        if not isinstance(g, dict):
            continue
        for req_i in (g.get("required_items") or ()):
            if is_emblem_item(req_i, catalog):
                ac_exclusive.setdefault(req_i, []).append({
                    "id": g.get("id"),
                    "name": g.get("name"),
                    "tier": g.get("tier"),
                })

    # Collect all canonical S19 emblem IDs (from academy item_tiers, entities, and recipes)
    cand_ids: set[str] = set()
    for iid, info in ac_all.items():
        if info.get("category") == "emblems" and is_emblem_item(iid, catalog):
            cand_ids.add(iid)
    for iid in (catalog.entities.get("items") or {}):
        if is_emblem_item(iid, catalog) and ("19" in iid or iid in recipes or iid in ac_all):
            cand_ids.add(iid)

    out: dict[str, dict] = {}
    for iid in sorted(cand_ids):
        tid = emblem_trait_id(iid, catalog)
        if not tid:
            continue
        ent = (catalog.entities.get("items") or {}).get(iid) or {}
        m = m_all.get(iid)
        ac = ac_all.get(iid)
        emp_b = intel["emblem_builds"].get(iid) or []
        avg = float(m["avg"]) if m else 4.10
        top4 = float(m["top4"]) if m else 0.56
        win = float(m["win"]) if m else 0.16
        count = int(m["count"]) if m else 0
        ac_tier = ac["tier"] if ac else None

        meta_norm = _clip01((4.40 - avg) / 0.95)
        ac_norm = ac["score"] if ac else meta_norm
        # Detect Smeech-printer / late-game survivorship bias:
        # When MetaTFT raw avg looks vastly stronger than TFT Academy expert tier (diff >= 0.30),
        # shrink the inflated MetaTFT signal toward the expert baseline and flag transparently!
        survivorship_biased = bool(ac is not None and (meta_norm - ac_norm) >= 0.30)
        meta_adj = min(meta_norm, ac_norm + 0.20) if survivorship_biased else meta_norm
        power = round(0.35 * meta_adj + 0.65 * ac_norm, 3)

        if power >= 0.80:
            tier = "S"
        elif power >= 0.60:
            tier = "A"
        elif power >= 0.38:
            tier = "B"
        else:
            tier = "C"

        rec = recipes.get(iid) if isinstance(recipes.get(iid), list) and len(recipes.get(iid)) == 2 else []
        t_meta = traits_m.get(tid) or {}
        bps = list(t_meta.get("breakpoints") or [])
        clean_builds = [b for b in emp_b if not b.get("smeech_biased")]
        best_delta = clean_builds[0]["delta"] if clean_builds else (emp_b[0]["delta"] if emp_b else None)
        best_delta_biased = bool(not clean_builds and emp_b and emp_b[0].get("smeech_biased"))
        bias_note = (
            f"该纹章在 MetaTFT 原始均名偏高（{avg:.2f}），主要源于 9 级解锁「史密奇」产出未激活羁绊纹章或大后期白嫖，"
            f"并非前期主动合成/定阵强度（专家评级 {ac_tier} 级），算法已自动纠偏。"
            if survivorship_biased else None
        )

        out[iid] = {
            "id": iid,
            "name": ent.get("name") or catalog.name(iid),
            "trait_id": tid,
            "trait_name": catalog.name(tid),
            "breakpoints": bps,
            "recipe": list(rec),
            "recipe_names": [catalog.name(p) for p in rec],
            "craftable": bool(rec),
            "avg": round(avg, 2),
            "top4": round(top4, 4),
            "win": round(win, 4),
            "count": count,
            "academy_tier": ac_tier,
            "power_score": power,
            "tier": tier,
            "survivorship_biased": survivorship_biased,
            "bias_note": bias_note,
            "empirical_builds": emp_b[:6],
            "best_delta": best_delta,
            "best_delta_biased": best_delta_biased,
            "exclusive_comps": ac_exclusive.get(iid) or [],
        }

    bucket["emblem_table"] = out
    return out


def evaluate_emblem_for_comp(
    catalog,
    emblem_id: str,
    comp_details: dict | None,
    *,
    scan: dict | None = None,
    emblem_table: dict | None = None,
    exclude_holders: set[str] | None = None,
) -> dict:
    """Evaluate exact breakpoint jump, slot compression, empirical delta, and best holder for an emblem in a comp."""
    tbl = emblem_table if emblem_table is not None else emblem_stats_table(catalog)
    info = tbl.get(emblem_id)
    if not info:
        tid = emblem_trait_id(emblem_id, catalog)
        info = {
            "id": emblem_id,
            "name": catalog.name(emblem_id) if catalog else str(emblem_id),
            "trait_id": tid,
            "trait_name": catalog.name(tid) if (catalog and tid) else "",
            "breakpoints": [],
            "avg": 4.10,
            "top4": 0.56,
            "win": 0.16,
            "count": 0,
            "academy_tier": None,
            "power_score": 0.50,
            "tier": "B",
            "empirical_builds": [],
            "best_delta": None,
            "exclusive_comps": [],
        }

    tid = info.get("trait_id")
    tnm = info.get("trait_name") or ""
    inm = info["name"]
    if not comp_details or not tid:
        return {
            **info,
            "in_comp": False,
            "base_count": 0,
            "current_bp": 0,
            "next_bp": None,
            "reaches_next_bp": False,
            "near_next_bp": False,
            "prismatic_jump": False,
            "holder_id": None,
            "holder_name": None,
            "drop_unit_id": None,
            "drop_unit_name": None,
            "comp_delta": None,
            "fit_score": 0.0,
            "fit_tag": None,
            "fit_tone": None,
            "summary": f"均名 {info['avg']:.2f}" + (f" · 专家{info['academy_tier']}级" if info.get("academy_tier") else ""),
            "advice_line": None,
        }

    mech = load_s19_mechanics()
    champs_m = mech.get("champions") or {}
    traits_m = mech.get("traits") or {}

    units = list(comp_details.get("units") or ())
    uids = [u["id"] for u in units if isinstance(u, dict) and u.get("id")]
    ev = evaluate_board_traits(uids, mechanics=mech) if uids else {"counts": {}}
    counts = ev.get("counts") or {}
    base_cnt = int(counts.get(tid, 0))
    bps = list((traits_m.get(tid) or {}).get("breakpoints") or info.get("breakpoints") or ())
    cur_bp = max([b for b in bps if b <= base_cnt], default=0)
    nxt_bp = next((b for b in bps if b > base_cnt), None)
    reaches_next = bool(nxt_bp and base_cnt + 1 >= nxt_bp)
    near_next = bool(nxt_bp and not reaches_next and base_cnt + 2 == nxt_bp)
    top_bp = max(bps) if bps else 0
    prismatic_jump = bool(reaches_next and nxt_bp and (nxt_bp >= 7 or (top_bp >= 5 and nxt_bp == top_bp)))

    def _active_bp_snapshot(board_uids: list[str], extra_tid: str | None = None) -> dict[str, int]:
        ev_b = evaluate_board_traits(board_uids, mechanics=mech) if board_uids else {"counts": {}}
        cnts_b = dict(ev_b.get("counts") or {})
        if extra_tid:
            cnts_b[extra_tid] = int(cnts_b.get(extra_tid, 0)) + 1
        snap: dict[str, int] = {}
        for t_key, c_val in cnts_b.items():
            t_bps = (traits_m.get(t_key) or {}).get("breakpoints") or []
            if not t_bps:
                if c_val >= 1 and (traits_m.get(t_key) or {}).get("is_unique"):
                    snap[t_key] = 1
                continue
            bp_hit = max([b for b in t_bps if b <= int(c_val)], default=0)
            if bp_hit > 0:
                snap[t_key] = bp_hit
        return snap

    base_bp_map = _active_bp_snapshot(uids)

    # Identify main carry / main tank / 3-star targets
    from .overlay_model import core_gear
    role_gear = list(core_gear(comp_details.get("gear") or ()))
    carry_id = role_gear[0][1]["unit"]["id"] if role_gear and role_gear[0][1].get("unit") else None
    tank_id = next((g["unit"]["id"] for r, g in role_gear if r == "主坦" and g.get("unit")), None)
    protected = {x for x in (carry_id, tank_id) if x}
    protected.update(
        u["id"] for u in (comp_details.get("three_star_targets") or ())
        if isinstance(u, dict) and u.get("id")
    )

    # Check if MetaTFT cluster_details has an empirical build for this exact comp + emblem
    cid = str(comp_details.get("id") or "")
    emp_build = next(
        (b for b in (info.get("empirical_builds") or ()) if str(b.get("comp_id")) == cid),
        None,
    )
    comp_delta = emp_build["delta"] if emp_build else None
    emp_holder_id = emp_build["unit_id"] if emp_build else None

    # Find best holder (never a unit that already has the trait!) and strictly safe droppable low-cost trait bot
    holder_cands = []
    same_trait_low = []
    for u in units:
        uid = u.get("id")
        if not uid:
            continue
        utraits = set((champs_m.get(uid) or {}).get("traits") or ())
        cost = int(u.get("cost") or (champs_m.get(uid) or {}).get("cost") or 1)
        uname = u.get("name") or catalog.name(uid)
        if tid in utraits:
            if uid not in protected and cost <= 3:
                # Only allow dropping this unit if removing it (while holding the emblem +1 tid)
                # preserves EVERY active trait breakpoint across the entire board (never breaks e.g. 4 Virtuoso)!
                after_bp_map = _active_bp_snapshot([x for x in uids if x != uid], extra_tid=tid)
                breaks_any = any(after_bp_map.get(k, 0) < v for k, v in base_bp_map.items())
                if not breaks_any:
                    same_trait_low.append((cost, uid, uname))
        else:
            allow_carry = (tid in CARRY_PREFERRED_EMBLEMS) or (uid == emp_holder_id)
            if uid != carry_id or allow_carry:
                used_pen = 1 if (exclude_holders and uname in exclude_holders) else 0
                rank_h = (
                    used_pen,
                    0 if uid == emp_holder_id else 1,
                    -1 if (uid == carry_id and tid in CARRY_PREFERRED_EMBLEMS) else (0 if uid != tank_id else 1),
                    -cost,
                    uname,
                )
                holder_cands.append((rank_h, uid, uname))

    holder_cands.sort(key=lambda r: r[0])
    same_trait_low.sort(key=lambda r: (r[0], r[2]))
    holder_id = holder_cands[0][1] if holder_cands else None
    holder_nm = holder_cands[0][2] if holder_cands else "高费副核/五费"
    drop_uid = same_trait_low[0][1] if same_trait_low else None
    drop_nm = same_trait_low[0][2] if same_trait_low else None

    # Check if comp explicitly requires this emblem
    req_items = set(comp_details.get("required_items") or ())
    is_req = emblem_id in req_items
    in_comp = bool(base_cnt >= 1 or is_req or emp_build is not None)

    fit_score = 0.0
    fit_tag, fit_tone = None, None
    advice_line = None
    delta_txt = f"（实测 Δ{comp_delta:+.2f}）" if isinstance(comp_delta, (int, float)) else ""

    if is_req or (prismatic_jump and in_comp):
        fit_score = 2.45
        fit_tag, fit_tone = "质变纹章", "gold"
        if reaches_next:
            summary = f"给{holder_nm}直开 {nxt_bp}{tnm} 质变羁绊{delta_txt}"
        else:
            summary = f"核心转职！给{holder_nm}解锁高阶{tnm}{delta_txt}"
    elif reaches_next and in_comp and nxt_bp and nxt_bp >= 4:
        fit_score = 2.20
        fit_tag, fit_tone = "直开大羁绊", "gold"
        summary = f"给{holder_nm}直开 {nxt_bp}{tnm}{delta_txt}"
    elif emp_build is not None and isinstance(comp_delta, (int, float)) and comp_delta <= -0.35:
        fit_score = 1.90
        fit_tag, fit_tone = "实测强转", "gold"
        if reaches_next:
            summary = f"实测强转（Δ{comp_delta:+.2f}）：给{holder_nm}直开 {nxt_bp}{tnm}"
        else:
            summary = f"实测强转（Δ{comp_delta:+.2f}）：给{holder_nm}补高阶{tnm}"
    elif reaches_next and in_comp:
        fit_score = 1.55
        fit_tag, fit_tone = "直开小羁绊", "good"
        summary = f"给{holder_nm}直开 {nxt_bp}{tnm}{delta_txt}"
    elif drop_nm and cur_bp > 0:
        fit_score = 1.40
        fit_tag, fit_tone = "省人口挂五费", "good"
        summary = f"给{holder_nm}稳保 {cur_bp}{tnm}，可下低费{drop_nm}腾1人口挂五费{delta_txt}"
    elif near_next and in_comp:
        fit_score = 1.05
        fit_tag, fit_tone = "可冲高阶", "good"
        summary = f"给{holder_nm}（再补1张开 {nxt_bp}{tnm}）{delta_txt}"
    elif in_comp and cur_bp > 0:
        fit_score = 0.75
        fit_tag, fit_tone = "阵内可用", "good"
        summary = f"给{holder_nm}稳保 {cur_bp}{tnm} 或升人口补羁绊{delta_txt}"
    elif in_comp:
        fit_score = 0.45
        fit_tag, fit_tone = "补足小羁绊", None
        summary = f"给{holder_nm}凑齐 {base_cnt + 1}{tnm}"
    else:
        fit_score = -0.35
        fit_tag, fit_tone = "非本阵羁绊", "warn"
        summary = f"当前锁阵不含{tnm}（全局均名 {info['avg']:.2f}），仅适合外挂1张或转阵"

    if isinstance(comp_delta, (int, float)) and comp_delta <= -0.30:
        advice_line = f"✨ MetaTFT 实测 {emp_build['unit_name']} 带此纹章均名 {emp_build['avg']:.2f}（名次提升 {-comp_delta:.2f}）"
    elif drop_nm and reaches_next:
        advice_line = f"💡 若不上高阶也可下【{drop_nm}】腾出 1 人口位"

    return {
        **info,
        "in_comp": in_comp,
        "base_count": base_cnt,
        "current_bp": cur_bp,
        "next_bp": nxt_bp,
        "reaches_next_bp": reaches_next,
        "near_next_bp": near_next,
        "prismatic_jump": prismatic_jump,
        "holder_id": holder_id,
        "holder_name": holder_nm,
        "drop_unit_id": drop_uid,
        "drop_unit_name": drop_nm,
        "comp_delta": comp_delta,
        "fit_score": round(fit_score, 3),
        "fit_tag": fit_tag,
        "fit_tone": fit_tone,
        "summary": summary,
        "advice_line": advice_line,
    }


def best_comps_for_emblem(
    catalog,
    emblem_id: str,
    *,
    source: str = "metatft",
    limit: int = 5,
    emblem_table: dict | None = None,
) -> list[dict]:
    """Find the strongest S19 pivot / destination comps for a given emblem."""
    if not catalog or not emblem_id:
        return []
    tbl = emblem_table if emblem_table is not None else emblem_stats_table(catalog)
    info = tbl.get(emblem_id)
    if not info:
        return []
    tid = info.get("trait_id")
    if not tid:
        return []

    seen_ids: set[str] = set()
    scored: list[dict] = []
    sources_order = (source, "academy" if source == "metatft" else "metatft")
    for src in sources_order:
        if src not in ("metatft", "academy"):
            continue
        lib = CompLibrary(catalog, src)
        for cid in lib.comps:
            if cid in seen_ids:
                continue
            det = lib.details(cid)
            if not det:
                continue
            # Do not recommend Hero-Augment-locked comps as emblem pivots (player cannot force without the augment).
            spec = det.get("special_condition") or {}
            if det.get("required_augments") or spec.get("required_augments"):
                continue
            ev = evaluate_emblem_for_comp(catalog, emblem_id, det, emblem_table=tbl)
            if not ev["in_comp"] and ev["fit_score"] < 0.70:
                continue
            st = det.get("stats") or {}
            c_avg = float(st["avg"]) if isinstance(st.get("avg"), (int, float)) else (
                {"S": 4.05, "A": 4.22, "B": 4.38, "C": 4.55, "X": 4.10}.get(str(det.get("tier") or ""), 4.45)
            )
            delta_bonus = 0.0
            if isinstance(ev.get("comp_delta"), (int, float)) and ev["comp_delta"] < 0:
                # Shrink Smeech Lv9 printer deltas so late-game survivorship bias doesn't dominate pivot ranking
                comp_emp_b = next((b for b in (info.get("empirical_builds") or ()) if str(b.get("comp_id")) == str(cid)), None)
                scale = 0.30 if (comp_emp_b and comp_emp_b.get("smeech_biased")) else 1.15
                delta_bonus = min(1.5, (-ev["comp_delta"]) * scale)
            headline_bonus = 0.35 if (ev.get("trait_name") and ev["trait_name"] in str(det.get("name") or "")) else 0.0
            src_pref = 0.20 if src == source else 0.0
            total = ev["fit_score"] + delta_bonus + headline_bonus + max(0.0, (4.70 - c_avg) * 0.75) + src_pref
            if total < 1.15:
                continue
            seen_ids.add(cid)
            scored.append({
                "id": cid,
                "name": det["name"],
                "source": src,
                "avg": round(c_avg, 2),
                "holder_id": ev["holder_id"],
                "holder_name": ev["holder_name"],
                "drop_unit_name": ev["drop_unit_name"],
                "reaches_next_bp": ev["reaches_next_bp"],
                "next_bp": ev["next_bp"],
                "comp_delta": ev["comp_delta"],
                "fit_tag": ev["fit_tag"],
                "summary": ev["summary"],
                "_score": round(total, 3),
            })

    scored.sort(key=lambda r: (-r["_score"], r["avg"], r["name"]))
    return scored[:limit]


def compare_emblem_choices(
    catalog,
    choice_ids: list[str],
    target_comp: str | None = None,
    *,
    source: str = "metatft",
    scan: dict | None = None,
) -> dict:
    """Rank 3-4 Emblem Anvil / Tome of Traits choices for live overlay."""
    tbl = emblem_stats_table(catalog)
    comp_details = None
    if target_comp and catalog:
        for src in (source, "metatft", "academy"):
            if src not in ("metatft", "academy"):
                continue
            det = CompLibrary(catalog, src).details(target_comp)
            if det:
                comp_details = det
                break

    board_trait_ids = {
        str(t.get("id")) for t in ((scan or {}).get("traits") or ()) if isinstance(t, dict) and t.get("id")
    }
    active_trait_ids = {
        str(t.get("id")) for t in ((scan or {}).get("traits") or ())
        if isinstance(t, dict) and t.get("id") and t.get("active")
    }

    ranked = []
    for slot_idx, eid in enumerate(choice_ids[:5]):
        if not eid:
            continue
        ev = evaluate_emblem_for_comp(catalog, eid, comp_details, scan=scan, emblem_table=tbl)
        base_score = 3.20 * float(ev.get("power_score") or 0.5)
        board_bonus = 0.0
        pivots = []
        if comp_details:
            total = base_score * 0.55 + float(ev["fit_score"]) * 1.35
            summary = ev["summary"]
            fit_tag, fit_tone = ev["fit_tag"], ev["fit_tone"]
            advice_line = ev.get("advice_line")
        else:
            tid = ev.get("trait_id")
            if tid and tid in active_trait_ids:
                board_bonus = 0.85
            elif tid and tid in board_trait_ids:
                board_bonus = 0.45
            pivots = best_comps_for_emblem(catalog, eid, source=source, limit=2, emblem_table=tbl)
            best_d = ev.get("best_delta")
            if isinstance(best_d, (int, float)) and best_d < 0:
                d_scale = 0.12 if ev.get("best_delta_biased") else 0.45
                delta_bonus = min(0.65, (-best_d) * d_scale)
            else:
                delta_bonus = 0.0
            total = base_score + board_bonus + delta_bonus
            ac_s = f"专家{ev['academy_tier']}级" if ev.get("academy_tier") else f"{ev['tier']}级"
            bias_suffix = "（含史密奇后期偏差已纠偏）" if ev.get("survivorship_biased") else ""
            if pivots:
                p_names = " / ".join(p["name"] for p in pivots)
                summary = f"均名 {ev['avg']:.2f} · {ac_s}{bias_suffix} → 直通：{p_names}"
            else:
                summary = f"均名 {ev['avg']:.2f} · {ac_s}{bias_suffix}（冲高阶{ev.get('trait_name', '')}）"
            if ev["tier"] == "S" or board_bonus >= 0.85:
                fit_tag, fit_tone = ("契合盘面" if board_bonus >= 0.85 else "T0纹章"), "gold"
            elif ev["tier"] == "A":
                fit_tag, fit_tone = "强势纹章", "good"
            elif ev["tier"] == "C":
                fit_tag, fit_tone = ("后期偏差(C)" if ev.get("survivorship_biased") else "数据偏弱"), "warn"
            else:
                fit_tag, fit_tone = ("后期偏差(B)" if ev.get("survivorship_biased") else "常规纹章"), ("warn" if ev.get("survivorship_biased") else None)
            emp_b = (ev.get("empirical_builds") or [])
            if emp_b:
                b0 = emp_b[0]
                b_note = " · 含9级史密奇偏差" if b0.get("smeech_biased") else ""
                advice_line = f"✨ 实测记录：{b0['comp_name']}（{b0['unit_name']} 均名 {b0['avg']:.2f}，Δ{b0['delta']:+.2f}{b_note}）"
            else:
                advice_line = None

        reasons = [summary]
        if advice_line:
            reasons.append(advice_line)
        ranked.append({
            "slot": slot_idx,
            "id": eid,
            "name": ev["name"],
            "tier": ev["tier"],
            "avg": ev["avg"],
            "score": round(total, 3),
            "fit_tag": fit_tag,
            "fit_tone": fit_tone,
            "summary": summary,
            "advice_line": advice_line,
            "pivot_comps": pivots,
            "reasons": reasons,
        })

    ranked.sort(key=lambda r: (-r["score"], r["avg"], r["slot"]))
    best = ranked[0] if ranked else None
    return {
        "armory_kind": "emblem",
        "target_name": comp_details["name"] if comp_details else None,
        "action": f"优先选「{best['name']}」" if best else "等待识别纹章锻造器",
        "best": best,
        "choices": ranked,
    }
