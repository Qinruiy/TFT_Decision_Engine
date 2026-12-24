"""User-authored custom compositions: storage, normalization, and template cloning."""
from datetime import datetime
import json
from pathlib import Path
import uuid

from .data import DATA, atomic_json
from .s19_mechanics import evaluate_board_traits, load_s19_mechanics

CUSTOM_COMPS_PATH = DATA / "config/custom_comps.json"
CUSTOM_PROVIDER = "我的阵容"
PACE_CHOICES = ("5级赌狗", "6级赌狗", "7级赌狗", "速8", "速9", "灵活运营")


def load_custom_comps(path=None, *, season=None) -> list[dict]:
    """Load persisted custom compositions, optionally filtered to the active season."""
    target = Path(CUSTOM_COMPS_PATH if path is None else path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    rows = raw.get("comps") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    result = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        row_season = row.get("season")
        if season is not None and row_season is not None and row_season != season:
            continue
        result.append(dict(row))
    return result


def save_custom_comps(comps: list[dict], path=None) -> list[dict]:
    clean = [dict(c) for c in (comps or []) if isinstance(c, dict) and c.get("id")]
    target = Path(CUSTOM_COMPS_PATH if path is None else path)
    try:
        atomic_json(target, {"schema": 1, "comps": clean})
    except OSError:
        pass
    return clean


def normalize_custom_comp(raw: dict, catalog=None) -> dict:
    """Validate and expand a custom comp editor payload into full CompLibrary-compatible form."""
    cid = str(raw.get("id") or "").strip()
    if not cid.startswith("custom:"):
        cid = f"custom:{uuid.uuid4().hex[:8]}"

    name = str(raw.get("name") or "").strip() or "未命名自建阵容"
    pace_badge = str(raw.get("pace_badge") or "灵活运营").strip() or "灵活运营"
    tempo_note = str(raw.get("tempo_note") or "").strip()
    notes = str(raw.get("notes") or "").strip()
    season = raw.get("season") if raw.get("season") is not None else (catalog.season if catalog else None)

    valid_champs = set(catalog.entities["champions"]) if catalog else None
    valid_items = set(catalog.entities["items"]) if catalog else None

    # Deduplicate board positions (0..27) and preserve placement order
    pos_units = []
    used_cells = set()
    seen_unit_ids = []
    for entry in (raw.get("position_units") or raw.get("final_units") or []):
        if not isinstance(entry, dict):
            continue
        uid = str(entry.get("id") or "").strip()
        if not uid or (valid_champs is not None and uid not in valid_champs):
            continue
        bidx = entry.get("board_index")
        if not isinstance(bidx, int) or not (0 <= bidx < 28) or bidx in used_cells:
            continue
        used_cells.add(bidx)
        stars = 3 if entry.get("stars") == 3 else (2 if entry.get("stars") == 2 else 1)
        items = []
        for iid in (entry.get("items") or [])[:3]:
            s_iid = str(iid or "").strip()
            if s_iid and (valid_items is None or s_iid in valid_items):
                items.append(s_iid)
        pos_units.append({"id": uid, "board_index": bidx, "stars": stars, "items": items})
        if uid not in seen_unit_ids:
            seen_unit_ids.append(uid)

    # Also allow units passed without positions (e.g. legacy/programmatic input)
    for uid in (raw.get("units") or []):
        s_uid = str(uid or "").strip()
        if s_uid and (valid_champs is None or s_uid in valid_champs) and s_uid not in seen_unit_ids:
            seen_unit_ids.append(s_uid)

    # Builds: prioritize units that have items (keep carry/most-equipped units first)
    builds = []
    seen_build_u = set()
    for pu in sorted(pos_units, key=lambda r: (-len(r["items"]), -(r["stars"] == 3), -(r["board_index"] >= 14))):
        if pu["items"] and pu["id"] not in seen_build_u:
            seen_build_u.add(pu["id"])
            builds.append({"unit": pu["id"], "items": list(pu["items"])})
    for b in (raw.get("builds") or []):
        if not isinstance(b, dict):
            continue
        uid = str(b.get("unit") or "").strip()
        if not uid or uid in seen_build_u or uid not in seen_unit_ids:
            continue
        its = [str(i) for i in (b.get("items") or [])[:3] if i and (valid_items is None or str(i) in valid_items)]
        if its:
            seen_build_u.add(uid)
            builds.append({"unit": uid, "items": its})

    # Early transition / item-holder units (optional, supports 4x7 board_index, stars & transition items)
    early_units = []
    seen_early = set()
    used_early_cells = set()
    for eu in (raw.get("early_units") or []):
        uid = str(eu.get("id") if isinstance(eu, dict) else eu or "").strip()
        if not uid or uid in seen_early or (valid_champs is not None and uid not in valid_champs):
            continue
        seen_early.add(uid)
        e_items = [str(i) for i in (eu.get("items") or [])[:3] if i and (valid_items is None or str(i) in valid_items)] if isinstance(eu, dict) else []
        e_stars = (3 if eu.get("stars") == 3 else (2 if eu.get("stars") == 2 else 1)) if isinstance(eu, dict) else 1
        e_bidx = eu.get("board_index") if isinstance(eu, dict) else None
        if isinstance(e_bidx, int) and 0 <= e_bidx < 28 and e_bidx not in used_early_cells:
            used_early_cells.add(e_bidx)
        else:
            e_bidx = None
        early_units.append({"id": uid, "stars": e_stars, "items": e_items, "board_index": e_bidx})

    # Auto-evaluate active S19 traits from placed units
    traits = []
    if seen_unit_ids:
        try:
            mech = load_s19_mechanics()
            ev = evaluate_board_traits(seen_unit_ids, mechanics=mech)
            active_rows = list(ev.get("non_unique_active") or []) + list(ev.get("unique_active") or [])
            active_rows.sort(key=lambda row: (-row.get("count", 0), row.get("name", "")))
            traits = [row["name"] for row in active_rows if row.get("name")]
        except Exception:
            traits = [str(t) for t in (raw.get("traits") or []) if t]

    tips = []
    if tempo_note:
        tips.append({"stage": "节奏", "tip": tempo_note})
    for line in notes.splitlines():
        clean_line = line.strip()
        if clean_line:
            tips.append({"stage": "运营", "tip": clean_line})

    guide_text = notes or tempo_note or "玩家自建阵容：可在编辑器随时调整站位、装备与运营注释。"

    return {
        "id": cid,
        "provider": CUSTOM_PROVIDER,
        "season": season,
        "name": name,
        "pace_badge": pace_badge,
        "tempo_note": tempo_note,
        "notes": notes,
        "guide": guide_text,
        "tips": tips,
        "units": seen_unit_ids,
        "position_units": pos_units,
        "final_units": pos_units,
        "builds": builds,
        "early_units": early_units,
        "traits": traits,
        "tier": "自建",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }


def upsert_custom_comp(raw: dict, catalog=None, path=None) -> dict:
    entry = normalize_custom_comp(raw, catalog=catalog)
    existing = load_custom_comps(path=path)
    replaced = False
    for idx, row in enumerate(existing):
        if str(row.get("id")) == entry["id"]:
            existing[idx] = entry
            replaced = True
            break
    if not replaced:
        existing.insert(0, entry)
    save_custom_comps(existing, path=path)
    return entry


def delete_custom_comp(comp_id: str, path=None) -> bool:
    cid = str(comp_id or "")
    existing = load_custom_comps(path=path)
    kept = [row for row in existing if str(row.get("id")) != cid]
    if len(kept) == len(existing):
        return False
    save_custom_comps(kept, path=path)
    return True


def clone_from_existing_comp(catalog, comp_id: str, source: str = "auto") -> dict:
    """Clone any MetaTFT, Academy, or custom comp into a fresh editable draft."""
    from .comp_library import CompLibrary
    from .lookup import find_comp
    from .overlay_model import resolve_early_board, resolve_positioning

    comp = find_comp(catalog, comp_id)
    if not comp:
        return normalize_custom_comp({"name": "我的新阵容"}, catalog=catalog)

    if comp.get("provider") == CUSTOM_PROVIDER or str(comp_id).startswith("custom:"):
        draft = dict(comp)
        draft["id"] = f"custom:{uuid.uuid4().hex[:8]}"
        draft["name"] = f"{comp.get('name', '自建阵容')} (副本)"
        return draft

    src = source if source in ("metatft", "academy") else (
        "academy" if comp.get("provider") == "TFT Academy" else "metatft"
    )
    lib = CompLibrary(catalog, src)
    details = lib.details(str(comp_id)) if str(comp_id) in lib.comps else None
    if not details:
        return normalize_custom_comp({"name": comp.get("name", "我的新阵容"), "units": comp.get("units", [])}, catalog=catalog)

    # Extract items per unit from details gear/source_builds
    academy = details.get("provider") == "TFT Academy"
    item_map = {}
    if academy:
        for b in details.get("source_builds") or []:
            uid = (b.get("unit") or {}).get("id")
            if uid:
                item_map[uid] = [it["id"] for it in (b.get("items") or [])[:3] if it.get("id")]
    for g in details.get("gear") or []:
        uid = (g.get("unit") or {}).get("id")
        if uid and uid not in item_map:
            item_map[uid] = [it["id"] for it in (g.get("summary") or [])[:3] if it.get("id")]

    three_stars = {u["id"] for u in (details.get("three_star_targets") or []) if u.get("id")}
    mini = resolve_positioning(details, catalog)
    pos_units = []
    placed_ids = set()
    used_cells = set()
    if mini and mini.get("cells"):
        for cell in mini["cells"]:
            uid = cell.get("id")
            if not uid or uid not in catalog.entities["champions"]:
                continue
            bidx = cell.get("board_index")
            if not isinstance(bidx, int):
                bidx = int(cell.get("row", 0)) * 7 + int(cell.get("column", 0))
            if not (0 <= bidx < 28) or bidx in used_cells:
                continue
            used_cells.add(bidx)
            placed_ids.add(uid)
            stars = 3 if (cell.get("stars") == 3 or uid in three_stars) else 2
            pos_units.append({"id": uid, "board_index": bidx, "stars": stars, "items": item_map.get(uid, [])})

    # Place any unpositioned roster units onto sensible open hexes (front row 0..6, back row 21..27)
    open_slots = [idx for idx in (*range(0, 7), *range(21, 28), *range(7, 21)) if idx not in used_cells]
    for u in details.get("units") or []:
        uid = u.get("id")
        if not uid or uid in placed_ids or not open_slots:
            continue
        bidx = open_slots.pop(0)
        used_cells.add(bidx)
        placed_ids.add(uid)
        pos_units.append({"id": uid, "board_index": bidx, "stars": 3 if uid in three_stars else 2, "items": item_map.get(uid, [])})

    early = resolve_early_board(details, catalog)
    early_src = ((early or {}).get("early_cells") or (early or {}).get("early_units") or [])
    early_units = [
        {
            "id": u["id"],
            "stars": u.get("stars", 1),
            "items": [it["id"] for it in (u.get("items") or [])[:3] if isinstance(it, dict) and it.get("id")],
            "board_index": u.get("board_index"),
        }
        for u in early_src if u.get("id")
    ]
    note_lines = []
    if details.get("guide"):
        note_lines.append(details["guide"].strip())
    for tip in (details.get("tips") or [])[:4]:
        if tip.get("tip"):
            prefix = f"[{tip['stage']}] " if tip.get("stage") else ""
            note_lines.append(prefix + tip["tip"].strip())

    pace = details.get("pace_badge") or "灵活运营"
    if pace not in PACE_CHOICES:
        pace = "灵活运营"

    return normalize_custom_comp({
        "id": f"custom:{uuid.uuid4().hex[:8]}",
        "season": catalog.season,
        "name": f"{details['name']}（自改）",
        "pace_badge": pace,
        "tempo_note": details.get("guide_title") or "",
        "notes": "\n".join(note_lines),
        "position_units": pos_units,
        "early_units": early_units,
    }, catalog=catalog)
