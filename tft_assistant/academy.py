"""Public TFT Academy references. Editorial tiers never become win-rate samples."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
import json
import re
from urllib.request import Request, urlopen

from . import diagnostics as debug
from .models import now


BASE = "https://tftacademy.com"
COMPS_URL = BASE + "/tierlist/comps"
TIER_SCORE = {"S": 1., "A": .8, "B": .55, "C": .2, "X": .55}


def timestamp(value):
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return instant.astimezone(timezone.utc).isoformat(timespec="seconds") if instant.tzinfo else None
    except (AttributeError, ValueError, TypeError):
        return None


class PatchMismatchError(ValueError):
    def __init__(self, message, *, source_patch, local_patch, season):
        super().__init__(message)
        self.source_patch = source_patch
        self.local_patch = local_patch
        self.season = season


def same_patch(left, right):
    # A letter hotfix remains attached to its base patch, and is shown separately.
    a, b = re.fullmatch(r"(\d+\.\d+)[a-z]?", left or ""), re.fullmatch(r"(\d+\.\d+)[a-z]?", right or "")
    return bool(a and b and a[1] == b[1] and
                (not left[-1].isalpha() or not right[-1].isalpha() or left == right))


def newer_same_season_patch(source_patch, local_patch, season):
    """Return the normalized base patch when source advances within the same season."""
    src = re.fullmatch(r"(\d+)\.(\d+)[a-z]?", source_patch or "")
    loc = re.fullmatch(r"(\d+)\.(\d+)[a-z]?", local_patch or "")
    if not (src and loc):
        return None
    if int(src[1]) != season or int(loc[1]) != season:
        return None
    return f"{src[1]}.{src[2]}" if int(src[2]) > int(loc[2]) else None


class _Embedded(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.body = []
        self.payload = None
        self.patch = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "script":
            self.active = ("data-sveltekit-fetched" in attributes and
                           attributes.get("data-url", "").startswith("/api/tierlist/comps?set="))
            self.body = []

    def handle_data(self, value):
        if self.active:
            self.body.append(value)
        match = re.search(r'data:\{patch:"(\d+\.\d+[a-z]?)"\}', value)
        if match:
            self.patch = match[1]

    def handle_endtag(self, tag):
        if tag == "script" and self.active:
            wrapped = json.loads("".join(self.body))
            if wrapped.get("status") != 200:
                raise ValueError("TFT Academy 阵容入口未成功返回")
            self.payload = json.loads(wrapped["body"])
            self.active = False


def parse_page(html):
    parser = _Embedded()
    parser.feed(html)
    if not isinstance(parser.payload, dict) or not parser.patch:
        raise ValueError("TFT Academy 页面结构变化，保留原参考资料")
    return parser.payload, parser.patch


def fetch(catalog):
    from .data import HTTP_HEADERS, get_json
    urls = {"comps": f"{COMPS_URL}?set={catalog.season}",
            "items": f"{BASE}/api/tierlist/items?set={catalog.season}",
            "augments": f"{BASE}/api/tierlist/augments?set={catalog.season}",
            "item_assets": f"{BASE}/api/assets/items?set={catalog.season}"}

    def page():
        request = Request(urls["comps"], headers={**HTTP_HEADERS, "Accept": "text/html"})
        with urlopen(request, timeout=25) as response:
            return parse_page(response.read(8_000_001).decode("utf-8"))

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {"comps": executor.submit(copy_context().run, page),
                   **{kind: executor.submit(copy_context().run, get_json, urls[kind]) for kind in ("items", "augments", "item_assets")}}
        responses = {kind: future.result() for kind, future in futures.items()}
    guides, patch = responses["comps"]
    if not same_patch(patch, catalog.patch):
        raise PatchMismatchError(f"TFT Academy 为 {patch}，本地为 {catalog.patch}；补丁不匹配，保留原资料",
                                 source_patch=patch, local_patch=catalog.patch, season=catalog.season)
    result = normalize(catalog, guides, responses["items"], responses["augments"], patch, responses["item_assets"])
    if len(result["recipes"]) < 10:
        raise ValueError("TFT Academy 装备配方缺失或结构变化，保留原资料")
    result["sources"] = urls
    debug.record("academy.fetched", season=catalog.season, source_patch=patch,
                 comps=len(result["comps"]), unresolved=result["unresolved"])
    return result


def normalize(catalog, guides, items, augments, patch, item_assets=None):
    if not same_patch(patch, catalog.patch):
        raise ValueError("TFT Academy 补丁不匹配")
    unresolved = {kind: set() for kind in ("champions", "items", "augments")}

    def resolve(text, kind):
        if not isinstance(text, str) or not text:
            return None
        value = catalog.resolve(text, kind)
        if not value:
            unresolved[kind].add(text)
        return value

    def roster(rows):
        output = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            identifier = resolve(row.get("apiName"), "champions")
            if not identifier:
                continue
            output.append({"id": identifier, "items": [value for item in row.get("items", [])
                           if (value := resolve(item, "items"))],
                           "stars": row.get("stars") if type(row.get("stars")) is int and 1 <= row["stars"] <= 4 else None,
                           "board_index": row.get("boardIndex") if type(row.get("boardIndex")) is int and 0 <= row["boardIndex"] < 28 else None})
        return output

    def tip_text(value):
        if not isinstance(value, str):
            return ""
        text = unescape(re.sub(r"</?[a-zA-Z][^>]*>", " ", value))
        return " ".join(text.split())[:400]

    def stage_tips(rows):
        tips = []
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict) or not (tip := tip_text(item.get("tip"))):
                continue
            stage = item.get("stage")
            tips.append({"stage": str(stage) if type(stage) is int else tip_text(stage), "tip": tip})
            if len(tips) == 8:
                break
        return tips

    comps = []
    for row in guides.get("guides", []):
        if row.get("isPublic") is not True or row.get("set") != catalog.season or row.get("tier") not in TIER_SCORE:
            continue
        slug = row.get("compSlug", "")
        if not re.fullmatch(rf"set-{catalog.season}-[a-z0-9-]+", slug):
            continue
        final = roster(row.get("finalComp", []))
        primary = resolve(row.get("mainChampion", {}).get("apiName"), "champions")
        if not final or primary not in {unit["id"] for unit in final}:
            continue
        builds = [{"unit": unit["id"], "items": unit["items"], "count": None} for unit in final if unit["items"]]
        builds.sort(key=lambda build: build["unit"] != primary)
        if not builds or builds[0]["unit"] != primary:
            builds.insert(0, {"unit": primary, "items": [], "count": None})
        main_augment = row.get("mainAugment") or {}
        main_item = row.get("mainItem") or {}
        required_aug = resolve(main_augment.get("apiName"), "augments") if main_augment.get("disabled") is not True else None
        featured_item = resolve(main_item.get("apiName"), "items")
        required_item = featured_item if featured_item and ("emblem" in featured_item.casefold() or row["tier"] == "X") else None
        unresolved_requirement = bool(main_augment.get("apiName") and not required_aug)
        unresolved_requirement |= bool(main_item.get("apiName") and not featured_item and
                                       ("emblem" in main_item["apiName"].casefold() or row["tier"] == "X"))
        comps.append({"id": "academy:" + slug, "name": row.get("title") or catalog.name(primary),
                      "units": list(dict.fromkeys(unit["id"] for unit in final)), "builds": builds,
                      "count": None, "avg": None, "top4": None, "win": None,
                      "provider": "TFT Academy", "tier": row["tier"], "source_url": BASE + "/tierlist/comps/" + slug,
                      "source_patch": patch, "updated_at": timestamp(row.get("updated")),
                      "display_order": row.get("displayIndex") if type(row.get("displayIndex")) is int else 9999,
                      "style": row.get("style", ""), "difficulty": row.get("difficulty", ""),
                      "tips": stage_tips(row.get("tips", [])), "augments_tip": tip_text(row.get("augmentsTip")),
                      "early_units": roster(row.get("earlyComp", [])), "final_units": final,
                      "position_units": [{"id": resolve(unit.get("apiName"), "champions"), "source_id": unit.get("apiName"),
                                          "board_index": unit.get("boardIndex"), "stars": unit.get("stars"),
                                          "items": [value for item in unit.get("items", []) if (value := resolve(item, "items"))]}
                                         for unit in row.get("finalComp", []) if type(unit.get("boardIndex")) is int and 0 <= unit["boardIndex"] < 28],
                      "flex_units": roster(row.get("levelUpUnits", [])),
                      "carousel_priority": [value for item in row.get("carousel", []) if (value := resolve(item.get("apiName"), "items"))],
                      "recommended_augments": [value for item in row.get("augments", []) if item.get("disabled") is not True
                                               and (value := resolve(item.get("apiName"), "augments"))],
                      "required_augments": [required_aug] if required_aug else [],
                      "required_items": [required_item] if required_item else [],
                      "requirements_unknown": bool(unresolved_requirement or (row["tier"] == "X" and not required_aug and not required_item)),
                      "unresolved_units": [unit.get("apiName") for unit in row.get("finalComp", [])
                                           if unit.get("apiName") and not catalog.resolve(unit["apiName"], "champions")]})
    comps.sort(key=lambda comp: ({"S": 0, "A": 1, "B": 2, "C": 3, "X": 4}[comp["tier"]], comp["display_order"], comp["id"]))
    if len(comps) < 3:
        raise ValueError("TFT Academy 当前赛季的公开有效阵容不足，保留原资料")

    def ratings(payload, key, dimensions, kind):
        latest = {}
        for row in payload.get(key, []):
            if row.get("set") != catalog.season or not timestamp(row.get("updated")):
                continue
            group = tuple(row.get(key) for key in dimensions)
            if group not in latest or timestamp(row["updated"]) > timestamp(latest[group]["updated"]):
                latest[group] = row
        output = {}
        for group, row in latest.items():
            bucket = output.setdefault(str(group[0]), {}) if kind == "augments" else output
            for tier, identifiers in row.get("tier", {}).items():
                if tier not in ("S", "A", "B", "C", "D"):
                    continue
                for identifier in identifiers:
                    value = resolve(identifier, kind)
                    if value:
                        if value in bucket and bucket[value]["tier"] != tier:
                            raise ValueError("TFT Academy 评级重复且不一致，保留原资料")
                        bucket[value] = {"tier": tier, "updated_at": timestamp(row["updated"]),
                                         "category": group[-1], "provider": "TFT Academy"}
        if not output:
            raise ValueError("TFT Academy 评级为空或赛季不匹配，保留原资料")
        return output

    recipes, recipe_metadata = {}, {}
    for row in (item_assets or {}).get("items", []):
        if row.get("set") != catalog.season or not isinstance(row.get("composition"), list) or len(row["composition"]) != 2:
            continue
        identifier = resolve(row.get("apiName"), "items")
        parts = [resolve(part, "items") for part in row["composition"]]
        if identifier and all(parts) and all("Component_" in part for part in parts):
            recipes[identifier] = parts
            recipe_metadata[identifier] = {"provider": "TFT Academy", "updated_at": timestamp(row.get("updated"))}
    return {"provider": "TFT Academy", "schema": 2, "season": catalog.season, "source_patch": patch, "fetched_at": now(),
            "updated_at": max((comp["updated_at"] for comp in comps if comp["updated_at"]), default=None),
            "comps": comps, "item_tiers": ratings(items, "items_tierlists", ("type",), "items"),
            "augment_tiers": ratings(augments, "augments_tierlists", ("stage", "augmenttier"), "augments"),
            "recipes": recipes, "recipe_metadata": recipe_metadata,
            "unresolved": {kind: sorted(values) for kind, values in unresolved.items()}}


def reference(catalog):
    data = catalog.pack.get("academy", {})
    return data if data.get("season") == catalog.season and same_patch(data.get("source_patch"), catalog.patch) and data.get("comps") else {}


def active_comps(catalog):
    return reference(catalog).get("comps", catalog.pack.get("comps", []))


def augment_rating(catalog, identifier, stage=None):
    data = reference(catalog)
    if data:
        tiers = data.get("augment_tiers", {})
        value = tiers.get(stage, {}).get(identifier) or tiers.get("All", {}).get(identifier)
        if value:
            return {**value, "stage": stage if identifier in tiers.get(stage, {}) else "All"}
        # Synthetic/custom catalogs without raw MetaTFT payload keep academy as the sole
        # rating source; real synced catalogs may fall back to the full raw tier list.
        if not catalog.pack.get("raw"):
            return {}
    tier = catalog.pack.get("tiers", {}).get(identifier)
    if not tier:
        raw_index = catalog.pack.get("_raw_tier_index")
        if raw_index is None:
            raw_index = {}
            raw_tl = (
                ((catalog.pack.get("raw") or {}).get("tiers") or {})
                .get("content", {}).get("content", {}).get("tierList", [])
            )
            for grp in raw_tl:
                lbl = grp.get("label") if isinstance(grp, dict) else None
                if not lbl:
                    continue
                for entry in (grp.get("content") or ()):
                    eid = entry.get("id") if isinstance(entry, dict) else None
                    if eid:
                        raw_index[str(eid)] = lbl
            catalog.pack["_raw_tier_index"] = raw_index
        tier = raw_index.get(identifier)
    return {"tier": tier, "provider": "MetaTFT", "stage": None} if tier else {}


def stats_text(comp):
    if comp.get("provider") == "TFT Academy":
        return f"TFT Academy 专家评级 {comp['tier']} · {comp['source_patch']}；未提供该阵容的胜率与样本量。"
    return f"样本 {comp['count']:,}，平均名次 {comp['avg']:.2f}，前四率 {comp['top4']:.1%}，吃鸡率 {comp['win']:.1%}。"


# Curated Simplified Chinese display names for TFT Academy Set 19 compositions.
ACADEMY_ZH_NAMES = {
    "jaxdd": "赌狗贾克斯",
    "swiftstriker kayle": "迅击鼓手 · 凯尔",
    "vayne graves": "薇恩 · 格雷福斯",
    "backstage access": "古典爵士 · 梅尔",
    "ahri yuumi": "爵士 · 阿狸悠米",
    "renegade reroll": "赌非主流 · 奇亚娜",
    "ashe lulu": "赌艾希 · 璐璐",
    "draven kai'sa": "德莱文 · 卡莎",
    "trickshot juggs": "主宰花式射手",
    "chordekaiser": "五杀 · 莫德凯撒",
    "goth baddie": "哥特泽丽九五",
    "hyperpop reroll": "赌高能流行",
    "jazz jinx yuumi": "爵士 · 金克丝悠米",
    "heartsteel aphelios": "心之钢 · 厄斐琉斯",
    "jazz jhin": "爵士古典 · 烬",
    "beach beats": "海之歌 · 格雷福斯",
    "k/da re/roll": "赌 K/DA",
    "ionic spark": "离子火花 · 格温金克丝",
    "malzahar prodigy": "天才 · 玛尔扎哈",
    "xayah flex": "国风灵活 · 霞",
    "sad senna": "EMO 赌赛娜",
    "slayer viego": "舞者 · 佛耶戈",
    "sona max cap": "十人口大成琴女",
    "diego": "德莱文 · 佛耶戈",
    "pentakayle": "五杀 · 凯尔",
    "swiftstriker graves": "迅击鼓手 · 格雷福斯",
    "goth vladdies": "哥特 · 弗拉基米尔九五",
    "ahri alune": "阿狸 · 拉露恩",
    "jazz vayne": "爵士摇滚 · 薇恩",
    "sad sax": "EMO 爵士 · 巴德",
    "true damage cashout": "真实伤害收菜",
    "encore ezreal": "安可赌伊泽瑞尔",
    "fire/starter": "K/DA 阿卡丽 · 阿狸",
    "kaynarina": "凯隐 · 卡特琳娜",
    "karthus juggs": "主宰 · 卡尔萨斯",
    "ashe strikers": "迅击 · 艾希",
    "renegraves": "海之歌 · 雷克顿格雷福斯",
    "beast gu feng": "国风九五 · 霞",
    "dig on this jazz": "专属强化 · 爵士巴德",
    "100% chance of slay": "专属强化 · 伊芙琳",
    "he's electric kennen": "电耗子凯南（专属强化）",
    "lifeguard on duty renekton": "救生员雷克顿（专属强化）",
    "dancin n prancin lillia": "蹦蹦跳跳莉莉娅（专属强化）",
    "axe crescendo olaf": "狂斧奥拉夫（专属强化）",
    "punch line sett": "爆梗重拳瑟提（专属强化）",
    "bite marks elise": "齿痕伊莉丝（专属强化）",
    "tibbers, i can't see the stage annie": "提伯斯安妮（专属强化）",
}


def translate_academy_name(comp, catalog, primary=None):
    """Return a natural Simplified Chinese display name for a TFT Academy comp."""
    raw_name = str((comp or {}).get("name") or "").strip()
    if not raw_name:
        return catalog.name(primary) if (catalog and primary) else ""
    # Already contains Chinese characters
    if re.search(r"[\u3400-\u9fff]", raw_name):
        return raw_name
    key = re.sub(r"\s+", " ", raw_name).casefold()
    if key in ACADEMY_ZH_NAMES:
        return ACADEMY_ZH_NAMES[key]

    # Automatic fallback for future patches / newly added Academy guides:
    # only rewrite when the title looks like a real TFT guide name (contains known unit/trait/style tokens)
    # so generic synthetic placeholders (e.g., "Example 1") keep their original title.
    known_tokens = (
        "reroll", "re/roll", "fast", "flex", "cap", "cashout", "vertical",
        "jazz", "k/da", "heartsteel", "pentakill", "true damage", "hyperpop",
        "prodigy", "slayer", "goth", "encore", "ionic", "striker", "trickshot",
        "jugg", "renegade", "gu feng", "beach", "collab", "sona", "smeech",
        "ahri", "jax", "kayle", "vayne", "graves", "jinx", "jhin", "xayah",
        "kennen", "akali", "viego", "draven", "ashe", "lulu", "ezreal",
        "mordekaiser", "karthus", "senna", "malzahar", "aphelios", "mel",
    )
    if not any(tok in key for tok in known_tokens):
        return raw_name

    carry_id = primary or ((comp.get("builds") or [{}])[0].get("unit") if comp.get("builds") else None)
    carry_zh = catalog.name(carry_id) if (catalog and carry_id) else ""
    req_augs = [catalog.name(a) for a in (comp.get("required_augments") or []) if catalog]
    if req_augs and carry_zh:
        return f"{req_augs[0]} · {carry_zh}（专属强化）"

    trait_ids = list(comp.get("traits") or [])
    trait_zh = catalog.name(trait_ids[0]) if (catalog and trait_ids) else ""
    style = str(comp.get("style") or "")
    prefix = ""
    if "Reroll" in style:
        prefix = "赌"
    elif "Fast 9" in style:
        prefix = "速九 · "

    if trait_zh and carry_zh:
        return f"{prefix}{trait_zh} · {carry_zh}"
    if carry_zh:
        return f"{prefix}{carry_zh}"
    return raw_name
