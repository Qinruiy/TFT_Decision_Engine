"""S19 Artifact (Ornn / Artifact Anvil) statistics, champion/comp matching, and item replacement engine."""
from __future__ import annotations

from functools import lru_cache
import re

from .comp_library import CompLibrary
from .overlay_model import core_gear, secondary_gear
from .visual_attributes import base_item_id


def is_artifact_item(item_id: str | None) -> bool:
    """Return True if item_id is an S19 Artifact (DA_Artifact_* / DA_Item_Artifact_*)."""
    s = str(item_id or "")
    return "Artifact" in s and "Component_" not in s


def is_radiant_item(item_id: str | None) -> bool:
    """Return True if item_id is a playable S19 Radiant item (excluding consumable chests)."""
    s = str(item_id or "")
    return ("Radiant" in s) and ("Chest" not in s) and ("Component_" not in s)


def is_component_item(item_id: str | None) -> bool:
    """Return True if item_id is an S19 base item component."""
    s = str(item_id or "")
    return "Component_" in s


# Curated held-item golden synergy pairs for S19 Artifacts: (held_base_ids, concise_synergy_note)
_ARTIFACT_SYNERGY_RULES: dict[str, list[tuple[tuple[str, ...], str]]] = {
    "DA_Artifact_BlightingJewel": [
        (("DA_GuinsoosRageblade", "DA_NashorsTooth", "DA_SpearOfShojin", "DA_RedBuff"), "高频叠层极速削魔抗回蓝"),
    ],
    "DA_Artifact_LightshieldCrest": [
        (("DA_GargoyleStoneplate", "DA_BrambleVest", "DA_DragonsClaw", "DA_ProtectorsVow"), "高双抗让全队护盾翻倍"),
    ],
    "DA_Artifact_TitanicHydra": [
        (("DA_WarmogsArmor", "DA_SteraksGage", "DA_Bloodthirster", "DA_SpiritVisage"), "血量转顺劈伤害与续航拉满"),
    ],
    "DA_Artifact_HellfireHatchet": [
        (("DA_Bloodthirster", "DA_SteraksGage", "DA_TitansResolve"), "残血攻速斩杀更稳不易暴毙"),
    ],
    "DA_Artifact_LichBane": [
        (("DA_SpearOfShojin", "DA_BlueBuff", "DA_NashorsTooth"), "高频施法连续触发强化普攻"),
    ],
    "DA_Artifact_GoldCollector": [
        (("DA_InfinityEdge", "DA_LastWhisper", "DA_GuinsoosRageblade"), "高爆发暴击收割滚经济"),
    ],
    "DA_Artifact_GamblersBlade": [
        (("DA_GuinsoosRageblade", "DA_RedBuff", "DA_KrakensFury"), "高速叠攻速印钞效率翻倍"),
    ],
    "DA_Artifact_WitsEnd": [
        (("DA_GuinsoosRageblade", "DA_TitansResolve", "DA_KrakensFury"), "攻速附伤叠加全能吸血拉满"),
    ],
    "DA_Artifact_TheIndomitable": [
        (("DA_WarmogsArmor", "DA_SpiritVisage", "DA_GargoyleStoneplate"), "拉人免控单顶坦度与回血质变"),
    ],
    "DA_Artifact_EternalPact": [
        (("DA_RabadonsDeathcap", "DA_JeweledGauntlet", "DA_ArchangelsStaff", "DA_WarmogsArmor"), "高法强给主坦厚盾并靠主坦施法极速回蓝"),
    ],
    "DA_Artifact_VoidGauntlet": [
        (("DA_WarmogsArmor", "DA_SpiritVisage", "DA_SteraksGage", "DA_GargoyleStoneplate"), "高血量存满伤害阵亡大范围法伤自爆"),
    ],
    "DA_Artifact_AegisOfDawn": [
        (("DA_Artifact_AegisOfDusk", "DA_BrambleVest", "DA_GargoyleStoneplate"), "高护甲偷甲回血，配黄昏圣盾频率翻倍"),
    ],
    "DA_Artifact_AegisOfDusk": [
        (("DA_Artifact_AegisOfDawn", "DA_DragonsClaw", "DA_GargoyleStoneplate"), "高魔抗偷魔抗打法伤，配黎明圣盾频率翻倍"),
    ],
    "DA_Artifact_DeathsDefiance": [
        (("DA_TitansResolve", "DA_SteraksGage", "DA_GuinsoosRageblade"), "近战战士残局容错拉满"),
    ],
    "DA_Artifact_Manazane": [
        (("DA_JeweledGauntlet", "DA_RabadonsDeathcap", "DA_ArchangelsStaff"), "开局秒连放两次高爆发技能"),
    ],
    "DA_Artifact_Fishbones": [
        (("DA_InfinityEdge", "DA_GuinsoosRageblade", "DA_Deathblade"), "安全射程拉满输出"),
    ],
    "DA_Artifact_RapidFirecannon": [
        (("DA_InfinityEdge", "DA_GuinsoosRageblade", "DA_Deathblade", "DA_Bloodthirster"), "远距离安全输出或近战无伤打人"),
    ],
    "DA_Artifact_SnipersFocus": [
        (("DA_InfinityEdge", "DA_JeweledGauntlet", "DA_GuinsoosRageblade", "DA_SpearOfShojin"), "远距离百分比增伤爆炸"),
    ],
    "DA_Artifact_HorizonFocus": [
        (("DA_ProtectorsVow", "DA_Evenshroud", "DA_AdaptiveHelm"), "稳定先手控场触发闪电斩杀"),
    ],
    "DA_Artifact_ZhonyasParadox": [
        (("DA_JeweledGauntlet", "DA_RabadonsDeathcap", "DA_ArchangelsStaff"), "残血金身清仇恨多打两轮爆发"),
    ],
    "DA_Artifact_Dawncore": [
        (("DA_JeweledGauntlet", "DA_RabadonsDeathcap", "DA_ArchangelsStaff"), "减蓝耗后法强爆发频率翻倍"),
    ],
}

# Functional overlap / conflict checks against already held completed items
_SHRED_MR_ITEMS = frozenset({"DA_VoidStaff", "DA_IonicSpark", "DA_Artifact_BlightingJewel", "DA_Artifact_StatikkShiv"})
_SUNDER_ARMOR_ITEMS = frozenset({"DA_LastWhisper", "DA_Evenshroud"})
_BURN_WOUND_ITEMS = frozenset({"DA_SunfireCape", "DA_Morellonomicon", "DA_RedBuff"})
_SUSTAIN_ITEMS = frozenset({"DA_Bloodthirster", "DA_HandOfJustice", "DA_HextechGunblade", "DA_Artifact_DeathsDefiance", "DA_Artifact_WitsEnd"})
_PURE_AS_ITEMS = frozenset({"DA_GuinsoosRageblade", "DA_RedBuff", "DA_NashorsTooth", "DA_KrakensFury", "DA_Artifact_GamblersBlade", "DA_Artifact_RapidFirecannon"})

# Curated Radiant (光明装) strength tiers & 1-line tips for Radiant Armory 5-choice
_RADIANT_TIER_META: dict[str, tuple[str, float, str]] = {
    "DA_GargoyleStoneplate_Radiant": ("S", 3.88, "T0顶级光明前排：单顶双抗与秒回血质变，任意主坦通吃"),
    "DA_WarmogsArmorRadiant": ("S", 3.92, "T0顶级光明肉装：巨额生命值+百分比回血，前排坦度翻倍"),
    "DA_GuinsoosRagebladeRadiant": ("S", 3.90, "T0攻速核心神装：叠速翻倍，攻速主C直接起飞"),
    "DA_JeweledGauntletRadiant": ("S", 3.95, "T0法爆爆发神装：超高法强与暴击倍率，法系主C首选"),
    "DA_SpearOfShojinRadiant": ("S", 3.96, "T0启动神装：超高回蓝与双攻，技能主C无缝施法"),
    "DA_InfinityEdgeRadiant": ("S", 3.98, "T0物理暴击神装：高额物攻+100%暴击伤害质变"),
    "DA_BloodthirsterRadiant": ("S", 4.00, "T0战士续航神装：超厚护盾与高全能吸血，近战主C不死"),
    "DA_SteraksGageRadiant": ("S", 4.02, "T0近战血手：巨额血盾与攻击力，战士主C极强"),
    "DA_DragonsClawRadiant": ("S", 4.03, "高魔抗+高频最大生命回血，法系大环境最强前排"),
    "DA_SpiritVisage_Radiant": ("S", 4.04, "高额免伤+持续百分比回血，单顶主坦越打越肉"),
    "DA_AdaptiveHelm_Radiant": ("S", 4.05, "前排双抗/后排高速回蓝两开花，极度百搭"),
    "DA_MorellonomiconRadiant": ("A", 4.08, "高法强+全屏持久重伤，大范围技能副C/主C极佳"),
    "DA_RedBuffRadiant": ("A", 4.09, "超高攻速+全队增伤重伤，射手与攻速核百搭"),
    "DA_CrownguardRadiant": ("A", 4.10, "开局超厚护盾+破盾高法强，法坦主坦绝配"),
    "DA_TitansResolveRadiant": ("A", 4.11, "满层巨额双攻双抗与免控，近战战士叠满无敌"),
    "DA_RabadonsDeathcap_Radiant": ("A", 4.12, "纯法强数值天花板，吃高法强系数的主C收益极高"),
    "DA_HandOfJusticeRadiant": ("A", 4.13, "同时享双攻双爆与高吸血，刺客/战士/法核通吃"),
    "DA_HextechGunbladeRadiant": ("A", 4.14, "高额双攻同时大幅奶前排主坦，保前排神装"),
    "DA_NashorsToothRadiant": ("A", 4.14, "施法后超高攻速回蓝循环，法系主C强力启动件"),
    "DA_GiantSlayer_Radiant": ("A", 4.15, "高双攻+对前排巨额增伤，后期过肉神装"),
    "DA_StrikersFlailRadiant": ("A", 4.15, "暴击触发高额全伤加成，配无尽/法爆输出爆炸"),
    "DA_BlueBuffRadiant": ("A", 4.16, "低蓝条法核无限连发技能，启动极快"),
    "DA_ArchangelsStaffRadiant": ("A", 4.16, "残局无限叠法强毁天灭地，慢节奏阵极强"),
    "DA_KrakensFury_Radiant": ("A", 4.17, "普攻持续叠加高额攻击力，长线射手大杀器"),
    "DA_ThiefsGlovesRadiant": ("A", 4.12, "每回合随机两件光明装，给空装高费五费副C极赚"),
    "DA_ProtectorsVowRadiant": ("A", 4.18, "开局秒放技能+高双抗护盾，功能控场前排极强"),
    "DA_SteadfastHeartRadiant": ("A", 4.18, "全程高额减伤，硬抗集火极稳"),
    "DA_BrambleVestRadiant": ("A", 4.19, "克制物理暴击阵，高护甲+反伤清场"),
    "DA_SunfireCape_Radiant": ("B", 4.22, "大范围高频灼烧重伤，前中期连胜强势"),
    "DA_IonicSparkRadiant": ("B", 4.22, "大范围减魔抗+高额电击反伤，法阵前排核心功能装"),
    "DA_EvenshroudRadiant": ("B", 4.23, "大范围破甲+高双抗，物理阵主坦核心功能装"),
    "DA_VoidStaffRadiant": ("B", 4.24, "高攻速法强+群体削魔抗，法阵缺破魔抗时必拿"),
    "DA_LastWhisperRadiant": ("B", 4.24, "高攻速暴击+群体破甲，物理阵缺破甲时必拿"),
    "DA_DeathbladeRadiant": ("B", 4.21, "超高面板物理攻击力，吃纯AD倍率射手很猛"),
    "DA_EdgeOfNightRadiant": ("B", 4.25, "不可选中脱仇恨+高攻速物攻，近战刺客防集火"),
    "DA_QuicksilverRadiant": ("B", 4.26, "超长免控+持续叠攻速，怕控制的近战主C必选"),
}


def _collect_held_base_items(scan: dict | None) -> list[str]:
    if not isinstance(scan, dict):
        return []
    out: list[str] = []
    for key in ("equipped_items", "bench_equipped_items", "inventory_items", "manual_owned_items"):
        for iid in (scan.get(key) or ()):
            if not iid or is_component_item(iid):
                continue
            out.append(base_item_id(str(iid)))
    return out


def _team_utility_group_label(item_base_id: str) -> tuple[frozenset[str], str] | None:
    if item_base_id in _SHRED_MR_ITEMS:
        return _SHRED_MR_ITEMS, "减魔抗"
    if item_base_id in _SUNDER_ARMOR_ITEMS:
        return _SUNDER_ARMOR_ITEMS, "破甲"
    if item_base_id in _BURN_WOUND_ITEMS:
        return _BURN_WOUND_ITEMS, "重伤灼烧"
    return None


# Rich domain profiles for all 32 S19 Artifacts:
# role: "carry_ap" | "carry_ad" | "carry_as" | "carry_melee" | "tank" | "flex"
# replaces: standard completed items this artifact directly substitutes for (first matched in comp gear is credited)
# champions: signature S19 champions that gain outsized value from this artifact
ARTIFACT_PROFILES: dict[str, dict] = {
    "DA_Artifact_BlightingJewel": {
        "role": "carry_ap",
        "tag": "高频法伤削魔抗回蓝",
        "replaces": ["DA_VoidStaff", "DA_JeweledGauntlet", "DA_ArchangelsStaff", "DA_SpearOfShojin"],
        "champions": ["DA_Malzahar19", "DA_Mel19", "DA_Teemo19", "DA_Taliyah19", "DA_19_Ahri", "DA_Syndra19"],
        "tip": "持续多段法伤英雄最强神器：快速把前排魔抗削至 0 后每次伤害狂回蓝，给玛尔扎哈/提莫/梅尔质变。",
    },
    "DA_Artifact_TitanicHydra": {
        "role": "carry_melee",
        "tag": "近战血量转溅射物理",
        "replaces": ["DA_SteraksGage", "DA_TitansResolve", "DA_Bloodthirster", "DA_InfinityEdge"],
        "champions": ["DA_Mordekaiser19", "DA_Wukong19", "DA_Yone19", "DA_Yasuo19", "DA_LeeSin19", "DA_Briar19"],
        "tip": "近战战士兼顾高坦度与顺劈清场，配饮血/泰坦或狂徒收益极高，莫德凯撒/永恩/悟空极适配。",
    },
    "DA_Artifact_GamblersBlade": {
        "role": "carry_as",
        "tag": "攻速打钱经济核",
        "replaces": ["DA_GuinsoosRageblade", "DA_RedBuff", "DA_NashorsTooth", "DA_GiantSlayer"],
        "champions": ["DA_Zeri19", "DA_Kayle19", "DA_Aphelios19", "DA_TwistedFate19", "DA_Jinx19", "DA_Draven19"],
        "tip": "前中期高攻速主C打工印钞神器，卡 30 金以上攻速拉满；后期可保留给高攻速射手/迅击鼓手。",
    },
    "DA_Artifact_ZhonyasParadox": {
        "role": "carry_ap",
        "tag": "法系保命免控不可选中",
        "replaces": ["DA_HandOfJustice", "DA_JeweledGauntlet", "DA_RabadonsDeathcap", "DA_NightHarvester"],
        "champions": ["DA_Gwen19", "DA_Vladimir19", "DA_AkaliKDA19", "DA_Mel19", "DA_Evelynn19", "DA_Swain19"],
        "tip": "前排法战与刺客防暴毙神装：残血金身清仇恨，格温/弗拉基米尔/阿卡丽/梅尔极其强势。",
    },
    "DA_Artifact_GoldCollector": {
        "role": "carry_ad",
        "tag": "物理暴击斩杀打钱",
        "replaces": ["DA_InfinityEdge", "DA_Deathblade", "DA_GiantSlayer", "DA_LastWhisper"],
        "champions": ["DA_Jhin19", "DA_MissFortune19", "DA_Xayah19", "DA_Draven19", "DA_Vayne19", "DA_Qiyana19"],
        "tip": "物理高爆发收割印钞机，烬/厄运小姐/霞/奇亚娜早拿到能滚起巨大经济雪球。",
    },
    "DA_Artifact_LichBane": {
        "role": "carry_ap",
        "tag": "低蓝耗放技能后强化普攻",
        "replaces": ["DA_JeweledGauntlet", "DA_RabadonsDeathcap", "DA_NashorsTooth", "DA_ArchangelsStaff"],
        "champions": ["DA_Gwen19", "DA_19_Ahri", "DA_TwistedFate19", "DA_Yuumi19", "DA_Aurora19", "DA_AkaliKDA19"],
        "tip": "高频施法英雄爆发翻倍，给低蓝条/快攻速法核（阿狸/格温/崔斯特/阿萝拉）收益拉满。",
    },
    "DA_Artifact_LightshieldCrest": {
        "role": "tank",
        "tag": "双抗转全队护盾主坦神装",
        "replaces": ["DA_GargoyleStoneplate", "DA_BrambleVest", "DA_DragonsClaw", "DA_Crownguard"],
        "champions": ["DA_Yorick19", "DA_Garen19", "DA_Leona19", "DA_Rell19", "DA_Thresh19", "DA_KSante19"],
        "tip": "双抗越高护盾越厚，直接给高双抗主坦（蕾欧娜/约里克/锤石/芮尔/盖伦），配石像鬼板甲绝配。",
    },
    "DA_Artifact_WitsEnd": {
        "role": "carry_as",
        "tag": "攻速附带魔伤与吸血",
        "replaces": ["DA_Bloodthirster", "DA_GuinsoosRageblade", "DA_HandOfJustice", "DA_NashorsTooth"],
        "champions": ["DA_Mordekaiser19", "DA_Kayle19", "DA_Zeri19", "DA_Yone19", "DA_TwistedFate19", "DA_Gwen19"],
        "tip": "兼顾高攻速、附带魔伤与全能吸血，高攻速近战或混伤主C（莫德凯撒/凯尔/泽丽/永恩）极好用。",
    },
    "DA_Artifact_EternalPact": {
        "role": "carry_ap",
        "tag": "后排法核绑定主坦联动回蓝套盾",
        "replaces": ["DA_SpearOfShojin", "DA_BlueBuff", "DA_ArchangelsStaff", "DA_RabadonsDeathcap"],
        "champions": ["DA_Seraphine19_Indie", "DA_Mel19", "DA_19_Ahri", "DA_Malzahar19", "DA_Teemo19", "DA_Syndra19", "DA_Lulu19"],
        "tip": "前后排联动法系神器：务必给后排法核/辅助佩戴来绑定己方最高血量主坦（如可酷伯/蒙多），千万别给主坦自己穿；主坦施法狂回蓝、每6秒按法强给主坦套厚盾，主坦阵亡后爆发收割。",
    },
    "DA_Artifact_InfinityForce": {
        "role": "flex",
        "tag": "全属性面板万金油",
        "replaces": ["DA_SteraksGage", "DA_HandOfJustice", "DA_TitansResolve", "DA_GiantSlayer"],
        "champions": ["DA_Mordekaiser19", "DA_Akali_TrueDamage19", "DA_Yone19", "DA_Vi19", "DA_Smeech19", "DA_LeeSin19"],
        "tip": "全能面板怪，物理/法系/战士都能直接戴，特别适合吃双攻双抗血量的近战核心。",
    },
    "DA_Artifact_StatikkShiv": {
        "role": "carry_as",
        "tag": "高频电弧群体法伤削魔抗",
        "replaces": ["DA_VoidStaff", "DA_GuinsoosRageblade", "DA_NashorsTooth", "DA_RedBuff"],
        "champions": ["DA_TwistedFate19", "DA_Kayle19", "DA_Zeri19", "DA_Bard19", "DA_Jinx19", "DA_Kaisa19"],
        "tip": "高攻速英雄高频触发电弧清后排，兼顾攻速与群体法伤，给崔斯特/凯尔/泽丽/巴德表现亮眼。",
    },
    "DA_Artifact_TheIndomitable": {
        "role": "tank",
        "tag": "免控拉人+15%最大生命单顶主坦",
        "replaces": ["DA_SteadfastHeart", "DA_SpiritVisage", "DA_WarmogsArmor", "DA_GargoyleStoneplate"],
        "champions": ["DA_Yorick19", "DA_Garen19", "DA_Kobuko19", "DA_Thresh19", "DA_DrMundo19", "DA_Zac19"],
        "tip": "大幅降移速换取全程免控、+15%最大生命并将目标拉入近战，给单顶主坦（约里克/可酷伯/盖伦/蒙多）极强。",
    },
    "DA_Artifact_HellfireHatchet": {
        "role": "carry_melee",
        "tag": "高攻速百分比生命物理斩杀",
        "replaces": ["DA_GiantSlayer", "DA_GuinsoosRageblade", "DA_SteraksGage", "DA_TitansResolve"],
        "champions": ["DA_Mordekaiser19", "DA_Briar19", "DA_Yone19", "DA_Yasuo19", "DA_Olaf19", "DA_Vi19"],
        "tip": "血量越低攻速越快且附带最大生命伤害，配饮血/血手给近战战士（莫德凯撒/贝蕾亚/永恩）极猛。",
    },
    "DA_Item_Artifact_TalismanOfAscension": {
        "role": "tank",
        "tag": "22秒延迟飞升变身大魔王",
        "replaces": ["DA_WarmogsArmor", "DA_TitansResolve", "DA_SpiritVisage", "DA_SteraksGage"],
        "champions": ["DA_DrMundo19", "DA_Garen19", "DA_Yorick19", "DA_Vladimir19", "DA_Zac19", "DA_Nunu19"],
        "tip": "必须给能稳活过 22 秒的超肉前排/法坦（蒙多/盖伦/约里克/弗拉基米尔），飞升后毁天灭地。",
    },
    "DA_Artifact_HorizonFocus": {
        "role": "carry_ap",
        "tag": "眩晕控制触发雷击百分比真伤",
        "replaces": ["DA_Morellonomicon", "DA_JeweledGauntlet", "DA_ArchangelsStaff", "DA_ProtectorsVow"],
        "champions": ["DA_Thresh19", "DA_Alistar19", "DA_Amumu19", "DA_Zac19", "DA_Nautilus19", "DA_Rakan19"],
        "tip": "只给带稳定群体/高频眩晕控制的弈子（锤石/扎克/阿木木/洛/阿利斯塔），没控制千万别乱给。",
    },
    "DA_Artifact_Dawncore": {
        "role": "carry_ap",
        "tag": "叠法强与减蓝耗高频施法",
        "replaces": ["DA_SpearOfShojin", "DA_BlueBuff", "DA_ArchangelsStaff", "DA_RabadonsDeathcap"],
        "champions": ["DA_Mel19", "DA_Taliyah19", "DA_19_Ahri", "DA_Sona19", "DA_Janna19", "DA_Syndra19"],
        "tip": "每次施法永久降低最大法力值，越打放技能越快，梅尔/塔莉垭/阿狸/娑娜拿到直接化身机关枪。",
    },
    "DA_Artifact_NavoriFlickerblade": {
        "role": "carry_as",
        "tag": "普攻无限叠攻速与双攻",
        "replaces": ["DA_GuinsoosRageblade", "DA_RedBuff", "DA_GiantSlayer", "DA_KrakenSlayer"],
        "champions": ["DA_Zeri19", "DA_Kayle19", "DA_Aphelios19", "DA_Jinx19", "DA_Vayne19", "DA_Draven19"],
        "tip": "加强版羊刀，攻速叠加极快且额外加双攻，所有普攻流射手/迅击鼓手（泽丽/凯尔/金克丝/厄斐琉斯）毕业神装。",
    },
    "DA_Artifact_MogulsMail": {
        "role": "tank",
        "tag": "挨打叠双抗血量满层掉金币",
        "replaces": ["DA_WarmogsArmor", "DA_GargoyleStoneplate", "DA_SpiritVisage", "DA_SunfireCape"],
        "champions": ["DA_Leona19", "DA_Yorick19", "DA_KSante19", "DA_Garen19", "DA_Braum19", "DA_Zac19"],
        "tip": "前中期单顶主坦超级印钞机，每回合稳定产钱+高坦度，特别适合运营速8/速9阵容。",
    },
    "DA_Artifact_Mittens": {
        "role": "carry_melee",
        "tag": "高攻速免冰冷减伤与移速",
        "replaces": ["DA_Quicksilver", "DA_GuinsoosRageblade", "DA_TitansResolve", "DA_Bloodthirster"],
        "champions": ["DA_Mordekaiser19", "DA_Yone19", "DA_Yasuo19", "DA_Zeri19", "DA_Briar19", "DA_Viego19"],
        "tip": "自带超高攻速与 20% 减伤+免攻速削减，近战主C（莫德凯撒/永恩/亚索）戴上丝滑输出。",
    },
    "DA_Artifact_Fishbones": {
        "role": "carry_ad",
        "tag": "射程翻倍随机锁定切后排",
        "replaces": ["DA_GiantSlayer", "DA_Deathblade", "DA_RedBuff", "DA_GuinsoosRageblade"],
        "champions": ["DA_Jhin19", "DA_Draven19", "DA_Vayne19", "DA_Aphelios19", "DA_Xayah19", "DA_MissFortune19"],
        "tip": "直接越过前排抽奖秒杀敌方后排主C，高单发物理主C（德莱文/烬/霞/薇恩）拿了极具翻盘上限。",
    },
    "DA_Artifact_Hullcrusher": {
        "role": "tank",
        "tag": "孤立单顶巨额双抗与生命",
        "replaces": ["DA_GargoyleStoneplate", "DA_WarmogsArmor", "DA_BrambleVest", "DA_DragonsClaw"],
        "champions": ["DA_Yorick19", "DA_Garen19", "DA_Thresh19", "DA_Leona19", "DA_Vladimir19", "DA_KSante19"],
        "tip": "注意站位：周围 1 格不能站友军！适合单顶前排主坦或单排副坦，切记别把其他前排贴着放。",
    },
    "DA_Artifact_AegisOfDawn": {
        "role": "tank",
        "tag": "高频偷护甲按护甲回血主坦",
        "replaces": ["DA_BrambleVest", "DA_GargoyleStoneplate", "DA_ProtectorsVow", "DA_SunfireCape"],
        "champions": ["DA_Leona19", "DA_Yorick19", "DA_Garen19", "DA_Kobuko19", "DA_Thresh19", "DA_Braum19"],
        "tip": "每2.5秒偷取1格内敌人护甲并按自身护甲回血，与黄昏圣盾同穿频率翻倍；直接给主坦替代反甲/板甲。",
    },
    "DA_Artifact_CappaJuice": {
        "role": "flex",
        "tag": "参与击杀叠帽子永久加双攻",
        "replaces": ["DA_RabadonsDeathcap", "DA_Deathblade", "DA_GiantSlayer", "DA_JeweledGauntlet"],
        "champions": ["DA_Mel19", "DA_19_Ahri", "DA_Jinx19", "DA_Mordekaiser19", "DA_Gwen19", "DA_Draven19"],
        "tip": "每次参与击杀戴一顶帽子永久 +1% 物攻与 +1% 法强（阵亡掉 20%），物理/法系主C通用，越早拿滚雪球越猛。",
    },
    "DA_Artifact_SeekersArmguard": {
        "role": "carry_ap",
        "tag": "击杀叠加双抗法强法战装",
        "replaces": ["DA_TitansResolve", "DA_ArchangelsStaff", "DA_Crownguard", "DA_RabadonsDeathcap"],
        "champions": ["DA_Gwen19", "DA_Vladimir19", "DA_Swain19", "DA_AkaliKDA19", "DA_Evelynn19", "DA_Rell19"],
        "tip": "前排法系战士核心神器：收割越猛越肉，格温/弗拉基米尔/斯维因/阿卡丽必抢。",
    },
    "DA_Artifact_DeathsDefiance": {
        "role": "carry_melee",
        "tag": "一半伤害转流血防被秒+吸血",
        "replaces": ["DA_Bloodthirster", "DA_SteraksGage", "DA_HandOfJustice", "DA_EdgeOfNight"],
        "champions": ["DA_Mordekaiser19", "DA_Yone19", "DA_Yasuo19", "DA_LeeSin19", "DA_Qiyana19", "DA_Briar19"],
        "tip": "近战主C防瞬间蒸发神装，相当于强化版饮血+免秒，莫德凯撒/永恩/奇亚娜/亚索极适配。",
    },
    "DA_Artifact_Manazane": {
        "role": "carry_ap",
        "tag": "首次施法后狂回120蓝连放技能",
        "replaces": ["DA_SpearOfShojin", "DA_BlueBuff", "DA_NashorsTooth", "DA_ArchangelsStaff"],
        "champions": ["DA_Mel19", "DA_Taliyah19", "DA_MissFortune19", "DA_Janna19", "DA_Sona19", "DA_Alune19"],
        "tip": "高蓝耗大招流主C核爆神器：开局连甩两三个大招直接清屏，梅尔/塔莉垭/厄运小姐/娑娜质变。",
    },
    "DA_Artifact_VoidGauntlet": {
        "role": "tank",
        "tag": "前排储存最大生命阵亡大范围自爆",
        "replaces": ["DA_WarmogsArmor", "DA_SpiritVisage", "DA_SteadfastHeart", "DA_SunfireCape"],
        "champions": ["DA_Kobuko19", "DA_DrMundo19", "DA_Zac19", "DA_Garen19", "DA_Yorick19", "DA_Braum19"],
        "tip": "高血量前排坦克神器：开局与每秒持续储存最大生命值，阵亡时对4格内敌人平分等额法伤；务必给高血主坦（可酷伯/蒙多/扎克/盖伦），配狂徒/振奋收益爆炸。",
    },
    "DA_Artifact_SilvermereDawn": {
        "role": "carry_melee",
        "tag": "巨额攻击双抗免控+普攻眩晕",
        "replaces": ["DA_SteraksGage", "DA_Deathblade", "DA_Quicksilver", "DA_TitansResolve"],
        "champions": ["DA_Wukong19", "DA_LeeSin19", "DA_Mordekaiser19", "DA_Vi19", "DA_Graves19", "DA_Qiyana19"],
        "tip": "注意会锁定 0.5 攻速！千万别给吃攻速的射手，只给高技能倍率/近战一击必杀战士（悟空/李青/奇亚娜/蔚）。",
    },
    "DA_Artifact_AegisOfDusk": {
        "role": "tank",
        "tag": "高频偷魔抗按魔抗打法伤主坦",
        "replaces": ["DA_DragonsClaw", "DA_Evenshroud", "DA_IonicSpark", "DA_GargoyleStoneplate"],
        "champions": ["DA_Yorick19", "DA_Leona19", "DA_Kobuko19", "DA_Thresh19", "DA_Zac19", "DA_Garen19"],
        "tip": "每2.5秒偷取1格内敌人魔抗并按自身魔抗造成法伤，与黎明圣盾同穿频率翻倍；多法系局给主坦替代龙牙/离子火花。",
    },
    "DA_Artifact_LudensTempest": {
        "role": "carry_ap",
        "tag": "溢伤溅射清场爆发",
        "replaces": ["DA_RabadonsDeathcap", "DA_JeweledGauntlet", "DA_GiantSlayer", "DA_Morellonomicon"],
        "champions": ["DA_19_Ahri", "DA_Jhin19", "DA_Aurora19", "DA_Taliyah19", "DA_Mel19", "DA_Syndra19"],
        "tip": "单点高溢伤核爆神器：溢出伤害全额溅射周围，给阿狸/烬/阿萝拉等高单发爆发主C能一枪炸死一片。",
    },
    "DA_Artifact_RapidFireCannon": {
        "role": "carry_melee",
        "tag": "加攻击距离+击杀继续增射程",
        "replaces": ["DA_GuinsoosRageblade", "DA_RedBuff", "DA_Quicksilver", "DA_GiantSlayer"],
        "champions": ["DA_Mordekaiser19", "DA_Yone19", "DA_Yasuo19", "DA_Qiyana19", "DA_Viego19", "DA_Briar19"],
        "tip": "近战战士变远程无伤输出神器：让莫德凯撒/永恩/亚索/奇亚娜站在二排安全输出，避免暴毙。",
    },
    "DA_Artifact_ForbiddenIdol": {
        "role": "tank",
        "tag": "护盾值50%永久转为最大生命",
        "replaces": ["DA_WarmogsArmor", "DA_SpiritVisage", "DA_GargoyleStoneplate", "DA_Crownguard"],
        "champions": ["DA_Garen19", "DA_Rell19", "DA_Thresh19", "DA_Amumu19", "DA_Rakan19", "DA_Yorick19"],
        "tip": "仅推荐给自带高频高额护盾的坦克（盖伦/芮尔/洛）或配护卫/护盾海克斯，普通坦戴收益一般。",
    },
}


def _strip_html(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(text or ""))).strip()


def artifact_stats_table(catalog) -> dict[str, dict]:
    """Compute real S19 placement stats (avg, top4, win, count, tier S/A/B/C) for all 32 artifacts."""
    items = (catalog.entities.get("items") or {}) if catalog else {}
    raw_results = ((catalog.pack.get("raw") or {}).get("items_stats") or {}).get("results") or [] if catalog else []
    places_by_id = {
        r["itemName"]: r.get("places")
        for r in raw_results
        if isinstance(r, dict) and r.get("itemName") and isinstance(r.get("places"), list)
    }

    table: dict[str, dict] = {}
    for iid, ent in items.items():
        if not is_artifact_item(iid):
            continue
        places = places_by_id.get(iid) or []
        cnt = sum(places) if len(places) == 8 else 0
        # Mild Bayesian smoothing toward 4.5 with prior=100 games so low-sample patches stay sane.
        if cnt > 0:
            avg = (sum((idx + 1) * c for idx, c in enumerate(places)) + 4.5 * 100) / (cnt + 100)
            top4 = sum(places[:4]) / cnt
            win = places[0] / cnt
        else:
            avg, top4, win = 4.35, 0.52, 0.13

        if avg <= 4.10:
            tier, base_score = "S", 4.0
        elif avg <= 4.26:
            tier, base_score = "A", 3.0
        elif avg <= 4.40:
            tier, base_score = "B", 2.0
        else:
            tier, base_score = "C", 1.0

        prof = ARTIFACT_PROFILES.get(iid) or {}
        table[iid] = {
            "id": iid,
            "name": ent.get("name") or catalog.name(iid),
            "description": _strip_html(ent.get("description") or ""),
            "count": int(cnt),
            "avg": round(avg, 2),
            "top4": round(top4, 4),
            "win": round(win, 4),
            "tier": tier,
            "base_score": base_score,
            "role": prof.get("role", "flex"),
            "tag": prof.get("tag", "奥恩神器"),
            "replaces": list(prof.get("replaces") or []),
            "champions": [u for u in (prof.get("champions") or []) if u in (catalog.entities.get("champions") or {})],
            "tip": prof.get("tip", ""),
        }
    return table


def _comp_role_slots(comp_details: dict, catalog) -> list[dict]:
    """Extract ordered (role, unit_id, unit_name, item_ids) slots for a comp (主C, 主坦, 副C, 副坦)."""
    gear = comp_details.get("gear") or []
    slots = []
    seen_uids = set()
    for role, group in list(core_gear(gear)) + list(secondary_gear(gear)):
        u = group.get("unit") or {}
        uid = u.get("id")
        if not uid or uid in seen_uids:
            continue
        seen_uids.add(uid)
        item_ids = [base_item_id(it.get("id")) for it in (group.get("summary") or [])[:3] if it.get("id")]
        slots.append({
            "role": role,
            "unit_id": uid,
            "unit_name": u.get("name") or (catalog.name(uid) if catalog else uid),
            "item_ids": item_ids,
        })
    return slots


def _best_comps_for_artifact(catalog, artifact_id: str, stats_row: dict, source: str = "metatft", limit: int = 3) -> list[dict]:
    """Find the top S19 comps that spike hardest with a given artifact."""
    if not catalog:
        return []
    lib = CompLibrary(catalog, source if source in ("metatft", "academy") else "metatft")
    sig_champs = set(stats_row.get("champions") or ())
    rep_set = set(stats_row.get("replaces") or ())
    role = stats_row.get("role", "flex")
    scored = []
    for cid in lib.comps:
        det = lib.details(cid)
        if not det:
            continue
        slots = _comp_role_slots(det, catalog)
        if not slots:
            continue
        best_match = None
        for idx, sl in enumerate(slots):
            uid = sl["unit_id"]
            is_primary = sl["role"] in ("主C", "主坦")
            is_carry = sl["role"] in ("主C", "副C")
            is_tank = sl["role"] in ("主坦", "副坦")
            role_ok = (
                role == "flex"
                or (role == "tank" and is_tank)
                or (role != "tank" and is_carry)
            )
            sig_hit = uid in sig_champs
            rep_hit = next((iid for iid in (stats_row.get("replaces") or ()) if iid in sl["item_ids"]), None)
            pts = 0.0
            if sig_hit:
                pts += 2.2 if is_primary else 1.1
            if role_ok and rep_hit:
                pts += 1.0 if is_primary else 0.45
            elif role_ok and is_primary:
                pts += 0.35
            if pts > 0 and (best_match is None or pts > best_match[0]):
                best_match = (pts, sl, rep_hit, sig_hit)
        if best_match and best_match[0] >= 1.5:
            st = det.get("stats") or {}
            c_avg = float(st["avg"]) if isinstance(st.get("avg"), (int, float)) else 4.6
            scored.append({
                "id": cid,
                "name": det["name"],
                "avg": round(c_avg, 2),
                "holder_id": best_match[1]["unit_id"],
                "holder_name": best_match[1]["unit_name"],
                "holder_role": best_match[1]["role"],
                "replaces_id": best_match[2],
                "replaces_name": catalog.name(best_match[2]) if best_match[2] else None,
                "sig_hit": best_match[3],
                "_score": best_match[0] + max(0.0, (4.8 - c_avg) * 0.45),
            })
    scored.sort(key=lambda r: (-r["_score"], r["avg"], r["name"]))
    return scored[:limit]


def recommend_artifact_for_comp(
    catalog,
    artifact_id: str,
    comp_details: dict | None = None,
    *,
    stats_table: dict | None = None,
    held_items: list[str] | None = None,
) -> dict:
    """Evaluate how well an artifact fits a specific comp + already held items (replace / synergy / conflict)."""
    table = stats_table if stats_table is not None else artifact_stats_table(catalog)
    info = table.get(artifact_id)
    if not info:
        return {
            "id": artifact_id,
            "name": catalog.name(artifact_id) if catalog else str(artifact_id),
            "tier": "B", "avg": 4.35, "top4": 0.52, "win": 0.13,
            "tag": "", "tip": "", "champions": [],
            "fit_delta": 0.0, "fit_tag": None, "fit_tone": None,
            "holder_id": None, "holder_name": None, "holder_role": None,
            "replaces_id": None, "replaces_name": None,
            "synergy_note": None, "conflict_note": None, "advice_line": None,
            "reason": "暂无该神器数据",
        }

    held_list = [base_item_id(x) for x in (held_items or ()) if x]
    held_set = set(held_list)
    recipes = ((catalog.pack.get("recipes") or {}) if catalog else {})

    # Held-item golden synergy check (works both locked and unlocked!)
    synergy_note = None
    synergy_partner_ids: set[str] = set()
    for syn_ids, syn_desc in _ARTIFACT_SYNERGY_RULES.get(artifact_id, ()):
        synergy_partner_ids.update(syn_ids)
        if synergy_note is None:
            hit_syn = next((sid for sid in syn_ids if sid in held_set), None)
            if hit_syn:
                syn_nm = catalog.name(hit_syn) if catalog else hit_syn
                synergy_note = f"配已有【{syn_nm}】：{syn_desc}"

    # Held-item functional conflict / overlap check
    conflict_note = None
    conflict_penalty = 0.0
    if artifact_id in ("DA_Artifact_BlightingJewel", "DA_Artifact_StatikkShiv"):
        overlap_mr = next((x for x in ("DA_VoidStaff", "DA_IonicSpark") if x in held_set), None)
        if overlap_mr:
            nm = catalog.name(overlap_mr) if catalog else overlap_mr
            conflict_note = f"已有【{nm}】提供减魔抗，减抗部分重叠"
            conflict_penalty = 0.25 if artifact_id == "DA_Artifact_BlightingJewel" else 0.40
    if not conflict_note and artifact_id in ("DA_Artifact_DeathsDefiance", "DA_Artifact_WitsEnd"):
        sustain_hits = [x for x in held_list if x in _SUSTAIN_ITEMS]
        if len(sustain_hits) >= 2:
            conflict_note = "已有2件续航装，定位重叠建议转给副C/副坦"
            conflict_penalty = 0.35
    if not conflict_note and artifact_id in ("DA_Artifact_GamblersBlade", "DA_Artifact_RapidFirecannon"):
        as_hits = [x for x in held_list if x in _PURE_AS_ITEMS]
        if len(as_hits) >= 2:
            conflict_note = "已有2件攻速装，缺爆发/保命时注意别溢出"
            conflict_penalty = 0.30

    base_advice = f"✨ {synergy_note}" if synergy_note else (f"⚠️ {conflict_note}" if conflict_note else None)
    base_out = {
        "id": artifact_id,
        "name": info["name"],
        "tier": info["tier"],
        "avg": info["avg"],
        "top4": info["top4"],
        "win": info["win"],
        "count": info["count"],
        "tag": info["tag"],
        "tip": info["tip"],
        "champions": info["champions"],
        "fit_delta": round((0.25 if synergy_note else 0.0) - conflict_penalty, 2),
        "fit_tag": None,
        "fit_tone": None,
        "holder_id": None,
        "holder_name": None,
        "holder_role": None,
        "replaces_id": None,
        "replaces_name": None,
        "synergy_note": synergy_note,
        "conflict_note": conflict_note,
        "advice_line": base_advice,
        "reason": info["tip"] or info["tag"],
    }
    if not comp_details:
        return base_out

    slots = _comp_role_slots(comp_details, catalog)
    sig_champs = set(info["champions"])
    role = info["role"]

    best_slot = None
    best_delta = -1.0
    best_rep = None
    best_rep_unbuilt = False
    best_rep_already_built = False
    best_sig = False

    _PURE_AD_CORE_ITEMS = frozenset({
        "DA_Deathblade", "DA_InfinityEdge", "DA_LastWhisper", "DA_KrakenSlayer",
        "DA_Bloodthirster", "DA_RunaansHurricane", "DA_SteraksGage", "DA_TitansResolve",
    })
    _PURE_AP_CORE_ITEMS = frozenset({
        "DA_RabadonsDeathcap", "DA_ArchangelsStaff", "DA_JeweledGauntlet",
        "DA_Morellonomicon", "DA_VoidStaff", "DA_NashorsTooth", "DA_HextechGunblade",
        "DA_AdaptiveHelm",
    })

    for sl in slots:
        uid = sl["unit_id"]
        is_primary = sl["role"] in ("主C", "主坦")
        is_carry = sl["role"] in ("主C", "副C")
        is_tank = sl["role"] in ("主坦", "副坦")
        slot_items = set(sl["item_ids"] or ())
        ad_cnt = sum(1 for iid in slot_items if iid in _PURE_AD_CORE_ITEMS)
        ap_cnt = sum(1 for iid in slot_items if iid in _PURE_AP_CORE_ITEMS)
        is_pure_ad_carry = is_carry and ad_cnt >= 1 and ap_cnt == 0
        is_pure_ap_carry = is_carry and ap_cnt >= 1 and ad_cnt == 0
        role_match = (
            role == "flex"
            or (role == "tank" and is_tank)
            or (
                role != "tank"
                and is_carry
                and not (role == "carry_ap" and is_pure_ad_carry)
                and not (role == "carry_ad" and is_pure_ap_carry)
            )
        )
        sig_hit = uid in sig_champs
        matched_reps = [iid for iid in info["replaces"] if iid in sl["item_ids"]]
        # Prefer replacing a core item that has NOT been built yet (and whose team utility isn't already covered).
        unbuilt_rep = next((iid for iid in matched_reps if iid not in held_set), None)
        rep_hit = unbuilt_rep or (matched_reps[0] if matched_reps else None)
        rep_unbuilt = bool(unbuilt_rep)
        # If the already-built item is actually a golden synergy partner (e.g. LightshieldCrest + Gargoyle),
        # wearing both together is a strong combo rather than an overlapping conflict!
        rep_is_synergy_combo = bool(rep_hit and not unbuilt_rep and rep_hit in synergy_partner_ids)
        rep_already_built = bool(matched_reps and not unbuilt_rep and held_set and not rep_is_synergy_combo)

        d = 0.0
        if sig_hit:
            d += 1.35 if is_primary else 0.70
            if rep_unbuilt:
                d += 0.40
            elif rep_hit:
                d += 0.15
        elif role_match and rep_unbuilt:
            d += 0.90 if is_primary else 0.45
        elif role_match and rep_hit:
            d += 0.55 if is_primary else 0.25
        elif role_match and is_primary:
            d += 0.25 if role == "flex" else 0.15
        else:
            d -= 0.45

        if rep_already_built and not sig_hit:
            d -= 0.25

        if best_slot is None or d > best_delta:
            best_slot = sl
            best_delta = d
            best_rep = rep_hit
            best_rep_unbuilt = rep_unbuilt
            best_rep_already_built = rep_already_built
            best_sig = sig_hit

    if best_slot is None:
        return base_out

    if synergy_note and best_delta > 0:
        best_delta += 0.30
    if conflict_penalty > 0 and not (best_sig and artifact_id == "DA_Artifact_BlightingJewel"):
        best_delta -= conflict_penalty

    if not conflict_note and best_rep_already_built:
        rep_nm_b = catalog.name(best_rep) if (best_rep and catalog) else ""
        conflict_note = f"同定位【{rep_nm_b}】已做出，可转给副C/副坦"

    rep_name = catalog.name(best_rep) if best_rep else None
    holder_txt = f"{best_slot['role']} {best_slot['unit_name']}"
    saved_txt = ""
    if best_rep and best_rep_unbuilt:
        rec_parts = recipes.get(best_rep) or []
        if len(rec_parts) == 2 and catalog:
            saved_txt = f"省{catalog.name(rec_parts[0])}+{catalog.name(rec_parts[1])}"
        rep_txt = f"（替未做【{rep_name}】" + (f"，{saved_txt}）" if saved_txt else "）")
    elif rep_name:
        rep_txt = f"（替 {rep_name}）"
    else:
        rep_txt = ""

    if best_sig and best_slot["role"] in ("主C", "主坦"):
        fit_tag, fit_tone = "绝配神器", "gold"
        reason = f"极配 {holder_txt}{rep_txt} · {info['tag']}"
    elif best_delta >= 0.65:
        fit_tag, fit_tone = "适配阵容", "good"
        reason = f"推荐给 {holder_txt}{rep_txt} · {info['tag']}"
    elif best_delta >= 0.15:
        fit_tag, fit_tone = "可用过渡", None
        reason = f"可给 {holder_txt}{rep_txt}"
    else:
        fit_tag, fit_tone = "与阵偏离", "warn"
        reason = f"与当前核心定位不太契合（偏{info['tag']}）"

    advice_parts = []
    if synergy_note:
        advice_parts.append(f"✨ {synergy_note}")
    if conflict_note:
        advice_parts.append(f"⚠️ {conflict_note}")
    advice_line = "  |  ".join(advice_parts) if advice_parts else None

    is_mismatch = best_delta < 0.15 and not (best_sig and best_slot["role"] in ("主C", "主坦"))
    return {
        **base_out,
        "fit_delta": round(best_delta, 2),
        "fit_tag": fit_tag,
        "fit_tone": fit_tone,
        "holder_id": None if is_mismatch else best_slot["unit_id"],
        "holder_name": None if is_mismatch else best_slot["unit_name"],
        "holder_role": None if is_mismatch else best_slot["role"],
        "replaces_id": None if is_mismatch else best_rep,
        "replaces_name": None if is_mismatch else rep_name,
        "synergy_note": synergy_note,
        "conflict_note": conflict_note,
        "advice_line": advice_line,
        "reason": reason,
    }


def _resolve_target_comp_details(catalog, target_comp: str | None, source: str = "metatft") -> dict | None:
    if not target_comp or not catalog:
        return None
    for src in (source, "metatft", "academy"):
        if src not in ("metatft", "academy"):
            continue
        lib = CompLibrary(catalog, src)
        det = lib.details(target_comp)
        if det:
            return det
    return None


def compare_artifact_choices(
    catalog,
    choice_ids: list[str],
    target_comp: str | None = None,
    *,
    source: str = "metatft",
    scan: dict | None = None,
) -> dict:
    """Rank 2-4 Artifact Anvil choices for the live overlay (with held-item synergy & conflict checks)."""
    table = artifact_stats_table(catalog)
    comp_details = _resolve_target_comp_details(catalog, target_comp, source=source)
    held_items = _collect_held_base_items(scan)

    ranked = []
    for slot_idx, aid in enumerate(choice_ids[:5]):
        if not aid:
            ranked.append({
                "slot": slot_idx, "id": "", "name": "未确认", "tier": "?", "avg": 9.0,
                "score": -9.0, "fit_tag": None, "fit_tone": None,
                "summary": "暂未识别该神器选项", "advice_line": None, "reasons": [],
            })
            continue
        ev = recommend_artifact_for_comp(catalog, aid, comp_details, stats_table=table, held_items=held_items)
        meta_score = max(0.0, (4.75 - ev["avg"]) * 3.0) + table.get(aid, {}).get("base_score", 2.0) * 0.4
        total_score = round(meta_score + ev["fit_delta"], 3)
        pivot_comps = [] if comp_details else _best_comps_for_artifact(catalog, aid, table.get(aid, {}), source=source, limit=2)
        if comp_details:
            summary = ev["reason"]
        elif pivot_comps:
            comp_str = " / ".join(c["name"] for c in pivot_comps)
            summary = f"天胡直通：{comp_str}"
        else:
            champ_str = "、".join(catalog.name(u) for u in ev["champions"][:3])
            summary = f"强配：{champ_str}" if champ_str else ev["tag"]
        reasons = [ev["reason"]]
        if ev.get("synergy_note"):
            reasons.append("✨ 装备配合：" + ev["synergy_note"])
        if ev.get("conflict_note"):
            reasons.append("⚠️ 冲突提醒：" + ev["conflict_note"])
        if ev["tip"] and ev["tip"] != ev["reason"]:
            reasons.append("思路：" + ev["tip"])
        ranked.append({
            "slot": slot_idx,
            **ev,
            "score": total_score,
            "summary": summary,
            "pivot_comps": pivot_comps,
            "reasons": reasons,
        })

    ranked.sort(key=lambda r: (-r["score"], r["avg"]))
    best = next((r for r in ranked if r.get("id")), None)
    action = f"优先选「{best['name']}」" if best else "等待识别神器四选一"
    return {
        "armory_kind": "artifact",
        "target_name": comp_details["name"] if comp_details else None,
        "action": action,
        "best": best,
        "choices": ranked,
    }


_JEWELED_LOTUS_AUG_IDS = frozenset({"DA_JeweledLotus_I", "DA_JeweledLotus_II"})
_SPELL_CRIT_ITEMS = frozenset({"DA_JeweledGauntlet", "DA_InfinityEdge"})


def _evaluate_standard_or_radiant_option(
    catalog,
    item_id: str,
    *,
    is_radiant: bool,
    comp_details: dict | None,
    held_items: list[str],
    strict_rules: dict,
    meta_usage: dict[str, int],
    has_lotus: bool = False,
) -> dict:
    """Score one Radiant (5-choice) or Completed Item Anvil (4-choice) option."""
    base_id = base_item_id(item_id)
    name = catalog.name(item_id) if catalog else item_id
    base_name = catalog.name(base_id) if catalog else base_id
    held_set = set(held_items)
    recipes = (catalog.pack.get("recipes") or {}) if catalog else {}

    rad_meta = _RADIANT_TIER_META.get(item_id)
    if is_radiant and rad_meta:
        tier, avg, tip = rad_meta
    else:
        usage = int(meta_usage.get(base_id, 0))
        if usage >= 10:
            tier, avg = "S", 4.15
        elif usage >= 5:
            tier, avg = "A", 4.30
        else:
            tier, avg = "B", 4.45
        tip = f"当前版本热门通用成装（{usage}套主流阵使用）" if usage >= 3 else "偏向特定阵容的功能/补位成装"

    base_score = max(0.0, (4.75 - avg) * 3.0) + ({"S": 1.0, "A": 0.55, "B": 0.2}.get(tier, 0.2))
    fit_delta = 0.0
    fit_tag, fit_tone = None, None
    advice_line = None
    reasons = []

    # Team-utility overlap check (e.g. already have Sunfire/Morello/RedBuff or Evenshroud/LW or Ionic/Void)
    util_info = _team_utility_group_label(base_id)
    util_overlap_nm = None
    if util_info:
        grp, lbl = util_info
        ov = next((h for h in held_items if h in grp), None)
        if ov:
            util_overlap_nm = (catalog.name(ov) if catalog else ov, lbl)

    # Jeweled Lotus I/II already grants team-wide spell crit -> IE / JG overlap heavily and should not be recommended!
    lotus_overlap = bool(has_lotus and base_id in _SPELL_CRIT_ITEMS)

    if lotus_overlap:
        fit_delta = -0.95 if is_radiant else -1.35
        fit_tag, fit_tone = "暴击重叠", "warn"
        summary = f"已有珠光莲花（技能已可暴击），【{base_name}】核心特效重叠，建议改拿纯面板/前排装"
        advice_line = "⚠️ 已选珠光莲花：技能自带暴击，法爆/无尽收益大幅稀释"
    elif comp_details:
        slots = _comp_role_slots(comp_details, catalog)
        best_match = None
        for sl in slots:
            is_primary = sl["role"] in ("主C", "主坦")
            is_carry = sl["role"] == "主C"
            if base_id in sl["item_ids"]:
                already = base_id in held_set
                rank = (4 if (is_primary and not already) else (3 if not already else 1), 1 if is_carry else 0)
                if best_match is None or rank > best_match[0]:
                    best_match = (rank, "exact", sl, base_id, already)
            else:
                for target_iid in sl["item_ids"]:
                    if target_iid in held_set:
                        continue
                    rule = strict_rules.get(target_iid)
                    if rule and (base_id in rule[0] or base_id in rule[1]):
                        is_strict = base_id in rule[0]
                        rank = (2 if (is_primary and is_strict) else 1, 1 if is_carry else 0)
                        if best_match is None or rank > best_match[0]:
                            best_match = (rank, "sub", sl, target_iid, False)

        if best_match:
            _, mkind, sl, target_iid, already = best_match
            holder_txt = f"{sl['role']} {sl['unit_name']}"
            if mkind == "exact" and not already:
                is_primary = sl["role"] in ("主C", "主坦")
                fit_delta = 1.9 if sl["role"] == "主C" else (1.55 if sl["role"] == "主坦" else 0.95)
                fit_tag = ("极配光明" if is_radiant else "核心缺口") if is_primary else "副核补强"
                fit_tone = "gold" if is_primary else "good"
                rec_parts = recipes.get(base_id) or []
                saved = f"（省{catalog.name(rec_parts[0])}+{catalog.name(rec_parts[1])}）" if len(rec_parts) == 2 and catalog else ""
                summary = (
                    f"直补 {holder_txt} 未做神装的光明升级版{saved}"
                    if is_radiant else f"直补 {holder_txt} 未做核心装{saved}"
                )
            elif mkind == "sub":
                t_nm = catalog.name(target_iid) if catalog else target_iid
                fit_delta = 0.95 if sl["role"] in ("主C", "主坦") else 0.55
                fit_tag = "适配光明" if is_radiant else "可用平替"
                fit_tone = "good"
                summary = f"可顶替 {holder_txt} 未做【{t_nm}】" + ("的光明上位" if is_radiant else "（同定位平替）")
            else:
                fit_delta = -0.35 if is_radiant else -0.55
                fit_tag, fit_tone = "已有重复", "warn"
                summary = f"【{base_name}】已做出，重复拿收益下降，仅缺装备时转给副核"
                advice_line = f"⚠️ 已有【{base_name}】，优先拿未做完的核心缺口"
        else:
            fit_delta = -0.25 if not is_radiant else 0.0
            fit_tag = "泛用补强" if (is_radiant and tier == "S") else "非核心装"
            fit_tone = "good" if (is_radiant and tier == "S") else "warn"
            summary = f"非当前阵容核心装 · {tip}" if is_radiant else f"非目标核心装（{tip}）"

        if util_overlap_nm and fit_tone != "warn":
            ov_nm, ov_lbl = util_overlap_nm
            fit_delta -= 0.65
            fit_tag, fit_tone = "功能重复", "warn"
            advice_line = f"⚠️ 已有【{ov_nm}】提供{ov_lbl}，避免重复拿同功能装"
    else:
        summary = tip
        if util_overlap_nm:
            ov_nm, ov_lbl = util_overlap_nm
            fit_delta -= 0.45
            fit_tag, fit_tone = "功能重复", "warn"
            advice_line = f"⚠️ 已有【{ov_nm}】提供{ov_lbl}，功能重叠"
        elif is_radiant and tier == "S":
            fit_tag, fit_tone = "T0光明", "gold"

    reasons.append(summary)
    if advice_line:
        reasons.append(advice_line)
    if tip and tip not in summary:
        reasons.append("定位：" + tip)

    return {
        "id": item_id,
        "name": name,
        "tier": tier,
        "avg": avg,
        "score": round(base_score + fit_delta, 3),
        "fit_delta": round(fit_delta, 2),
        "fit_tag": fit_tag,
        "fit_tone": fit_tone,
        "summary": summary,
        "advice_line": advice_line,
        "reasons": reasons,
    }


def _evaluate_component_anvil(
    catalog,
    choice_ids: list[str],
    comp_details: dict | None,
    scan: dict | None,
    *,
    owned_augments: list[str] | None = None,
) -> list[dict]:
    """Rank Component Anvil 4-choice options using bench pairing & locked-comp deficits."""
    from collections import Counter
    from .overlay_model import craftable_and_carousel

    recipes = (catalog.pack.get("recipes") or {}) if catalog else {}
    bench_parts = Counter((scan or {}).get("inventory_components") or {})
    # Compute comp-specific missing items & role priority if locked
    missing_by_role: list[tuple[str, str, str, list[str]]] = []
    part_deficit = Counter()
    if comp_details and catalog:
        hints = craftable_and_carousel(scan or {}, comp_details, catalog, owned_augments=owned_augments)
        for m in (hints.get("missing_items") or ()):
            iid = m.get("id")
            rec = recipes.get(iid) or []
            if len(rec) == 2:
                missing_by_role.append((iid, m.get("name") or catalog.name(iid), m.get("role") or "核心", list(rec)))
                part_deficit.update(rec)
    part_deficit = part_deficit - bench_parts

    _UNIV_PART_RANK = {
        "DA_Component_RecurveBow": (1.0, "攻速/破甲/羊刀通用核心散件"),
        "DA_Component_BFSword": (0.95, "物理输出与青龙刀通用核心散件"),
        "DA_Component_NeedlesslyLargeRod": (0.92, "法强爆发与羊刀/鬼书通用散件"),
        "DA_Component_TearOfTheGoddess": (0.90, "法系启动装（青龙刀/蓝霸符/虚空）关键散件"),
        "DA_Component_ChainVest": (0.88, "石像鬼/日炎/泰坦前排核心散件"),
        "DA_Component_GiantsBelt": (0.86, "狂徒/日炎/血手前排通用散件"),
        "DA_Component_NegatronCloak": (0.82, "石像鬼/饮血/离子/薄暮百搭散件"),
        "DA_Component_SparringGloves": (0.84, "无尽/法爆/正义双爆通用散件"),
        "DA_Component_Spatula": (1.10, "金铲铲：可合成高阶转职纹章"),
        "DA_Component_FryingPan": (1.10, "金锅锅：可合成高阶职业纹章"),
    }

    ranked = []
    for slot_idx, cid in enumerate(choice_ids[:5]):
        if not cid:
            continue
        nm = catalog.name(cid) if catalog else cid
        base_u, univ_tip = _UNIV_PART_RANK.get(cid, (0.70, "基础散件"))
        score = base_u
        fit_tag, fit_tone = None, None
        advice_line = None
        summary = univ_tip

        if comp_details:
            # Check if picking this component IMMEDIATELY crafts an unbuilt core item with an existing bench part!
            instant_hit = None
            for iid, inm, role, rec in missing_by_role:
                if cid not in rec:
                    continue
                other = rec[1] if rec[0] == cid else rec[0]
                if bench_parts.get(other, 0) > 0:
                    prio = 3 if role == "主C" else (2 if role == "主坦" else 1)
                    if instant_hit is None or prio > instant_hit[0]:
                        instant_hit = (prio, iid, inm, role, other)
            if instant_hit:
                prio, _, inm, role, other = instant_hit
                other_nm = catalog.name(other) if catalog else other
                score += 2.6 if role == "主C" else (2.1 if role == "主坦" else 1.4)
                fit_tag, fit_tone = "立合成装", "gold"
                summary = f"与备战【{other_nm}】立合 {role} 核心【{inm}】！"
                advice_line = f"✨ 拿到直接合成【{inm}】，战力立刻提升"
            elif part_deficit.get(cid, 0) > 0:
                need_cnt = int(part_deficit[cid])
                want_items = [inm for _, inm, _, rec in missing_by_role if cid in rec][:2]
                is_carry_need = any(role == "主C" and cid in rec for _, _, role, rec in missing_by_role)
                score += (1.5 if is_carry_need else 1.1) + min(0.4, need_cnt * 0.15)
                fit_tag, fit_tone = "核心缺件", "good"
                summary = f"当前缺 {need_cnt} 个（合 {' / '.join(want_items)}）"
            else:
                score -= 0.4
                fit_tag, fit_tone = "暂不缺件", "warn"
                summary = f"目标核心暂不缺此散件 · {univ_tip}"
        else:
            # Unlocked: still show immediate versatile crafts with bench parts!
            pair_craft = None
            for iid, rec in recipes.items():
                if len(rec) == 2 and cid in rec and "Emblem" not in iid and "Tactician" not in iid:
                    other = rec[1] if rec[0] == cid else rec[0]
                    if bench_parts.get(other, 0) > 0:
                        pair_craft = (catalog.name(other), catalog.name(iid))
                        break
            if pair_craft:
                score += 0.65
                fit_tag, fit_tone = "立合过渡", "good"
                summary = f"可与备战【{pair_craft[0]}】立合【{pair_craft[1]}】"

        tier = "S" if score >= 2.5 else ("A" if score >= 1.5 else "B")
        ranked.append({
            "slot": slot_idx,
            "id": cid,
            "name": nm,
            "tier": tier,
            "avg": 4.2,
            "score": round(score, 3),
            "fit_tag": fit_tag,
            "fit_tone": fit_tone,
            "summary": summary,
            "advice_line": advice_line,
            "reasons": [summary] + ([advice_line] if advice_line else []),
        })
    ranked.sort(key=lambda r: (-r["score"], r["slot"]))
    return ranked


def compare_armory_choices(
    catalog,
    armory_kind: str,
    choice_ids: list[str],
    target_comp: str | None = None,
    *,
    source: str = "metatft",
    scan: dict | None = None,
    owned_augments: list[str] | None = None,
) -> dict:
    """Unified recommender for all 4 armory modals: artifact, radiant, completed, component."""
    kind = str(armory_kind or "artifact")
    if kind == "artifact":
        return compare_artifact_choices(catalog, choice_ids, target_comp, source=source, scan=scan)

    comp_details = _resolve_target_comp_details(catalog, target_comp, source=source)
    held_items = _collect_held_base_items(scan)
    aug_pool = list(owned_augments or ()) + list((scan or {}).get("owned_augments") or ())
    has_lotus = any(str(a) in _JEWELED_LOTUS_AUG_IDS for a in aug_pool if a)

    if kind == "component":
        ranked = _evaluate_component_anvil(catalog, choice_ids, comp_details, scan, owned_augments=aug_pool)
        best = ranked[0] if ranked else None
        return {
            "armory_kind": "component",
            "target_name": comp_details["name"] if comp_details else None,
            "action": f"优先拿「{best['name']}」" if best else "等待识别散件锻造器",
            "best": best,
            "choices": ranked,
        }

    # Radiant (5-choice) or Completed Item Anvil (4-choice)
    from .overlay_model import _STRICT_SLOT_RULES
    meta_usage: dict[str, int] = {}
    if catalog:
        for c in (catalog.pack.get("comps") or ()):
            for b in (c.get("builds") or ()):
                for iid in (b.get("items") or ()):
                    bi = base_item_id(iid)
                    meta_usage[bi] = meta_usage.get(bi, 0) + 1

    is_rad = (kind == "radiant")
    ranked = []
    for slot_idx, iid in enumerate(choice_ids[:5]):
        if not iid:
            continue
        row = _evaluate_standard_or_radiant_option(
            catalog, iid,
            is_radiant=is_rad,
            comp_details=comp_details,
            held_items=held_items,
            strict_rules=_STRICT_SLOT_RULES,
            meta_usage=meta_usage,
            has_lotus=has_lotus,
        )
        row["slot"] = slot_idx
        ranked.append(row)
    ranked.sort(key=lambda r: (-r["score"], r["avg"], r["slot"]))
    best = ranked[0] if ranked else None
    lbl = "光明装" if is_rad else "成装"
    return {
        "armory_kind": kind,
        "target_name": comp_details["name"] if comp_details else None,
        "action": f"优先选「{best['name']}」" if best else f"等待识别{lbl}选项",
        "best": best,
        "choices": ranked,
    }


def best_artifacts_for_comp(catalog, comp_details: dict, *, limit: int = 6) -> list[dict]:
    """Return the highest-value artifacts for a given comp (for the S19 Tools Artifact Lookup)."""
    if not catalog or not comp_details:
        return []
    table = artifact_stats_table(catalog)
    scored = []
    for aid, info in table.items():
        ev = recommend_artifact_for_comp(catalog, aid, comp_details, stats_table=table)
        if ev["fit_delta"] >= 0.45:
            meta_score = max(0.0, (4.75 - info["avg"]) * 2.5)
            scored.append({**ev, "total_score": round(ev["fit_delta"] * 1.4 + meta_score, 3)})
    scored.sort(key=lambda r: (-r["total_score"], r["avg"]))
    return scored[:limit]


def artifact_comp_bonus(catalog, held_artifacts: list[str], comp_details: dict, *, stats_table: dict | None = None) -> tuple[float, list[str]]:
    """Compute board-direction fit bonus & concise reasons for held artifacts."""
    if not held_artifacts or not comp_details:
        return 0.0, []
    table = stats_table if stats_table is not None else artifact_stats_table(catalog)
    total_bonus = 0.0
    reasons = []
    for aid in dict.fromkeys(held_artifacts):
        if not is_artifact_item(aid):
            continue
        ev = recommend_artifact_for_comp(catalog, aid, comp_details, stats_table=table)
        if ev["fit_tone"] == "gold":
            total_bonus += 0.16
            reasons.append(f"已持有绝配神器【{ev['name']}】· {ev['reason']}")
        elif ev["fit_tone"] == "good":
            total_bonus += 0.09
            reasons.append(f"已持有适配神器【{ev['name']}】· {ev['reason']}")
    return min(0.24, round(total_bonus, 3)), reasons[:2]
