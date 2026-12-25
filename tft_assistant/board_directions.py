"""Rank local composition references against a 2D board scan with role-tiered weighting and stability filters."""
from collections import Counter, deque
import time

from .comp_library import CompLibrary, _group_damage_type, core_gear
from .lookup import _analyze_augment, hero_augment_unlock
from .s19_mechanics import COLLAB_TRAIT_ID, infer_board_units_from_traits, load_s19_mechanics
from .visual_attributes import base_item_id


def detect_held_emblems(scan, catalog) -> list[dict]:
    """Detect held trait emblems from equipped, bench-equipped, and item-bench inventories."""
    if not scan or not catalog:
        return []
    raw_items = (
        list(scan.get("equipped_items") or [])
        + list(scan.get("bench_equipped_items") or [])
        + list(scan.get("inventory_items") or [])
        + list(scan.get("manual_owned_items") or [])
    )
    ignored = {base_item_id(x) for x in (scan.get("manual_ignored_items") or ()) if x}
    traits_map = catalog.entities.get("traits", {})
    found = []
    seen_traits = set()
    for raw in raw_items:
        iid = base_item_id(raw)
        if not iid or iid in ignored or "Component_" in iid:
            continue
        name = catalog.name(iid) or ""
        if "Emblem" not in iid and not name.endswith(("纹章", "转职", "之徽", "之冕")):
            continue
        trait_id = None
        if iid.endswith("_Emblem"):
            cand_tid = iid[:-7]
            if cand_tid in traits_map:
                trait_id = cand_tid
        if not trait_id:
            stripped = name
            for suffix in ("纹章", "转职", "之徽", "之冕"):
                if stripped.endswith(suffix):
                    stripped = stripped[:-len(suffix)]
                    break
            trait_id = catalog.resolve(stripped, "traits")
        if not trait_id:
            for tid, entry in traits_map.items():
                tnm = entry.get("name") or ""
                if tnm and len(tnm) >= 2 and tnm in name:
                    trait_id = tid
                    break
        if trait_id and trait_id not in seen_traits:
            seen_traits.add(trait_id)
            found.append({
                "item_id": iid,
                "item_name": name,
                "trait_id": trait_id,
                "trait_name": catalog.name(trait_id),
            })
    return found


def _eligible(comp, special, augments, held):
    # A qualifying X guide can also be inferred for a MetaTFT cluster.
    requirements = special or comp
    if requirements.get("requirements_unknown"):
        return False
    required_augments = set(requirements.get("required_augments", ()))
    required_items = Counter(requirements.get("required_items", ()))
    if special:
        return bool((required_augments and required_augments <= augments)
                    or (required_items and required_items <= held))
    # Ordinary guides may explicitly require an emblem or an augment too.
    return required_augments <= augments and required_items <= held


def _role_anchors(entry, comp, library):
    """Extract main carry, main tank, core BiS items, and Stage 1~3 early transition / item-holder units."""
    carry, tank = entry.get("primary"), None
    core_items, carry_items = set(), set()
    carry_damage = "hybrid"
    for role, group in core_gear(entry.get("gear") or ()):
        unit_id = (group.get("unit") or {}).get("id")
        item_ids = [item["id"] for item in group.get("summary") or ()
                    if item.get("id") and "Component_" not in item["id"]][:3]
        core_items.update(item_ids)
        if role == "主C":
            carry = unit_id or carry
            carry_items.update(item_ids)
            carry_damage = _group_damage_type(group)
        elif role == "主坦":
            tank = unit_id
    if tank == carry:
        tank = None

    roster_set = {u["id"] for u in (entry.get("units") or ()) if u.get("id")}
    early_raw = list(comp.get("early_units") or ())
    if not early_raw:
        rel = entry.get("related_academy")
        if rel and rel.get("id") and library.academy:
            for g in library.academy.get("comps", ()):
                if str(g.get("id")) == str(rel["id"]):
                    early_raw = list(g.get("early_units") or ())
                    break
    early_holders = set()
    early_units = set()
    for row in early_raw:
        uid = row.get("id") if isinstance(row, dict) else (row if isinstance(row, str) else None)
        if not uid or uid in roster_set:
            continue
        early_units.add(uid)
        if isinstance(row, dict) and row.get("items"):
            early_holders.add(uid)
    return carry, tank, core_items, early_holders, early_units, carry_items, carry_damage


def _can_craft_from_pools(recipe, bench_parts: Counter, worn_parts: Counter | None = None) -> bool:
    if not recipe or len(recipe) != 2:
        return False
    c1, c2 = recipe[0], recipe[1]
    worn = worn_parts or Counter()
    if c1 == c2:
        return bench_parts.get(c1, 0) >= 2 or (bench_parts.get(c1, 0) >= 1 and worn.get(c1, 0) >= 1)
    return (
        (bench_parts.get(c1, 0) >= 1 and bench_parts.get(c2, 0) >= 1)
        or (bench_parts.get(c1, 0) >= 1 and worn.get(c2, 0) >= 1)
        or (bench_parts.get(c2, 0) >= 1 and worn.get(c1, 0) >= 1)
    )


def _gear_fit(entry, comp, finished, parts, recipes, core_items=None, carry_items=None, carry_damage="hybrid", *, worn_parts=None):
    # Count duplicates in the source build. Also allow the library's displayed
    # alternatives, but don't count a displayed item twice for the same build.
    wanted = Counter(item for build in comp.get("builds", []) for item in build.get("items", [])
                     if "Component_" not in item)
    for group in entry.get("gear") or ():
        for item in group["summary"]:
            wanted.setdefault(item["id"], 1)
    carry_items = set(carry_items or ())
    for item in sorted(carry_items):
        wanted.setdefault(item, 1)
    norm_finished = Counter()
    for k, v in finished.items():
        norm_finished[base_item_id(k)] += v
    all_parts = parts + (worn_parts or Counter())
    matched = list((wanted & norm_finished).elements())
    needed, carry_needed = Counter(), Counter()
    craftable, carry_craftable = [], []
    for item, copies in wanted.items():
        recipe = recipes.get(item, [])
        if len(recipe) != 2:
            continue
        needed.update(recipe * copies)
        if item in carry_items:
            carry_needed.update(recipe * copies)
        if _can_craft_from_pools(recipe, parts, worn_parts):
            craftable.append(item)
            if item in carry_items:
                carry_craftable.append(item)
    # Core carry/tank items carry higher anchor weight (1.35x) than filler items (1.0x).
    core_set = set(core_items or ())
    matched_pts = sum(1.35 if item in core_set else 1.0 for item in matched)
    # Assign shared components to carry recipes first, then count only remaining copies at the lower rate.
    hits = (needed & all_parts).total()
    carry_hits = (carry_needed & all_parts).total()
    craft_pts = .45 * min(2, len(carry_craftable)) + .18 * (len(craftable) > len(carry_craftable))
    points = matched_pts + craft_pts + .26 * carry_hits + .18 * (hits - carry_hits)
    fit = min(1.0, points / max(3.2, finished.total() + .65 * all_parts.total()))
    # Raw uncrafted components alone should never saturate gear fit to 100%.
    if finished.total() == 0:
        fit = min(fit, .62)
    if not carry_craftable and all_parts.total() >= 2 and all_parts.total() + finished.total() >= 3:
        ad_parts = all_parts.get("DA_Component_BFSword", 0) + all_parts.get("DA_Component_RecurveBow", 0)
        ap_parts = all_parts.get("DA_Component_NeedlesslyLargeRod", 0) + all_parts.get("DA_Component_TearOfTheGoddess", 0)
        if ((carry_damage == "ap" and ad_parts >= ap_parts + 2)
                or (carry_damage == "ad" and ap_parts >= ad_parts + 2)):
            fit *= .78
    return fit, matched, craftable, hits, carry_craftable


class BoardScanStabilizer:
    """Anti-occlusion buffer so combat VFX / carousel never drop items/units/traits mid-match."""

    def __init__(self, window_frames: int = 3, max_age_seconds: float = 18.0, equipped_ttl: float = 180.0,
                 *, remember_rageblade=False, roster_ttl=0):
        self.roster_ttl = roster_ttl
        self._last_roster = None
        self.remember_rageblade = remember_rageblade
        self._rageblade_count = 0
        self.window_frames = max(1, int(window_frames))
        self.max_age_seconds = float(max_age_seconds)
        self.equipped_ttl = float(equipped_ttl)
        self._frames: deque[tuple[float, dict]] = deque(maxlen=self.window_frames)
        # Match-level persistence for completed equipped items (item_id -> list of per-copy last_seen_ts)
        self._match_equipped: dict[str, list[float]] = {}
        # Track distinct clean prep stages where an item has fewer live copies than persisted
        # so Reforged / Salvaged / phantom duplicate items decay cleanly after 2 prep rounds.
        self._match_equipped_unseen_prep: dict[str, set[str]] = {}
        # Match-level persistence for confirmed board unit star levels (uid -> highest confirmed stars >= 2)
        self._match_unit_stars: dict[str, int] = {}
        # Match-level persistence for last confirmed recap units (preserved across rounds when player
        # closes the right-side Damage Recap panel, automatically pruned if unit's traits vanish).
        self._match_recap_units: dict[str, dict] = {}
        # Match-level persistence for player HP & monotonic level (carried across dimmed/occluded frames)
        self._match_hp: int | None = None
        self._pending_hp_drop: tuple[int, int] | None = None
        self._match_level: int | None = None
        # Match-level persistence for Gwen Scissors opening encounter
        self._gwen_salvage_encounter: bool = False
        # Latch combat phase per round so tail-end deaths never flicker back into prep dimming mid-round
        self._combat_stage: str | None = None

    def reset(self):
        self._frames.clear()
        self._last_roster = None
        self._match_equipped.clear()
        self._rageblade_count = 0
        self._match_equipped_unseen_prep.clear()
        self._match_unit_stars.clear()
        self._match_recap_units.clear()
        self._match_hp = None
        self._pending_hp_drop = None
        self._match_level = None
        self._gwen_salvage_encounter = False
        self._combat_stage = None

    def stabilize(self, scan: dict, now_ts: float | None = None) -> dict:
        if not isinstance(scan, dict):
            return scan
        ts = time.monotonic() if now_ts is None else float(now_ts)
        # Drop stale frames beyond the short anti-occlusion window
        while self._frames and (ts - self._frames[0][0]) > self.max_age_seconds:
            self._frames.popleft()
        # Expire individual equipped item instances unseen for longer than equipped_ttl
        # (prevents a single phantom duplicate from staying refreshed forever when 1 real copy remains).
        for item_id in list(self._match_equipped.keys()):
            fresh = [seen_ts for seen_ts in self._match_equipped[item_id] if (ts - seen_ts) <= self.equipped_ttl]
            if fresh:
                self._match_equipped[item_id] = fresh
            else:
                del self._match_equipped[item_id]
                self._match_equipped_unseen_prep.pop(item_id, None)

        out = dict(scan)
        recent = [frame for _, frame in self._frames]

        # 1. Carry forward transient missing HUD stage/level/gold/hp on single bad OCR or dimmed frames,
        #    and enforce monotonic level within a match (prevents popup occlusion from dropping Lv5 -> Lv1).
        for key in ("stage", "level", "gold", "hp"):
            if out.get(key) is None:
                for prev in reversed(recent):
                    if prev.get(key) is not None:
                        out[key] = prev[key]
                        break
        cur_lv = out.get("level")
        if isinstance(cur_lv, int) and 1 <= cur_lv <= 11:
            if self._match_level is not None and cur_lv < self._match_level:
                out["level"] = self._match_level
            else:
                self._match_level = cur_lv
        elif cur_lv is None and self._match_level is not None:
            out["level"] = self._match_level
        cur_hp = out.get("hp")
        if isinstance(cur_hp, int) and 1 <= cur_hp <= 100:
            if self._match_hp is not None and (self._match_hp - cur_hp) > 25:
                # Require 2 consecutive consistent frames before accepting a >25 HP plunge
                # (prevents single-frame OCR misreads like 69 -> 30 from triggering low-HP survival mode).
                if self._pending_hp_drop is not None and abs(self._pending_hp_drop[0] - cur_hp) <= 5:
                    self._match_hp = cur_hp
                    self._pending_hp_drop = None
                else:
                    self._pending_hp_drop = (cur_hp, 1)
                    out["hp"] = self._match_hp
            else:
                self._match_hp = cur_hp
                self._pending_hp_drop = None
        elif cur_hp is None and self._match_hp is not None:
            out["hp"] = self._match_hp

        if out.get("gwen_salvage_encounter"):
            self._gwen_salvage_encounter = True
        elif self._gwen_salvage_encounter:
            out["gwen_salvage_encounter"] = True
        if not out.get("has_salvager") and recent:
            if any(prev.get("has_salvager") for prev in recent[-2:]):
                out["has_salvager"] = True

        # 2. Match-persistent equipped completed items: combat/carousel/VFX hide icons often,
        #    while crafted completed items almost never disappear until reforged/salvaged or a new match starts.
        #    - Each copy carries its own last_seen_ts so a phantom duplicate expires independently.
        #    - If a completed item reappears on the item bench (Remover / unit sold), deduct it immediately.
        #    - On clean prep frames (outside combat with visible board items), copies unseen across 2+
        #      distinct prep stages are evicted (handles Reforger / Salvage Bin cleanly without combat flicker).
        cur_eq = Counter(out.get("equipped_items") or [])
        cur_bench_eq = Counter(out.get("bench_equipped_items") or [])
        cur_inv_finished = Counter(
            k for k in (out.get("inventory_items") or []) if k and "Component_" not in k
        )
        cur_finished_eq = Counter({k: v for k, v in (cur_eq + cur_bench_eq).items() if "Component_" not in k})
        for item_id, inv_cnt in cur_inv_finished.items():
            if inv_cnt > 0 and item_id in self._match_equipped:
                slots = self._match_equipped[item_id]
                live_cnt = cur_finished_eq.get(item_id, 0)
                if live_cnt < len(slots):
                    keep = max(live_cnt, len(slots) - inv_cnt)
                    if keep <= 0:
                        del self._match_equipped[item_id]
                        self._match_equipped_unseen_prep.pop(item_id, None)
                    else:
                        slots.sort(reverse=True)
                        self._match_equipped[item_id] = slots[:keep]
        for item_id, cnt in cur_finished_eq.items():
            slots = sorted(self._match_equipped.get(item_id) or [], reverse=True)
            if cnt >= len(slots):
                self._match_equipped[item_id] = [ts] * cnt
                self._match_equipped_unseen_prep.pop(item_id, None)
            else:
                # Refresh ONLY the live observed copies; leave excess unseen copies aging out.
                self._match_equipped[item_id] = [ts] * cnt + slots[cnt:]

        # Clean prep-round eviction for Reforger / Salvage Bin / phantom extra copies
        cur_stage_prep = str(out.get("stage") or "")
        is_clean_prep = bool(
            cur_stage_prep
            and not out.get("in_combat")
            and (out.get("prep_confirmed") or cur_finished_eq.total() >= 1)
        )
        if is_clean_prep:
            for item_id in list(self._match_equipped.keys()):
                slots = self._match_equipped[item_id]
                live_cnt = cur_finished_eq.get(item_id, 0)
                if live_cnt >= len(slots):
                    self._match_equipped_unseen_prep.pop(item_id, None)
                    continue
                unseen = self._match_equipped_unseen_prep.setdefault(item_id, set())
                unseen.add(cur_stage_prep)
                if len(unseen) >= 2:
                    if live_cnt <= 0:
                        del self._match_equipped[item_id]
                    else:
                        self._match_equipped[item_id] = sorted(slots, reverse=True)[:live_cnt]
                    self._match_equipped_unseen_prep.pop(item_id, None)

        merged_eq = Counter(cur_eq)
        for item_id, slots in self._match_equipped.items():
            saved_cnt = len(slots)
            already = merged_eq[item_id] + cur_bench_eq[item_id] + cur_inv_finished[item_id]
            if saved_cnt > already:
                merged_eq[item_id] += (saved_cnt - already)
        # Also carry forward any short-window equipped components (never re-add completed items now on the item bench,
        # and never resurrect a consumed loose component right after a new completed item was crafted onto a unit!)
        if recent:
            for prev in recent[-2:]:
                prev_eq = Counter(prev.get("equipped_items") or [])
                prev_fin_total = sum(c for k, c in prev_eq.items() if k and "Component_" not in k)
                cur_fin_total = sum(c for k, c in cur_eq.items() if k and "Component_" not in k)
                crafted_new_finished = cur_fin_total > prev_fin_total
                if prev_eq.total() > cur_eq.total():
                    for item, cnt in prev_eq.items():
                        if cur_inv_finished.get(item, 0) > 0:
                            continue
                        if crafted_new_finished and "Component_" in str(item):
                            continue
                        if cnt > merged_eq[item]:
                            merged_eq[item] = cnt
        if self.remember_rageblade:
            # Require two independent raw sightings. Never use carried frames
            # as evidence, or count a move to bench/inventory as a second copy.
            family = 'DA_GuinsoosRageblade'
            def count_blades(frame):
                return sum(base_item_id(item) == family
                           for field in ('equipped_items', 'bench_equipped_items', 'inventory_items')
                           for item in frame.get(field) or ())

            visible = count_blades(scan)
            if visible and recent:
                confirmed = min(visible, max(map(count_blades, recent)))
                self._rageblade_count = max(self._rageblade_count, confirmed)
            for item in list(merged_eq):
                if base_item_id(item) == family:
                    merged_eq[item] = cur_eq[item]
            saved = max((len(slots) for item, slots in self._match_equipped.items()
                         if base_item_id(item) == family), default=0)
            carried = max(0, max(saved, self._rageblade_count) - visible)
            if carried:
                merged_eq[family] += carried
            out['rageblade_visible'] = visible
            out['rageblade_carried'] = carried
        if merged_eq.total() > cur_eq.total():
            out["equipped_items"] = list(merged_eq.elements())

        # 2.5 Combat vs Prep phase tracking: once combat starts on a stage (e.g. 3-5), keep in_combat=True
        #     until the stage advances to the next round (e.g. 3-6) or prep is explicitly confirmed.
        cur_stage = out.get("stage")
        if out.get("prep_confirmed"):
            self._combat_stage = None
            out["in_combat"] = False
        elif out.get("in_combat"):
            self._combat_stage = cur_stage or "__combat__"
            out["in_combat"] = True
        elif self._combat_stage is not None:
            if cur_stage and self._combat_stage != "__combat__" and cur_stage != self._combat_stage:
                self._combat_stage = None
                out["in_combat"] = False
            else:
                out["in_combat"] = True
        else:
            out["in_combat"] = False

        # 3. Board recap units anti-occlusion: during combat never drop previously seen units as they die;
        #    during prep preserve last confirmed units when panel flickers empty or player switches to leaderboard,
        #    pruning any cached unit whose traits have vanished from the current left rail.
        cur_recap = list(out.get("recap_units") or [])
        if out.get("in_combat"):
            merged_recap = {u["id"]: u for u in cur_recap if isinstance(u, dict) and u.get("id")}
            for prev in reversed(recent):
                for u in (prev.get("recap_units") or []):
                    if isinstance(u, dict) and u.get("id") and u["id"] not in merged_recap:
                        merged_recap[u["id"]] = u
            if merged_recap:
                out["recap_units"] = list(merged_recap.values())
        elif not cur_recap:
            restored = None
            for prev in reversed(recent):
                if prev.get("recap_units"):
                    restored = list(prev["recap_units"])
                    break
            if restored is None and self._match_recap_units:
                restored = list(self._match_recap_units.values())
            if restored:
                cur_trait_ids = {
                    t.get("id") for t in (out.get("traits") or ())
                    if isinstance(t, dict) and t.get("id")
                }
                if cur_trait_ids:
                    mech = load_s19_mechanics()
                    champs_meta = mech.get("champions") or {}
                    t_meta = mech.get("traits") or {}
                    overflow_possible = len(cur_trait_ids) >= 8
                    kept = []
                    for u in restored:
                        uid = u.get("id") if isinstance(u, dict) else None
                        if not uid:
                            continue
                        ct = [
                            t for t in ((champs_meta.get(uid) or {}).get("traits") or ())
                            if t in t_meta and t != COLLAB_TRAIT_ID
                        ]
                        if not ct:
                            kept.append(u)
                        elif overflow_possible:
                            if any(t in cur_trait_ids for t in ct):
                                kept.append(u)
                        else:
                            if all(t in cur_trait_ids for t in ct):
                                kept.append(u)
                    if kept:
                        out["recap_units"] = kept
                else:
                    out["recap_units"] = restored

        # Update match-level recap unit snapshot whenever the right-side Recap panel actually yields units.
        # Guard against a 1-2 unit partial early-combat damage tick overwriting a full 7-9 unit board snapshot!
        if cur_recap:
            if out.get("in_combat") or (len(self._match_recap_units) >= 4 and len(cur_recap) <= 2):
                for u in (out.get("recap_units") or cur_recap):
                    if isinstance(u, dict) and u.get("id"):
                        self._match_recap_units[u["id"]] = dict(u)
            else:
                self._match_recap_units = {
                    u["id"]: dict(u) for u in cur_recap if isinstance(u, dict) and u.get("id")
                }

        # TW damage panel may only appear once per round. Keep raw observations
        # for the locked roster only, separate from strategy and star tracking.
        if self.roster_ttl:
            if self._last_roster and ts - self._last_roster[0] > self.roster_ttl:
                self._last_roster = None
            ids = {u['id'] for u in cur_recap if isinstance(u, dict) and u.get('id')}
            if scan.get('recap_side') == 'opponent':
                ids = set()
            previous = self._last_roster[1] if self._last_roster else set()
            level = out.get('level') or 0
            if ids and not (ids < previous and len(ids) < level):
                stars = {u['id']: u['stars'] for u in cur_recap if isinstance(u, dict)
                         and u.get('id') in ids and u.get('stars_known') and u.get('stars') in (1, 2, 3, 4)}
                self._last_roster = (ts, ids, stars)
            if self._last_roster:
                out['roster_ids'] = sorted(self._last_roster[1])
                out['roster_stars'] = dict(self._last_roster[2])
                out['roster_cached'] = self._last_roster[0] != ts

        # 3.5 Latch confirmed 2★ / 3★ star levels per board unit so transient star-OCR flickers never
        #     re-highlight already 2-star non-3-star core cards in the shop.
        for u in (out.get("recap_units") or ()):
            if isinstance(u, dict) and u.get("id") and u.get("stars_known"):
                st = u.get("stars")
                if isinstance(st, int) and st >= 2:
                    uid = u["id"]
                    self._match_unit_stars[uid] = max(self._match_unit_stars.get(uid, 0), st)
        if self._match_unit_stars:
            patched_recap = []
            for u in (out.get("recap_units") or ()):
                if isinstance(u, dict) and u.get("id") in self._match_unit_stars:
                    latched = self._match_unit_stars[u["id"]]
                    cur_st = u.get("stars") if u.get("stars_known") and isinstance(u.get("stars"), int) else 0
                    if latched > cur_st:
                        u = {**u, "stars": latched, "stars_known": True}
                patched_recap.append(u)
            if patched_recap:
                out["recap_units"] = patched_recap
            out["unit_stars"] = dict(self._match_unit_stars)

        # 4. Left traits anti-occlusion: if a frame drops >=2 traits abruptly (<12s), merge recent active traits;
        #    if all visible active traits still match the prior frame (e.g. item-hover tooltip covering bottom grey
        #    traits), also preserve the occluded bottom grey traits so board inference doesn't flicker to 0!
        cur_traits = list(out.get("traits") or [])
        if recent:
            prev_ts, prev_frame = self._frames[-1]
            prev_traits = list(prev_frame.get("traits") or [])
            if (ts - prev_ts) <= 12.0 and len(prev_traits) >= len(cur_traits) + 2:
                by_id = {t["id"]: t for t in cur_traits if t.get("id")}
                cur_active_sig = {
                    t["id"]: int(t.get("count") or 0)
                    for t in cur_traits
                    if t.get("id") and t.get("active")
                }
                prev_active_sig = {
                    t["id"]: int(t.get("count") or 0)
                    for t in prev_traits
                    if t.get("id") and t.get("active")
                }
                tooltip_occluded = bool(
                    cur_active_sig
                    and all(prev_active_sig.get(tid) == cnt for tid, cnt in cur_active_sig.items())
                )
                for t in prev_traits:
                    tid = t.get("id")
                    if tid and tid not in by_id and (t.get("active") or tooltip_occluded):
                        by_id[tid] = t
                out["traits"] = list(by_id.values())

        # Store raw (un-merged) snapshot so expired occlusions naturally age out after window_frames
        self._frames.append((ts, dict(scan)))
        return out


class DirectionStabilizer:
    """Hysteresis filter preventing #1 recommendation from flip-flopping on narrow score noise."""

    def __init__(self, switch_margin: float = 4.0, confirm_frames: int = 2):
        self.switch_margin = float(switch_margin)
        self.confirm_frames = max(1, int(confirm_frames))
        self._scope: tuple[str, str] | None = None
        self.current_top_id: str | None = None
        self._challenger_id: str | None = None
        self._challenger_streak: int = 0

    def reset(self):
        self._scope = None
        self.current_top_id = None
        self._challenger_id = None
        self._challenger_streak = 0

    def apply(self, rec: dict, *, source: str = "metatft", goal: str = "win", excluded_comps=None, allowed_comps=None) -> dict:
        candidates = list((rec or {}).get("candidates") or [])
        if not candidates:
            return rec
        scope = (str(source), str(goal))
        if self._scope != scope:
            self.reset()
            self._scope = scope

        excluded = {str(c) for c in (excluded_comps or ()) if c}
        allowed = {str(c) for c in (allowed_comps or ()) if c}
        if self.current_top_id and (self.current_top_id in excluded or (allowed and self.current_top_id not in allowed)):
            self.current_top_id = None
            self._challenger_id = None
            self._challenger_streak = 0

        leader = candidates[0]
        leader_id = str(leader["id"])

        if not self.current_top_id:
            self.current_top_id = leader_id
            return rec

        if leader_id == self.current_top_id:
            self._challenger_id = None
            self._challenger_streak = 0
            return rec

        # Locate incumbent in full ranked lookup (or current candidates)
        by_id = rec.get("by_id") or {}
        incumbent = next((c for c in candidates if str(c["id"]) == self.current_top_id), None)
        if incumbent is None:
            incumbent = by_id.get(self.current_top_id)
        if incumbent is None:
            self.current_top_id = leader_id
            self._challenger_id = None
            self._challenger_streak = 0
            return rec

        margin = float(leader["score"]) - float(incumbent["score"])
        if margin >= self.switch_margin:
            self.current_top_id = leader_id
            self._challenger_id = None
            self._challenger_streak = 0
            return rec

        # Challenger leads by less than switch_margin: require consecutive confirmation frames
        if self._challenger_id == leader_id and margin > 0.5:
            self._challenger_streak += 1
        else:
            self._challenger_id = leader_id
            self._challenger_streak = 1

        if self._challenger_streak >= self.confirm_frames and margin > 0.5:
            self.current_top_id = leader_id
            self._challenger_id = None
            self._challenger_streak = 0
            return rec

        # Keep incumbent pinned at #1 to eliminate flicker
        rest = [c for c in candidates if str(c["id"]) != self.current_top_id]
        reordered = [incumbent, *rest][:len(candidates)]
        updated = dict(rec)
        updated["candidates"] = reordered
        if updated.get("stage_phase") != "early":
            updated["headline"] = f"优先考虑「{reordered[0]['name']}」，再根据后续来牌调整。"
        return updated


def recommend_directions(scan, catalog, source="metatft", goal="win", limit=5,
                         owned_augments=None, excluded_comps=None, allowed_comps=None):
    """Score the full qualified pool with role-tiered weighting (Carry > Tank > Early Holder > Filler).

    Match lists use catalog IDs except for traits, which use CompLibrary names.
    Visible boards weight gear, traits and heroes at 35%, 25% and 40%, shifting to
    50%, 25% and 25% with two or more components on sparse Stage 1–2 boards.
    Hidden boards weight gear, traits and carry/tank shop at 58%, 38% and 4%.
    Scores blend fit (85%) with the source's strength metric (15%).
    """
    library = CompLibrary(catalog, source)
    goal = goal if goal in library.rankings else "win"
    entries = library.entries(goal, limit=None)
    # Academy snapshots may omit trait data for every guide. Keep one scale
    # across candidates from the same source, including partially mapped rows.
    trait_weight = .25 if any(entry["traits"] for entry in entries) else 0
    strengths = {str(row["comp"]["id"]): row["strength"] for row in library.rankings[goal]}
    recipes = library.academy.get("recipes") or catalog.pack.get("recipes", {})
    parts = Counter(scan.get("inventory_components") or {})
    worn_parts = Counter(
        item for item in (
            list(scan.get("equipped_items") or [])
            + list(scan.get("bench_equipped_items") or [])
        )
        if item and "Component_" in str(item)
    )
    held = (
        Counter(scan.get("equipped_items") or [])
        + Counter(scan.get("bench_equipped_items") or [])
        + Counter(scan.get("inventory_items") or [])
    )
    for mi in (scan.get("manual_owned_items") or ()):
        if mi:
            held[base_item_id(mi)] += 1
    for ig in (scan.get("manual_ignored_items") or ()):
        if ig:
            held.pop(base_item_id(ig), None)
    finished = Counter({key: n for key, n in held.items() if "Component_" not in key and key not in parts})
    if isinstance(owned_augments, str):
        owned_augments = [owned_augments]
    augments = {catalog.resolve(key, "augments") or key for key in owned_augments or () if key}
    aug_features = {aid: _analyze_augment(catalog, aid) for aid in augments}
    held_emblems = detect_held_emblems(scan, catalog)
    from .artifacts import artifact_comp_bonus, artifact_stats_table, is_artifact_item
    held_artifacts = [iid for iid in finished if is_artifact_item(iid)]
    art_stats = artifact_stats_table(catalog) if held_artifacts else None
    board = {unit["id"] for unit in scan.get("recap_units", []) if unit.get("id")}
    # Include confirmed/inferred starred units (e.g. 2★ Jax bought from shop) and Stage 1-2 pairs!
    unit_stars: dict[str, int] = {}
    for uid, st in (scan.get("unit_stars") or {}).items():
        if uid and isinstance(st, int) and st >= 1:
            unit_stars[str(uid)] = max(unit_stars.get(str(uid), 0), st)
    for u in (scan.get("recap_units") or ()):
        if isinstance(u, dict) and u.get("id") and u.get("stars_known") and isinstance(u.get("stars"), int):
            unit_stars[str(u["id"])] = max(unit_stars.get(str(u["id"]), 0), int(u["stars"]))
    for uid, st in (scan.get("manual_unit_stars") or {}).items():
        if uid and isinstance(st, int) and st >= 1:
            unit_stars[str(uid)] = int(st)
    stage1_owned = {
        str(uid): int(cnt) for uid, cnt in (scan.get("stage1_owned_counts") or {}).items()
        if uid and isinstance(cnt, int) and cnt >= 1
    }
    match_bought = {
        str(uid): int(cnt) for uid, cnt in (scan.get("match_bought_counts") or {}).items()
        if uid and isinstance(cnt, int) and cnt >= 1
    }
    stage_pre = str(scan.get("stage") or "").split("-")[0]
    stage_num_pre = int(stage_pre) if stage_pre.isdigit() else None
    early_bought_counts = dict(stage1_owned)
    if stage_num_pre is None or stage_num_pre <= 3:
        for uid, cnt in match_bought.items():
            early_bought_counts[uid] = max(early_bought_counts.get(uid, 0), cnt)
    for uid, st in unit_stars.items():
        if st >= 2:
            board.add(uid)
    for uid, cnt in early_bought_counts.items():
        if cnt >= 2:
            board.add(uid)
            if cnt >= 3:
                unit_stars[uid] = max(unit_stars.get(uid, 0), 2)
        elif (stage_num_pre is None or stage_num_pre <= 3) and cnt >= 1:
            # In Stages 1-3, even a single shop-bought 2-3 cost unit sitting on bench is real direction evidence.
            c_cost = int((catalog.entities.get("champions") or {}).get(uid, {}).get("cost") or 1)
            if c_cost >= 2:
                board.add(uid)
    # Enrich board with 100%-certain trait-deduced champions when Damage Recap panel is closed or partial.
    if scan.get("traits"):
        inferred_res = infer_board_units_from_traits(
            scan.get("traits"),
            level=scan.get("level"),
            seed_units=board,
            bought_units=set(early_bought_counts),
            unlocked_units=set(scan.get("unlocked_units") or ()),
            equipped_items=list(scan.get("equipped_items") or ()) + list(scan.get("inventory_items") or ()),
        )
        board |= set(inferred_res.get("certain") or ())
    stage1_owned = early_bought_counts
    shop = {key for key in scan.get("shop_units", []) if key}
    traits = {trait.get("name") or catalog.name(trait["id"]): 1.0 if trait.get("active") else .35
              for trait in scan.get("traits", [])}
    active = sum(weight == 1 for weight in traits.values())
    stage = str(scan.get("stage") or "").split("-")[0]
    stage_num = int(stage) if stage.isdigit() else None
    early_transition = (stage_num is None or stage_num <= 3)
    evidence = len(board) + active + finished.total() + bool(parts)
    early = stage_num is None or stage_num <= 2 or evidence < 2
    summary = (f"上场英雄 {len(board)} 名，激活羁绊 {active} 个，成装 {finished.total()} 件，"
               f"库存散件 {parts.total()} 件，商店英雄 {len(shop)} 种")

    def names(keys):
        return "、".join(catalog.name(key) for key in keys)

    excluded = {str(cid) for cid in (excluded_comps or ()) if cid}
    allowed = {str(cid) for cid in (allowed_comps or ()) if cid}
    # Safety net: if player intentionally picked a Hero Augment whose exclusive comp is outside their Comp Pool,
    # temporarily unblock that unlocked comp so they never have to Alt-Tab mid-game to reconfigure their pool!
    if allowed and augments:
        for aid in augments:
            u_info = hero_augment_unlock(catalog, aid)
            if u_info and u_info.get("id"):
                allowed.add(str(u_info["id"]))
                # Also allow matching MetaTFT comp if the player is on MetaTFT source
                u_unit = str(u_info.get("unit") or "")
                if u_unit:
                    for e in entries:
                        if u_unit in str(e.get("name") or "") and str(e.get("id")) not in excluded:
                            allowed.add(str(e["id"]))
    lib_by_id = {str(e["id"]): library for e in entries}
    if source != "custom" and any(cid.startswith("custom:") for cid in allowed):
        try:
            custom_lib = CompLibrary(catalog, "custom")
            for c_entry in custom_lib.entries(goal, limit=None):
                cid = str(c_entry["id"])
                if cid in allowed and cid not in lib_by_id:
                    entries.append(c_entry)
                    lib_by_id[cid] = custom_lib
                    strengths.setdefault(cid, 0.72)
        except Exception:
            pass
    ranked = []
    for entry in entries:
        key = entry["id"]
        if str(key) in excluded:
            continue
        if allowed and str(key) not in allowed:
            continue
        entry_lib = lib_by_id.get(str(key), library)
        comp = entry_lib.comps[key]
        if not _eligible(comp, entry["special_condition"], augments, held):
            continue
        carry, tank, core_items, early_holders, early_units, carry_items, carry_damage = _role_anchors(
            entry, comp, entry_lib,
        )
        item_fit, items, crafts, hits, carry_craftable = _gear_fit(
            entry, comp, finished, parts, recipes, core_items=core_items,
            carry_items=carry_items, carry_damage=carry_damage, worn_parts=worn_parts,
        )
        shared = [name for name in entry["traits"] if name in traits]
        trait_fit = sum(traits[name] for name in shared) / max(3, len(traits))
        roster = list(dict.fromkeys(unit["id"] for unit in entry["units"]))
        matched = [unit for unit in roster if unit in board]
        matched_early = [u for u in early_units if u in board] if early_transition else []
        matched_holders = [u for u in early_holders if u in board] if early_transition else []
        shop_hits = [unit for unit in roster if unit in shop]

        # Role-tiered unit weighting: Carry (2.6~3.0x) > Tank (2.0~2.2x) > Early Holder (1.4x in Stg1-3) > Filler (1.0x)
        carry_extra = 1.6 if early_transition else 2.0
        tank_extra = 1.0 if early_transition else 1.2
        if board:
            points = (
                len(matched)
                + (carry_extra if carry and carry in board else 0.0)
                + (tank_extra if tank and tank in board else 0.0)
                + 1.4 * len(matched_holders)
                + 0.85 * (len(matched_early) - len(matched_holders))
            )
            denom = max(4.0, len(board) + (carry_extra if carry else 0.0) + (tank_extra if tank else 0.0) * 0.5)
            # Restrained shop bonus: focus on carry/tank shop hits so filler shop cards don't shake rankings
            shop_bonus = (
                (0.045 if carry and carry in shop else 0.0)
                + (0.030 if tank and tank in shop else 0.0)
                + 0.010 * sum(1 for u in shop_hits if u not in (carry, tank))
            )
            unit_fit = min(1.0, points / denom + shop_bonus)
            fit = (.30 * item_fit + trait_weight * trait_fit + .45 * unit_fit) / (.75 + trait_weight)
            badge = f"{len(items)}成装·{len(shared)}羁绊·{len(matched) + len(matched_early)}英雄"
        else:
            # Recap panel hidden: keep traits & gear balanced; give carry/tank shop hits meaningful weight
            shop_pts = (
                (0.55 if carry and carry in shop else 0.0)
                + (0.40 if tank and tank in shop else 0.0)
                + (0.20 if early_transition and any(u in shop for u in early_holders) else 0.0)
                + 0.14 * sum(1 for u in shop_hits if u not in (carry, tank))
            )
            shop_fit = min(1.0, shop_pts)
            t_w = .46 if trait_weight else 0
            fit = (.44 * item_fit + t_w * trait_fit + .10 * shop_fit) / (.54 + t_w)
            badge = f"{len(items)}成装·{len(shared)}羁绊" + (f"·商店{len(shop_hits)}" if shop_hits else "")

        # Anchor guards: never push a 0-card comp (especially a reroll comp) to the top purely from components.
        has_board_evidence = bool(len(board) >= 2 or active >= 1)
        matched_total = len(matched) + len(matched_early)
        carry_seen = bool(carry and (carry in board or carry in shop))
        tank_seen = bool(tank and (tank in board or tank in shop))
        pace_lbl = str(entry.get("pace_badge") or "")
        level_lbl = str(entry.get("levelling") or "")
        is_low_reroll = pace_lbl in ("5级赌狗", "6级赌狗") or level_lbl in ("lvl 5", "lvl 6")
        is_mid_reroll = pace_lbl == "7级赌狗" or level_lbl == "lvl 7"
        if has_board_evidence and matched_total == 0 and not shared and not carry_seen:
            fit *= .55
        if is_low_reroll and not carry_seen and matched_total < 2:
            # Low-cost reroll comps require seeing the core carry or at least 2 roster/early cards.
            fit *= .48 if matched_total == 0 else .72
        elif is_mid_reroll and not carry_seen and matched_total == 0 and not tank_seen:
            fit *= .62
        strength = strengths[key]
        req_augs = set((entry["special_condition"] or comp).get("required_augments", ()))
        rec_augs = set(comp.get("recommended_augments", ()))
        matched_req_augs = sorted(req_augs & augments)
        matched_rec_augs = sorted((rec_augs & augments) - req_augs)
        aug_bonus = (0.28 if matched_req_augs else 0.0) + min(0.12, 0.06 * len(matched_rec_augs))
        # Dynamic owned-augment synergy (trait emblems, reroll pace, fast-8/9 econ, AD/AP bias)
        aug_synergy_reasons = []
        aug_synergy_pts = 0.0
        is_fast_comp = pace_lbl in ("速8", "速9") or level_lbl in ("fast 8", "fast 9")
        entry_trait_set = set(entry.get("traits") or ())
        for aid, af in aug_features.items():
            if aid in req_augs or aid in rec_augs:
                continue
            tags_a = af.get("tags") or set()
            pure_econ_a = ("econ" in tags_a) and not (tags_a & {"combat", "items", "trait"})
            if af.get("is_trait_specific") and any(t in entry_trait_set for t in af.get("linked_traits") or ()):
                aug_synergy_pts += 0.15
                aug_synergy_reasons.append(f"已选强化「{af['name']}」契合羁绊")
            elif af.get("pace_bias") == "reroll" and (is_low_reroll or is_mid_reroll):
                aug_synergy_pts += 0.10
                aug_synergy_reasons.append(f"已选「{af['name']}」利好赌狗追三")
            elif (af.get("pace_bias") == "fast_level" or pure_econ_a) and is_fast_comp:
                aug_synergy_pts += 0.08
                aug_synergy_reasons.append(f"已选「{af['name']}」利好运营上高费")
            elif af.get("damage_bias") in ("ad", "ap") and af.get("damage_bias") == carry_damage:
                aug_synergy_pts += 0.06
        matched_emblems = [e for e in held_emblems if e["trait_name"] in entry_trait_set]
        emblem_bonus = 0.0
        emblem_notes = []
        if matched_emblems:
            from .item_intelligence import emblem_stats_table, evaluate_emblem_for_comp
            _emb_tbl = emblem_stats_table(catalog)
            _det_for_emb = entry_lib.details(key)
            for me in matched_emblems[:2]:
                ev_e = evaluate_emblem_for_comp(catalog, me["item_id"], _det_for_emb, emblem_table=_emb_tbl)
                if ev_e.get("prismatic_jump") or (isinstance(ev_e.get("comp_delta"), (int, float)) and ev_e["comp_delta"] <= -0.40):
                    emblem_bonus += 0.22
                elif ev_e.get("reaches_next_bp"):
                    emblem_bonus += 0.18
                else:
                    emblem_bonus += 0.14
                emblem_notes.append(f"【{me['item_name']}】{ev_e['summary']}")
            emblem_bonus = min(0.28, round(emblem_bonus, 3))
        art_bonus, art_reasons = (
            artifact_comp_bonus(catalog, held_artifacts, entry_lib.details(key), stats_table=art_stats)
            if held_artifacts else (0.0, [])
        )
        # Early/mid 2★ reroll main-carry jackpot bonus (e.g. natural 2★ Jax / Kennen / Seraphine in Stage 2-3!)
        reroll_star_bonus = 0.0
        reroll_star_reason = None
        if (is_low_reroll or is_mid_reroll) and carry and (stage_num is None or stage_num <= 4):
            c_stars = unit_stars.get(carry, 0)
            if c_stars >= 3:
                reroll_star_bonus = 0.24
                reroll_star_reason = f"★ 已追出三星主C {catalog.name(carry)}（天胡锁阵信号）"
            elif c_stars >= 2:
                reroll_star_bonus = 0.16 if is_low_reroll else 0.12
                reroll_star_reason = f"★ 已持有二星主C {catalog.name(carry)}（天胡赌狗信号）"
            elif is_low_reroll and stage1_owned.get(carry, 0) >= 2:
                reroll_star_bonus = 0.06
                reroll_star_reason = f"开局已有 {catalog.name(carry)} 对子"
        effective_fit = min(
            1.0,
            fit + aug_bonus + min(0.22, aug_synergy_pts) + emblem_bonus + art_bonus + reroll_star_bonus,
        )
        # Never let a 0-card reroll comp float into Top 3 without seeing its core carry.
        if is_low_reroll and not carry_seen and matched_total == 0:
            effective_fit = round(effective_fit * .80, 6)
        elif is_mid_reroll and not carry_seen and matched_total == 0 and not tank_seen:
            effective_fit = round(effective_fit * .88, 6)
        avg_val = entry["stats"].get("avg") if isinstance(entry.get("stats"), dict) else None
        win_val = entry["stats"].get("win") if isinstance(entry.get("stats"), dict) else None
        top4_val = entry["stats"].get("top4") if isinstance(entry.get("stats"), dict) else None
        avg_placement = float(avg_val) if type(avg_val) in (int, float) else 9.0
        win_rate = float(win_val) if type(win_val) in (int, float) else -1.0
        top4_rate = float(top4_val) if type(top4_val) in (int, float) else -1.0
        if goal == "win" and win_rate >= 0.0:
            goal_tie = max(0.0, min(1.0, win_rate))
        elif goal == "top4" and top4_rate >= 0.0:
            goal_tie = max(0.0, min(1.0, top4_rate))
        else:
            goal_tie = max(0.0, min(1.0, (8.0 - avg_placement) / 5.0)) if avg_placement < 9.0 else float(strength)
        score = round(100.0 * effective_fit + 0.40 * goal_tie + 0.05 * float(strength), 4)
        reasons = []
        if reroll_star_reason:
            reasons.append(reroll_star_reason)
        if art_reasons:
            reasons.extend(art_reasons[:2])
        if matched_emblems:
            if emblem_notes:
                reasons.append("已持转职：" + " / ".join(emblem_notes[:2]))
            else:
                reasons.append("已持有 " + "、".join(e["item_name"] for e in matched_emblems[:2]) + " · 直通高羁绊变阵")
        if carry_craftable:
            reasons.append("可直合主C核心装 " + names(carry_craftable[:2]))
        if matched_req_augs:
            reasons.append("已选专属强化 " + names(matched_req_augs))
        if matched_rec_augs:
            reasons.append("已选推荐强化 " + names(matched_rec_augs))
        for sr in aug_synergy_reasons[:2]:
            reasons.append(sr)
        if items:
            reasons.append("成装契合 " + names(items))
        if hits:
            other_crafts = [item for item in crafts if item not in carry_craftable[:2]]
            reasons.append(f"可用散件 {hits} 件" + ("，可合成选项有 " + names(other_crafts) if other_crafts else ""))
        if shared:
            reasons.append("羁绊契合 " + "、".join(name if traits[name] == 1 else name + "（未激活）"
                                             for name in shared))
        if matched:
            def _unit_label(uid):
                nm = catalog.name(uid)
                if uid == carry:
                    return nm + "（主C）"
                if uid == tank:
                    return nm + "（主坦）"
                return nm
            reasons.append("已上场 " + "、".join(_unit_label(unit) for unit in matched))
        if matched_early:
            early_labels = [
                catalog.name(u) + ("（持装打工）" if u in matched_holders else "（过渡）")
                for u in matched_early[:3]
            ]
            reasons.append("前期打工契合 " + "、".join(early_labels))
        if shop_hits:
            reasons.append("商店可见 " + names(shop_hits))
        if entry_lib.source == "custom":
            reasons.append("玩家自建阵容")
        elif entry_lib.source == "academy":
            reasons.append(f"TFT Academy 专家评级 {entry['tier']}")
        else:
            metric = {"win": "吃鸡率", "top4": "前四率", "placement": "均衡均名"}[goal]
            reasons.append(f"MetaTFT 平滑{metric}排名得分 {strength * 100:.1f}/100")
        ranked.append({
            "id": key, "name": entry["name"], "score": score, "fit_pct": round(100 * effective_fit),
            "badge": badge,
            "primary": carry,
            "tank": tank,
            "roster": roster,
            "win_rate": win_rate,
            "top4_rate": top4_rate,
            "avg_placement": avg_placement,
            "strength": float(strength),
            "matched_items": items, "craftable_items": crafts, "component_hits": hits,
            "carry_craftable": carry_craftable,
            "matched_traits": shared, "matched_units": matched, "matched_early": matched_early,
            "shop_hits": shop_hits,
            "matched_augments": matched_req_augs + matched_rec_augs,
            "missing_units": [unit for unit in roster if unit not in board], "reasons": reasons,
        })

    def _goal_tiebreak(row):
        if goal == "win":
            return (-row["win_rate"], -row["strength"], row["avg_placement"])
        if goal == "top4":
            return (-row["top4_rate"], row["avg_placement"], -row["strength"])
        return (row["avg_placement"], -row["strength"], -row["top4_rate"])

    # Primary: board fit (fit_pct desc); tie-breaker respects user's chosen goal (win / top4 / placement).
    ranked.sort(key=lambda row: (-row["fit_pct"], *_goal_tiebreak(row), -row["score"]))

    # Deduplicate closely related variants (same main carry or >=5 shared units / >=65% overlap),
    # keeping ONLY the highest win-rate (or strongest) representative per archetype cluster.
    clusters = []
    for row in ranked:
        r_set = set(row["roster"])
        placed = False
        for cluster in clusters:
            anchor = cluster[0]
            a_set = set(anchor["roster"])
            overlap = len(r_set & a_set)
            min_len = max(1, min(len(r_set), len(a_set)))
            same_carry = bool(row["primary"] and row["primary"] == anchor["primary"])
            high_overlap = overlap >= 6 or (same_carry and overlap >= 4) or (
                not row["primary"] and overlap / min_len >= 0.70 and overlap >= 5
            )
            if same_carry or high_overlap:
                cluster.append(row)
                placed = True
                break
        if not placed:
            clusters.append([row])

    deduped = []
    for cluster in clusters:
        best_score = cluster[0]["score"]
        best_fit_pct = cluster[0]["fit_pct"]
        # Within the same archetype cluster (same main carry or near-identical roster),
        # keep the highest win-rate variant among similarly fitting options.
        viable = [c for c in cluster if best_score - c["score"] <= 4.5] or [cluster[0]]
        winner = min(viable, key=lambda c: (*_goal_tiebreak(c), -c["score"]))
        # Preserve the cluster's best board-fit pct for ordering across distinct archetypes
        deduped.append({**winner, "_cluster_fit_pct": best_fit_pct, "_cluster_score": best_score})
    deduped.sort(key=lambda row: (-row["_cluster_fit_pct"], *_goal_tiebreak(row), -row["_cluster_score"]))
    for row in deduped:
        row.pop("_cluster_fit_pct", None)
        row.pop("_cluster_score", None)

    if early:
        headline = "前期过渡，暂不锁阵，优先保留能承接现有装备的英雄。"
    elif deduped:
        headline = f"优先考虑「{deduped[0]['name']}」，再根据后续来牌调整。"
    else:
        headline = "当前没有满足条件的阵容，先保留过渡阵容。"
    return {"stage_phase": "early" if early else "mid_late", "headline": headline,
            "signals_summary": summary, "candidates": deduped[:limit],
            "deduped_ids": [row["id"] for row in deduped],
            "by_id": {row["id"]: row for row in ranked}}
