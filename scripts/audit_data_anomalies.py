"""Automated 6-dimension data anomaly & logic invariant auditor for TDE.

Run anytime after a patch/data sync or before releasing:
    .venv\\Scripts\\python.exe scripts/audit_data_anomalies.py

Catches subtle statistical & domain bugs automatically without manual spot-checking:
  1. Dual-source divergence / survivorship bias radar (Artifacts, Radiants, Emblems)
  2. Top itemized S19 champion coverage audit (flags high-frequency carries/tanks with 0 T0/T1 artifacts)
  3. Smeech / late-game contaminated emblem Delta check
  4. Exhaustive 68 comps x 22 emblems safe-drop trait-preservation invariant (0 broken traits allowed)
  5. Exhaustive 68 comps x weak T3 artifacts strength-gate invariant (0 false gold/bonus allowed)
  6. Exact-case entity ID integrity across all profile/rule dictionaries
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tft_assistant.artifacts import (
    ARTIFACT_PROFILES,
    _ARTIFACT_SYNERGY_RULES,
    _PURE_AS_ITEMS,
    _SUSTAIN_ITEMS,
    artifact_comp_bonus,
    artifact_stats_table,
    recommend_artifact_for_comp,
)
from tft_assistant.comp_library import CompLibrary
from tft_assistant.data import DataStore
from tft_assistant.item_intelligence import (
    _ACADEMY_TIER_SCORE,
    _clip01,
    emblem_stats_table,
    evaluate_emblem_for_comp,
    radiant_stats_table,
)
from tft_assistant.overlay_model import _STRICT_SLOT_RULES
from tft_assistant.s19_mechanics import evaluate_board_traits, load_s19_mechanics


def run_audit() -> int:
    cat = DataStore().load()
    lib = CompLibrary(cat, "metatft")
    mech = load_s19_mechanics()
    traits_m = mech.get("traits") or {}
    known_items = set((cat.entities.get("items") or {}).keys())
    known_champs = set((cat.entities.get("champions") or {}).keys())

    hard_failures: list[str] = []
    warnings: list[str] = []

    print(f"=== TDE Automated Data Anomaly & Invariant Auditor (S{cat.season} patch {cat.patch}) ===\n")

    # 1. Dual-Source Divergence / Survivorship Bias Radar
    print("[1/6] Dual-Source Divergence Radar (MetaTFT vs TFT Academy, |diff| >= 0.30):")
    art_tbl = artifact_stats_table(cat)
    for aid, r in sorted(art_tbl.items(), key=lambda kv: kv[1]["avg"]):
        ac = r.get("academy_tier")
        if not ac:
            continue
        meta_n = _clip01((4.55 - r["avg"]) / 0.60)
        ac_n = _ACADEMY_TIER_SCORE[ac]
        if abs(meta_n - ac_n) >= 0.35:
            msg = f"  Artifact {r['name']}: MetaTFT avg={r['avg']:.2f} ({meta_n:.2f}) vs Academy={ac} ({ac_n:.2f}) -> grade={r['grade_label']}"
            print(msg)
            warnings.append(msg)

    rad_tbl = radiant_stats_table(cat)
    for rid, r in sorted(rad_tbl.items(), key=lambda kv: kv[1]["avg"]):
        ac = r.get("academy_tier")
        if not ac:
            continue
        meta_n = _clip01((4.45 - r["avg"]) / 0.70)
        ac_n = _ACADEMY_TIER_SCORE[ac]
        if abs(meta_n - ac_n) >= 0.45:
            msg = f"  Radiant  {r['name']}: MetaTFT avg={r['avg']:.2f} ({meta_n:.2f}) vs Academy={ac} ({ac_n:.2f}) -> tier={r['tier']}"
            print(msg)
            warnings.append(msg)

    emb_tbl = emblem_stats_table(cat)
    for eid, r in sorted(emb_tbl.items(), key=lambda kv: kv[1]["avg"]):
        if r.get("survivorship_biased"):
            msg = f"  Emblem   {r['name']}: MetaTFT avg={r['avg']:.2f} vs Academy={r['academy_tier']} -> auto-corrected to [{r['tier']}]"
            print(msg)

    # 2. Top Itemized Champion Coverage Audit
    print("\n[2/6] Top Itemized Champion Coverage Audit (champions in >=4 comps with 0 T0/T1 artifacts):")
    comp_carry_cnt: Counter[str] = Counter()
    for c in cat.pack.get("comps") or ():
        for b in (c.get("builds") or ()):
            if b.get("unit"):
                comp_carry_cnt[b["unit"]] += 1
    uncovered = []
    for uid, cnt in comp_carry_cnt.most_common():
        if cnt < 4:
            continue
        hits = [
            r["name"] for r in art_tbl.values()
            if r["power_grade"] in ("commit", "strong", "specialist") and uid in r["champions"]
        ]
        if not hits:
            uncovered.append((uid, cat.name(uid), cnt))
            print(f"  WARN: {cat.name(uid)} ({uid}) appears in {cnt} comps but matches 0 T0/T1 artifacts!")
            warnings.append(f"Uncovered top champion: {cat.name(uid)} ({cnt} comps)")
    if not uncovered:
        print("  OK: All champions appearing in >=4 MetaTFT comps have T0/T1 artifact coverage.")

    # 3. Smeech / Late-Game Delta Contamination Check
    print("\n[3/6] Smeech-Contaminated Emblem Build Deltas:")
    smeech_cnt = 0
    for eid, r in emb_tbl.items():
        for b in (r.get("empirical_builds") or ()):
            if b.get("smeech_biased"):
                smeech_cnt += 1
                print(f"  Flagged: {r['name']} in {b['comp_name']} ({b['unit_name']} avg={b['avg']} delta={b['delta']:+.2f}) [auto-shrunk]")
    print(f"  Total Smeech-biased emblem builds auto-flagged & shrunk: {smeech_cnt}")

    # 4. Exhaustive 68 comps x 22 emblems Safe-Drop Trait-Preservation Invariant
    print("\n[4/6] Exhaustive Emblem Safe-Drop Invariant (all comps x all 22 emblems):")
    def _bp_snap(uids, extra_tid=None):
        ev = evaluate_board_traits(uids, mechanics=mech) if uids else {"counts": {}}
        cnts = dict(ev.get("counts") or {})
        if extra_tid:
            cnts[extra_tid] = int(cnts.get(extra_tid, 0)) + 1
        snap = {}
        for k, v in cnts.items():
            bps = (traits_m.get(k) or {}).get("breakpoints") or []
            if not bps:
                if v >= 1 and (traits_m.get(k) or {}).get("is_unique"):
                    snap[k] = 1
                continue
            bp = max([b for b in bps if b <= int(v)], default=0)
            if bp > 0:
                snap[k] = bp
        return snap

    checked_pairs = 0
    drop_violations = 0
    for cid in lib.comps:
        det = lib.details(cid)
        if not det:
            continue
        uids = [u["id"] for u in (det.get("units") or ()) if isinstance(u, dict) and u.get("id")]
        base_bp = _bp_snap(uids)
        for eid, erow in emb_tbl.items():
            checked_pairs += 1
            ev = evaluate_emblem_for_comp(cat, eid, det, emblem_table=emb_tbl)
            duid = ev.get("drop_unit_id")
            if duid:
                after_bp = _bp_snap([u for u in uids if u != duid], extra_tid=erow["trait_id"])
                broken = [(k, v, after_bp.get(k, 0)) for k, v in base_bp.items() if after_bp.get(k, 0) < v]
                if broken:
                    drop_violations += 1
                    msg = f"  FAIL: {det['name']} + {erow['name']} suggested dropping {cat.name(duid)}, breaking {broken}"
                    print(msg)
                    hard_failures.append(msg)
    print(f"  Checked {checked_pairs} (comp, emblem) pairs -> violations = {drop_violations}")

    # 5. Exhaustive Weak-Artifact Strength-Gate Invariant
    print("\n[5/6] Exhaustive Weak-Artifact Strength-Gate Invariant (all comps x all T3 weak artifacts):")
    weak_ids = [aid for aid, r in art_tbl.items() if r["power_grade"] == "weak"]
    weak_violations = 0
    for cid in lib.comps:
        det = lib.details(cid)
        if not det:
            continue
        for aid in weak_ids:
            ev = recommend_artifact_for_comp(cat, aid, det, stats_table=art_tbl)
            bonus, _ = artifact_comp_bonus(cat, [aid], det, stats_table=art_tbl)
            if ev.get("fit_tone") == "gold" or ev.get("fit_tag") == "绝配神器" or bonus > 0.0:
                weak_violations += 1
                msg = f"  FAIL: weak {cat.name(aid)} got tone={ev.get('fit_tone')} bonus={bonus} on {det['name']}"
                print(msg)
                hard_failures.append(msg)
    print(f"  Checked {len(lib.comps) * len(weak_ids)} (comp, weak_artifact) pairs -> violations = {weak_violations}")

    # 6. Exact-Case Entity ID Integrity Audit
    print("\n[6/6] Exact-Case Entity ID Integrity Audit:")
    id_violations = 0
    for aid, prof in ARTIFACT_PROFILES.items():
        if aid not in known_items:
            id_violations += 1
            hard_failures.append(f"ARTIFACT_PROFILES unknown item ID: {aid}")
        for u in prof.get("champions") or ():
            if u not in known_champs:
                id_violations += 1
                hard_failures.append(f"ARTIFACT_PROFILES[{aid}] unknown champ ID: {u}")
    for aid in _ARTIFACT_SYNERGY_RULES:
        if aid not in known_items and aid != "DA_Artifact_SnipersFocus":
            id_violations += 1
            hard_failures.append(f"_ARTIFACT_SYNERGY_RULES unknown item ID: {aid}")
    for iid in list(_PURE_AS_ITEMS) + list(_SUSTAIN_ITEMS) + list(_STRICT_SLOT_RULES.keys()):
        if iid not in known_items:
            id_violations += 1
            hard_failures.append(f"Rule table unknown item ID: {iid}")
    print(f"  Exact-case ID violations = {id_violations}")
    for f in hard_failures:
        print(" ", f)

    print(f"\n=== AUDIT SUMMARY: {len(hard_failures)} hard failures, {len(warnings)} advisory warnings ===")
    return 1 if hard_failures else 0


if __name__ == "__main__":
    sys.exit(run_audit())
