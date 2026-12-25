import concurrent.futures
from copy import deepcopy
from datetime import datetime, timezone
from contextvars import copy_context
import json
import os
from functools import lru_cache
import re
import sys
import threading
import urllib.request
import uuid
from urllib.parse import urlparse
from pathlib import Path

from .models import now
from . import diagnostics as debug


if getattr(sys, "frozen", False):
    ROOT = Path(sys.executable).resolve().parent
    BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", ROOT))
else:
    ROOT = Path(__file__).resolve().parent.parent
    BUNDLE_ROOT = ROOT
DATA = ROOT / "data"
ASSETS = BUNDLE_ROOT / "tft_assistant" / "assets"
if not ASSETS.exists():
    ASSETS = Path(__file__).resolve().parent / "assets"
HTTP_HEADERS = {"User-Agent": "TFTDecisionEngine/0.1 (local desktop)", "Accept": "application/json"}
DDRAGON_VERSIONS_URL = "https://ddragon.leagueoflegends.com/api/versions.json"
SOURCES = {
    "comps": "https://api-hc.metatft.com/tft-comps-api/comps_data",
    "stats": "https://api-hc.metatft.com/tft-comps-api/comps_stats",
    "items_stats": "https://api-hc.metatft.com/tft-stat-api/items",
    "unit_items": "https://api-hc.metatft.com/tft-comps-api/unit_items_processed",
    "tiers": "https://api-hc.metatft.com/tft-stat-api/augments_tiers",
}


def assets_directory() -> Path:
    """Return the runtime icon cache directory.

    Tests may redirect reads/writes to an isolated temp directory with TDE_ASSETS_ROOT so
    synthetic fixtures never pollute or overwrite the production data/assets cache.
    """
    override = os.environ.get("TDE_ASSETS_ROOT", "").strip()
    return Path(override) if override else DATA / "assets"


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def get_json(url: str) -> dict:
    request = urllib.request.Request(url, headers=HTTP_HEADERS)
    with debug.operation("data.fetch", url=url):
        with urllib.request.urlopen(request, timeout=25) as response:
            result = json.load(response)
            debug.record("data.response", url=url, status=response.status,
                         content_length=response.headers.get("Content-Length"))
            return result


def get_recipes(season: int) -> list[list[str]]:
    request = urllib.request.Request(f"https://tactics.tools/info/items/{season}", headers={"User-Agent": HTTP_HEADERS["User-Agent"]})
    with urllib.request.urlopen(request, timeout=25) as response:
        html = response.read().decode("utf-8")
    cards = re.split(r'<div class="[^"]*p-4 rounded text-white1[^"]*">', html)[1:]
    recipes = []
    for card in cards:
        images = re.findall(r'<img[^>]+src="(https://ap\.tft\.tools/img/items_[^"]+)"', card)
        identifiers = [Path(urlparse(url).path).stem for url in images]
        if len(identifiers) == 3 and all("Component_" in value for value in identifiers[1:]):
            recipes.append(identifiers)
    if len(recipes) < 10:
        raise ValueError("公开配方表结构变化，暂不生成合成建议")
    return recipes


def normalized(text: str) -> str:
    return re.sub(r"[\s·•()（）【】\[\]：:，,\-_]", "", text).casefold()


def api_alias(identifier: str, season: int) -> str:
    value = re.sub(r"^(?:DA_|TFT\d+_)", "", identifier)
    value = re.sub(rf"(^|_){season}(_|$)", "_", value)
    value = re.sub(rf"{season}(?=_|$)", "", value)
    return normalized(value)


# Non-craftable S19 trait emblems omitted by Riot DataDragon tft-item.json (live in MetaTFT/in-game via Spreading Roots etc.)
_S19_SUPPLEMENTAL_EMBLEMS: dict[str, dict] = {
    "DA_Manager19_Emblem": {
        "id": "DA_Manager19_Emblem",
        "name": "经纪人纹章",
        "image": {"full": "da_manager19_emblem.png", "group": "tft-item"},
        "cdn_url": "https://cdn.metatft.com/file/metatft/items/da_manager19_emblem.png",
        "_supplemental": True,
    },
    "DA_GlitterBomb19_Emblem": {
        "id": "DA_GlitterBomb19_Emblem",
        "name": "高能流行纹章",
        "image": {"full": "da_glitterbomb19_emblem.png", "group": "tft-item"},
        "cdn_url": "https://cdn.metatft.com/file/metatft/items/da_glitterbomb19_emblem.png",
        "_supplemental": True,
    },
}


@lru_cache(maxsize=1)
def _tw_dictionary():
    return json.loads((ASSETS / 'zh_TW.json').read_text(encoding='utf8'))


class Catalog:
    def __init__(self, pack: dict):
        self.pack = pack
        self.season = pack["season"]
        self.patch = pack["patch"]
        self.version = pack["version"]
        self.updated_at = pack["fetched_at"]
        self.snapshot = pack.get("snapshot")
        self.entities = pack["entities"]
        if self.season == 19 and isinstance(self.entities.get("items"), dict):
            items_map = self.entities["items"]
            for eid, einfo in _S19_SUPPLEMENTAL_EMBLEMS.items():
                if eid not in items_map:
                    items_map[eid] = dict(einfo)
        tw = _tw_dictionary() if os.getenv('TDE_TW') == '1' else {}
        self.tw_names = tw['names'] if tw.get('season') == self.season else {}
        self.tw_descriptions = tw.get('augment_text', {}) if self.tw_names and tw.get('version') == self.version else {}
        self._aliases = {}
        for kind, entries in self.entities.items():
            index = {}
            for identifier, entry in entries.items():
                aliases = self.tw_names.get(kind, {}).get(identifier, ())
                if aliases and identifier == 'DA_GuinsoosRageblade':
                    aliases = [*aliases, '鬼索之刃', '鬼索', '羊刀']
                if aliases and kind == 'champions':
                    aliases = [*aliases, *(name.replace('．', '') for name in aliases)]
                for text in [identifier, api_alias(identifier, self.season), entry["name"], *aliases]:
                    index.setdefault(normalized(text), set()).add(identifier)
                if kind == "champions" and entry["name"] == "卡蜜尔":
                    index.setdefault(normalized("卡密尔"), set()).add(identifier)
            self._aliases[kind] = index

    def resolve(self, text: str, kind: str) -> str | None:
        if kind == "augments" and isinstance(text, str):
            raw_t = text.strip()
            m_sid = re.fullmatch(r"SYNTH_GOLD_(\d{1,3})", raw_t)
            if m_sid:
                return f"SYNTH_GOLD_{int(m_sid.group(1))}"
            m_cn = re.fullmatch(r"(?:立刻|立即)?获得\s*(\d{1,3})\s*金币", raw_t)
            if m_cn:
                amt = int(m_cn.group(1))
                if 5 <= amt <= 200:
                    return f"SYNTH_GOLD_{amt}"
        if text in self.entities[kind]:
            return text
        legacy_season = re.match(r"TFT(\d+)_", text)
        if kind == "champions" and legacy_season and int(legacy_season[1]) != self.season:
            return None
        found = self._aliases[kind].get(normalized(text), set())
        if not found:
            found = self._aliases[kind].get(api_alias(text, self.season), set())
        return next(iter(found)) if len(found) == 1 else None

    def display_name(self, identifier):
        for names in self.tw_names.values():
            if identifier in names:
                return names[identifier][0]
        return self.name(identifier)

    def name(self, identifier: str) -> str:
        if isinstance(identifier, str) and identifier.startswith("SYNTH_GOLD_"):
            amt = identifier[len("SYNTH_GOLD_"):]
            if amt.isdigit():
                return f"获得{amt}金币"
        for entries in self.entities.values():
            if identifier in entries:
                return entries[identifier]["name"]
        return identifier

    def match_ocr(self, text: str, kind: str) -> str | None:
        exact = self.resolve(text, kind)
        if exact:
            return exact
        # OCR guesses are deliberately conservative. Unrecognized names remain unknown.
        clean = normalized(text)
        matches = set()
        for key, identifiers in self._aliases[kind].items():
            if len(key) >= 3 and key in clean and not key.isascii():
                matches.update(identifiers)
        return next(iter(matches)) if len(matches) == 1 else None

    def validate_state(self, state) -> None:
        if state.season != self.season or state.patch != self.patch:
            raise ValueError("局势与数据包的赛季／补丁不一致")
        identifiers = [(u.id, "champions") for u in state.board + state.bench]
        identifiers += [(s, "champions") for s in state.shop if s]
        identifiers += [(s, "items") for s in state.items]
        identifiers += [(s, "items") for u in state.board + state.bench for s in u.items]
        identifiers += [(s, "items") for slot in state.equipment_slots for s in slot.get("items", [])]
        identifiers += [(s, "augments") for s in state.augments + state.choices]
        identifiers += [(option["item"], "items") for option in state.carousel]
        identifiers += [(option["unit"], "champions") for option in state.carousel if option.get("unit")]
        for identifier, kind in identifiers:
            if identifier not in self.entities[kind]:
                raise ValueError(f"当前版本中找不到 {identifier}")


def latest_ddragon_version(fallback: str) -> str:
    try:
        versions = get_json(DDRAGON_VERSIONS_URL)
        if isinstance(versions, list):
            for entry in versions:
                if isinstance(entry, str) and re.fullmatch(r"\d+\.\d+\.\d+", entry):
                    return entry
    except Exception as error:
        debug.record("data.ddragon_version_fallback", fallback=fallback, error=str(error))
    return fallback


class DataStore:
    def __init__(self, directory: Path = DATA):
        self.directory = directory
        self._sync_lock = threading.Lock()

    def available(self) -> list[Path]:
        return sorted(self.directory.glob("packs/*/catalog.json"))

    def load(self, path: Path | None = None) -> Catalog:
        if path is None:
            pointer = self.directory / "current.json"
            if not pointer.exists():
                raise ValueError("尚无版本数据，请点击“更新数据”")
            path = self.directory / json.loads(pointer.read_text(encoding="utf-8"))["path"]
        pack = json.loads(path.read_text(encoding="utf-8"))
        pack.setdefault("snapshot", path.parent.name)
        return Catalog(pack)

    def sync(self, season: int = 19, patch: str = "19.1", version: str = "16.23.1", *, auto_latest: bool = False) -> Catalog:
        with self._sync_lock:
            target_version = latest_ddragon_version(version) if auto_latest else version
            try:
                return self._sync(season, patch, target_version, auto_patch=auto_latest)
            except Exception:
                if auto_latest and target_version != version:
                    return self._sync(season, patch, version, auto_patch=True)
                raise

    def refresh_comps(self, catalog: Catalog) -> Catalog:
        """Refresh public rankings without downloading static assets or calling models."""
        from .academy import PatchMismatchError, fetch as fetch_academy, newer_same_season_patch
        with self._sync_lock:
            keys = ("comps", "stats", "unit_items")
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                futures = {key: executor.submit(copy_context().run, get_json, SOURCES[key]) for key in keys}
                academy_future = executor.submit(copy_context().run, fetch_academy, catalog)
                try:
                    academy = academy_future.result()
                except PatchMismatchError as error:
                    target_patch = newer_same_season_patch(error.source_patch, catalog.patch, catalog.season)
                    if not target_patch:
                        raise
                    debug.record("data.patch_upgrading", season=catalog.season,
                                 old_patch=catalog.patch, new_patch=target_patch, source_patch=error.source_patch)
                    target_version = latest_ddragon_version(catalog.version)
                    try:
                        return self._sync(catalog.season, target_patch, target_version)
                    except Exception:
                        if target_version != catalog.version:
                            return self._sync(catalog.season, target_patch, catalog.version)
                        raise
                refreshed, errors = {}, {}
                for key, future in futures.items():
                    try:
                        refreshed[key] = future.result()
                    except Exception as error:
                        errors[key] = error
            pack = deepcopy(catalog.pack)
            try:
                if errors:
                    raise next(iter(errors.values()))
                self._validate_statistics(catalog, refreshed)
                pack.setdefault("raw", {}).update(refreshed)
                pack.setdefault("sources", {}).update({key: SOURCES[key] for key in keys})
                pack["statistics_metadata"] = statistics_metadata(refreshed["stats"])
                pack["comps"] = normalize_comps(Catalog(pack))
                if len(pack["comps"]) < 3:
                    raise ValueError("有效阵容统计不足")
                for key in keys:
                    pack.setdefault("warnings", {}).pop(key, None)
                pack.setdefault("warnings", {}).pop("statistics", None)
            except Exception as error:
                if not academy:
                    raise
                # Failed supplementary statistics cannot overwrite a valid old snapshot.
                for key in ("raw", "comps", "statistics_metadata"):
                    if key in catalog.pack:
                        pack[key] = deepcopy(catalog.pack[key])
                pack.setdefault("warnings", {})["statistics"] = "MetaTFT 补充统计未更新：" + str(error)
                debug.record("data.statistics_retained", error=str(error))
            if academy:
                previous = catalog.pack.get("academy", {}).get("updated_at")
                if previous and (not academy.get("updated_at") or academy["updated_at"] < previous):
                    raise ValueError("TFT Academy 源更新时间倒退，保留原参考")
                pack["academy"] = academy
                if academy.get("recipes"):
                    pack["recipes"] = deepcopy(academy["recipes"])
                    pack["recipe_source"] = "TFT Academy"
                    pack.setdefault("sources", {})["recipes"] = academy.get("sources", {}).get("item_assets", "https://tftacademy.com/tierlist/items")
                pack.setdefault("sources", {})["academy"] = academy["sources"]
                pack.setdefault("warnings", {}).pop("academy", None)
                pack["statistics_scope"] = "阵容、配装及评级以 TFT Academy 为基准；MetaTFT 终局统计单独保留，不混作指南胜率"
            pack["fetched_at"] = now()
            return self._publish(pack)

    @staticmethod
    def _validate_statistics(catalog, refreshed):
        expected_queue = catalog.pack.get("raw", {}).get("stats", {}).get("queue_id")
        if expected_queue is None:
            expected_queue = refreshed["stats"].get("queue_id")
        if expected_queue is None:
            raise ValueError("统计缺少对局模式，保留原榜单")
        for key, content in refreshed.items():
            if content.get("tft_set") != f"TFTSet{catalog.season}":
                raise ValueError(f"{key} 赛季不匹配，保留原榜单")
            if content.get("queue_id") != expected_queue:
                raise ValueError(f"{key} 对局模式不匹配，保留原榜单")
        cluster = refreshed["stats"].get("cluster_id")
        if cluster is None or str(cluster) != str(refreshed["comps"].get("cluster_id")):
            raise ValueError("阵容与统计分组不一致，保留原榜单")
        previous_update = catalog.pack.get("raw", {}).get("stats", {}).get("updated")
        source_update = refreshed["stats"].get("updated")
        if type(source_update) not in (int, float) or (type(previous_update) in (int, float) and source_update < previous_update):
            raise ValueError("源更新时间缺失或倒退，保留原榜单")

    def _publish(self, pack):
        snapshot = now().replace(":", "-") + "_" + uuid.uuid4().hex[:6]
        relative = Path("packs") / f"s{pack['season']}_{snapshot}" / "catalog.json"
        pack["snapshot"] = relative.parent.name
        atomic_json(self.directory / relative, pack)
        atomic_json(self.directory / "current.json", {"path": relative.as_posix()})
        return Catalog(pack)

    def _sync(self, season: int, patch: str, version: str, *, auto_patch: bool = False) -> Catalog:
        urls = dict(SOURCES)
        for key, filename in [("champions", "champion"), ("items", "item"), ("augments", "augments"), ("traits", "trait")]:
            urls[key] = f"https://ddragon.leagueoflegends.com/cdn/{version}/data/zh_CN/tft-{filename}.json"
        raw = {}
        errors = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            futures = {executor.submit(copy_context().run, get_json, url): key for key, url in urls.items()}
            for future in concurrent.futures.as_completed(futures):
                key = futures[future]
                try:
                    raw[key] = future.result()
                except Exception as error:
                    errors[key] = str(error)
                    debug.record("data.source_failed", source=key, url=urls[key], error=str(error))
        essential = {"champions", "items", "augments", "traits"}
        if essential.intersection(errors):
            raise ValueError("数据更新失败，保留原数据。" + "；".join(f"{key}: {errors[key]}" for key in essential.intersection(errors)))
        for key in SOURCES:
            if key in raw and raw[key].get("tft_set") != f"TFTSet{season}":
                errors[key] = f"返回的赛季与 S{season} 不符"
                raw.pop(key)
        if "comps" in raw and "stats" in raw and str(raw["comps"].get("cluster_id")) != str(raw["stats"].get("cluster_id")):
            errors["stats"] = "阵容定义与统计分组版本不一致"
            raw.pop("stats")
        entities = {key: raw[key]["data"] for key in ("champions", "items", "augments", "traits")}
        if not all(entities.values()):
            raise ValueError("官方实体数据为空，取消更新")
        pack = {"schema": 1, "season": season, "patch": patch, "version": version,
                "fetched_at": now(), "entities": entities, "sources": urls,
                "raw": raw, "warnings": errors,
                "statistics_scope": "MetaTFT 默认样本范围；未限定国服或大师分段"}
        pack["statistics_metadata"] = statistics_metadata(raw.get("stats", {}))
        catalog = Catalog(pack)
        pack["comps"] = normalize_comps(catalog) if "comps" in raw and "stats" in raw else []
        from .academy import PatchMismatchError, fetch as fetch_academy, newer_same_season_patch
        try:
            pack["academy"] = fetch_academy(catalog)
            pack["sources"]["academy"] = pack["academy"]["sources"]
            pack["statistics_scope"] = "阵容、配装及评级以 TFT Academy 为基准；MetaTFT 终局统计单独保留，不混作指南胜率"
        except PatchMismatchError as error:
            target_patch = newer_same_season_patch(error.source_patch, patch, season) if auto_patch else None
            if target_patch:
                pack["patch"] = target_patch
                catalog = Catalog(pack)
                pack["academy"] = fetch_academy(catalog)
                pack["sources"]["academy"] = pack["academy"]["sources"]
                pack["statistics_scope"] = "阵容、配装及评级以 TFT Academy 为基准；MetaTFT 终局统计单独保留，不混作指南胜率"
            else:
                pack["warnings"]["academy"] = str(error)
                if len(pack["comps"]) < 3:
                    raise ValueError("TFT Academy 与补充统计均未就绪，保留原数据：" + str(error)) from error
        except Exception as error:
            pack["warnings"]["academy"] = str(error)
            if len(pack["comps"]) < 3:
                raise ValueError("TFT Academy 与补充统计均未就绪，保留原数据：" + str(error)) from error
        # Portrait availability is useful but must not make valid statistics unusable.
        from .unit_identity import fetch_portraits
        try:
            count = fetch_portraits(catalog, self.directory / "assets" / "champions")
            if count < len(entities["champions"]):
                pack["warnings"]["portraits"] = f"头像参照仅就绪 {count}/{len(entities['champions'])}"
        except (OSError, ValueError) as error:
            pack["warnings"]["portraits"] = str(error)
        from .visual_attributes import fetch_items
        try:
            count = fetch_items(catalog, self.directory / "assets/items")
            if count < len(entities["items"]):
                pack["warnings"]["item_icons"] = f"装备参照仅就绪 {count}/{len(entities['items'])}"
        except (OSError, ValueError) as error:
            pack["warnings"]["item_icons"] = str(error)
        pack["tiers"] = {}
        content = raw.get("tiers", {}).get("content", {}).get("content", {})
        for tier in content.get("tierList", []):
            label = tier.get("label")
            if not label:
                continue
            for entry in tier.get("content", []):
                raw_id = entry.get("id") if isinstance(entry, dict) else None
                if not raw_id:
                    continue
                identifier = catalog.resolve(raw_id, "augments") or str(raw_id)
                pack["tiers"][identifier] = label
        if pack.get("academy", {}).get("recipes"):
            pack["recipes"] = deepcopy(pack["academy"]["recipes"])
            pack["recipe_source"] = "TFT Academy"
            pack["sources"]["recipes"] = pack["academy"]["sources"]["item_assets"]
            return self._publish(pack)
        pack["recipes"] = {}
        try:
            for recipe in get_recipes(season):
                identifiers = [catalog.resolve(identifier, "items") for identifier in recipe]
                if all(identifiers):
                    pack["recipes"][identifiers[0]] = identifiers[1:]
            pack["sources"]["recipes"] = f"https://tactics.tools/info/items/{season}"
        except Exception as error:
            pack["warnings"]["recipes"] = str(error)
            debug.record("data.source_failed", source="recipes", error=str(error))
        return self._publish(pack)


def statistics_metadata(stats):
    return {"provider": "MetaTFT", "cluster_id": stats.get("cluster_id"),
            "queue_id": stats.get("queue_id"), "tft_set": stats.get("tft_set"),
            "updated_at": datetime.fromtimestamp(stats["updated"] / 1000, timezone.utc).isoformat(timespec="seconds")
            if type(stats.get("updated")) in (int, float) else None,
            "rank_filter": "unverified", "region_filter": "unverified"}


def normalize_comps(catalog):
    raw = catalog.pack["raw"]
    details = raw["comps"]["results"]["data"]["cluster_details"]
    stats = {str(row["cluster"]): row for row in raw["stats"]["results"] if row.get("cluster")}
    comps = []
    for key, detail in details.items():
        units = [catalog.resolve(text.strip(), "champions") for text in detail.get("units_string", "").split(",")]
        units = [unit for unit in units if unit]
        places = stats.get(str(key), {}).get("places", [])[:8]
        if not units or len(places) != 8 or any(type(n) is not int or n < 0 for n in places) or not sum(places):
            continue
        count = sum(places)
        builds = []
        for build in detail.get("builds", []):
            unit = catalog.resolve(build["unit"], "champions")
            items = [catalog.resolve(item, "items") for item in build.get("buildName", [])]
            if unit:
                builds.append({"unit": unit, "items": [item for item in items if item], "count": build.get("count", 0)})
        labels = [catalog.resolve(entry.get("name", ""), "traits" if entry.get("type") == "trait" else "champions") for entry in detail.get("name", [])]
        comps.append({"id": str(key), "name": " · ".join(catalog.name(label) for label in labels if label) or " / ".join(catalog.name(u) for u in units[:2]),
                      "units": units, "builds": builds, "count": count,
                      "avg": sum((i + 1) * n for i, n in enumerate(places)) / count,
                      "top4": sum(places[:4]) / count, "win": places[0] / count})
    return comps
