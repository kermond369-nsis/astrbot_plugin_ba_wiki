"""蔚蓝档案多维数据查询模块（B/C/D 组纯业务逻辑）。

覆盖 10 项结构化查询（均返回含 ``ok`` 与 ``attribution`` 的 dict）：

B 组（角色养成 & 羁绊）：
    1. ``student_profile(data_dir, keyword)``        完整角色档案
    2. ``student_gifts(data_dir, keyword)``          喜爱礼物分档（SchaleDB + kivo 校验）
    3. ``student_materials(data_dir, keyword)``      技能/能力解放/爱用品/装备设计图与信用点汇总
    4. ``student_farm_stages(data_dir, keyword)``    困难本神名文字刷取关卡与获取途径
    5. ``student_summons(data_dir, keyword, ...)``   召唤物/载具/掩体面板与技能
    6. ``upcoming_birthdays(data_dir, days=14)``     近期生日学生列表

C 组（Boss 机制 & 活动/卡池日程）：
    7. ``query_boss(data_dir, keyword)``             总力战/制约解除/综合战术测试/联合作战 Boss
    8. ``current_schedule(data_dir, server, ...)``   日服/国际服/国服/B服当期与预告日程

D 组（图鉴筛选 & 双角色面板对比）：
    9. ``filter_students(data_dir, ...)``            多维条件毫秒级图鉴筛选
   10. ``compare_students(data_dir, a, b, ...)``     双角色局外/局内面板并排对比
"""

from __future__ import annotations

import datetime
import difflib
import re
import time
from collections import defaultdict

from .. import directory, skills
from . import kivo as kivo_src
from . import schaledb
from . import stats as stats_src

SCHALE_ATTR = "数据来源：SchaleDB https://schaledb.com"
SCHALE_KIVO_ATTR = "数据来源：SchaleDB https://schaledb.com / kivo.wiki"
ARONA_ATTR = "数据来源：什亭之匣 https://arona.icu"

# ------------------------------------------------------------------ 常量映射
# SchaleDB skill upgrade credit costs (verified against SchaleDB/js/common.js)
SKILL_EX_CREDITS = (80_000, 500_000, 3_000_000, 10_000_000)
SKILL_NORMAL_CREDITS = (
    5_000, 7_500, 60_000, 90_000, 300_000,
    450_000, 1_500_000, 2_400_000, 4_000_000,
)
GEAR_UPGRADE_CREDITS = 500_000
SECRET_TECH_NOTE_ID = 9999
# Lv 1 -> 90 累计所需经验（官方 CharacterLevelExcel 累加值）与信用点倍率（7 信用点 / 1 EXP）
LEVEL_1_TO_90_EXP = 1_249_185
LEVEL_EXP_CREDIT_RATE = 7
EXP_REPORT_IDS = (13, 12, 11, 10)  # 最高级(10000) / 高级(2000) / 中级(500) / 初级(50)
POTENTIAL_WORKBOOK_IDS = (
    ("MaxHP", 2000),
    ("AttackPower", 2001),
    ("HealPower", 2002),
)

EQUIP_CATEGORY_CN = {
    "Hat": "帽子",
    "Gloves": "手套",
    "Shoes": "鞋子",
    "Bag": "包",
    "Badge": "徽章",
    "Hairpin": "发夹",
    "Charm": "护身符",
    "Watch": "手表",
    "Necklace": "项链",
}

IS_LIMITED_LABEL = {
    0: "常规招募",
    1: "限定招募",
    2: "活动奖励",
    3: "周年纪念招募",
    4: "档案招募",
}

RAID_DIFFICULTY_NAMES = (
    "Normal", "Hard", "Very Hard", "Hardcore",
    "Extreme", "Insane", "Torment", "Lunatic",
)

TERRAIN_RANK_ORDER = {"D": 0, "C": 1, "B": 2, "A": 3, "S": 4, "SS": 5}

SUMMON_TYPE_CN = {
    "Vehicle": "战术载具",
    "Summoned": "召唤物",
    "Obstacle": "掩体",
}

RAID_CATEGORY_CN = {
    "Raid": "总力战",
    "MultiFloorRaid": "制约解除决战",
    "TimeAttack": "综合战术测试",
    "WorldRaid": "联合作战",
}

# 玩家常用 Boss 别名（中/英/日）-> PathName 或 Id 标识
BOSS_ALIASES: dict[str, list[str]] = {
    "binah": ["大蛇", "比纳", "比娜", "蛇", "ビナー", "binah"],
    "chesed": ["球", "凯赛德", "切赛德", "大球", "ケセド", "chesed"],
    "shirokuro": ["黑白", "白黑", "白与黑", "白和黑", "シロクロ", "シロ＆クロ", "shirokuro", "shiro", "kuro"],
    "hieronymus": ["主教", "希罗尼穆斯", "希罗", "圣徒", "ヒエロニムス", "hieronymus", "hiero"],
    "kaiten": ["回转", "凯坦", "回转人", "回转fx", "凯坦fx", "カイテン", "カイテンジャー", "kaiten", "kaitenfx"],
    "perorodzilla": ["鸡", "大鸡", "佩洛洛", "佩洛洛斯拉", "佩洛洛吉拉", "鸡斯拉", "ペロロジラ", "peroro", "perorodzilla"],
    "hod": ["霍德", "柱子", "ホド", "hod"],
    "goz": ["猫", "魔术师", "戈兹", "哥兹", "ゴズ", "goz"],
    "gregorius": ["教皇", "格里高利", "圣歌队", "额我略", "格雷戈里", "グレゴリオ", "gregorius", "greg"],
    "hovercraft": ["气垫船", "若藻船", "灾厄之狐", "狐狸", "船", "ホバークラフト", "hovercraft", "wakamoboat"],
    "kurokage": ["黑影", "黑猫", "大黑猫", "百鬼猫", "猫鬼", "クロカゲ", "kurokage"],
    "geburah": ["格武拉", "盖布拉", "ゲブラ", "geburah"],
    "yesod": ["耶索德", "イエソド", "イェソド", "yesod"],
    "drumbarka": ["油桶蟹", "油桶", "螃蟹", "ドラムバルカ", "drumbarka"],
    "nightmare": ["噩梦快车", "快车", "列车", "ナイトメア", "nightmare"],
    "set_specialarmor": ["赛特", "赛特的愤怒", "赛特之怒", "蓝赛特", "特殊赛特", "セト", "セトの憤怒", "set"],
    "set_lightarmor": ["红赛特", "轻甲赛特", "赛特轻甲"],
    "chokmah_specialarmor": ["霍克玛", "蓝霍克玛", "特殊霍克玛", "コクマ", "chokmah"],
    "chokmah_heavyarmor": ["黄霍克玛", "重甲霍克玛", "霍克玛重甲"],
    "tiphareth_elasticarmor": ["蒂法雷特", "紫蒂法雷特", "弹性蒂法雷特", "ティファレト", "tiphareth"],
    "tiphareth_heavyarmor": ["黄蒂法雷特", "重甲蒂法雷特", "蒂法雷特重甲"],
}

# 筛选同义词映射（归一化后匹配）
_BULLET_SYNONYMS = {
    "explosion": "Explosion", "爆炸": "Explosion", "红": "Explosion", "爆发": "Explosion",
    "pierce": "Pierce", "piercing": "Pierce", "贯通": "Pierce", "贯穿": "Pierce", "黄": "Pierce",
    "mystic": "Mystic", "神秘": "Mystic", "蓝": "Mystic",
    "sonic": "Sonic", "振动": "Sonic", "震动": "Sonic", "紫": "Sonic",
    "normal": "Normal", "常规": "Normal", "普通": "Normal",
}

_ARMOR_SYNONYMS = {
    "lightarmor": "LightArmor", "light": "LightArmor", "轻甲": "LightArmor",
    "轻型": "LightArmor", "轻型护甲": "LightArmor", "轻装": "LightArmor", "红甲": "LightArmor",
    "heavyarmor": "HeavyArmor", "heavy": "HeavyArmor", "重甲": "HeavyArmor",
    "重型": "HeavyArmor", "重型装甲": "HeavyArmor", "重装": "HeavyArmor", "黄甲": "HeavyArmor",
    "unarmed": "Unarmed", "special": "Unarmed", "specialarmor": "Unarmed",
    "特甲": "Unarmed", "特殊": "Unarmed", "特殊装甲": "Unarmed", "蓝甲": "Unarmed",
    "elasticarmor": "ElasticArmor", "elastic": "ElasticArmor", "弹甲": "ElasticArmor",
    "弹性": "ElasticArmor", "弹性装甲": "ElasticArmor", "紫甲": "ElasticArmor",
    "compositearmor": "CompositeArmor", "composite": "CompositeArmor", "复合": "CompositeArmor", "复合装甲": "CompositeArmor",
}

_ROLE_SYNONYMS = {
    "damagedealer": "DamageDealer", "dps": "DamageDealer", "striker": "DamageDealer",
    "输出": "DamageDealer", "打手": "DamageDealer", "主c": "DamageDealer", "火力": "DamageDealer",
    "tanker": "Tanker", "tank": "Tanker", "t": "Tanker", "坦克": "Tanker", "肉盾": "Tanker", "前排t": "Tanker",
    "healer": "Healer", "heal": "Healer", "治疗": "Healer", "奶": "Healer", "奶妈": "Healer", "回复": "Healer",
    "supporter": "Supporter", "support": "Supporter", "辅助": "Supporter", "拐": "Supporter", "支援": "Supporter",
    "vehicle": "Vehicle", "tacticalsupport": "Vehicle", "ts": "Vehicle",
    "战术支援": "Vehicle", "载具": "Vehicle", "召唤": "Vehicle",
}

_SQUAD_SYNONYMS = {
    "main": "Main", "striker": "Main", "前锋": "Main", "前排": "Main", "突击": "Main",
    "support": "Support", "special": "Support", "后援": "Support", "后排": "Support", "支援": "Support",
}

_SCHOOL_SYNONYMS = {
    "abydos": "Abydos", "阿拜多斯": "Abydos", "阿拜": "Abydos", "阿拜多斯高级中学": "Abydos",
    "arius": "Arius", "阿里乌斯": "Arius", "阿里乌斯分校": "Arius",
    "gehenna": "Gehenna", "格黑娜": "Gehenna", "格黑娜学园": "Gehenna", "格黑纳": "Gehenna",
    "hyakkiyako": "Hyakkiyako", "百鬼夜行": "Hyakkiyako", "百鬼": "Hyakkiyako", "百鬼夜行联合学院": "Hyakkiyako",
    "millennium": "Millennium", "千年": "Millennium", "千年科技学院": "Millennium", "千禧年": "Millennium",
    "redwinter": "RedWinter", "红冬": "RedWinter", "红冬联邦学院": "RedWinter",
    "shanhaijing": "Shanhaijing", "山海经": "Shanhaijing", "山海经高级中学": "Shanhaijing",
    "srt": "SRT", "srt特种学院": "SRT",
    "trinity": "Trinity", "三一": "Trinity", "圣三一": "Trinity", "三一综合学院": "Trinity", "圣三一综合学园": "Trinity",
    "valkyrie": "Valkyrie", "瓦尔基里": "Valkyrie", "女武神": "Valkyrie", "瓦尔基里警察学校": "Valkyrie",
    "highlander": "Highlander", "高原众": "Highlander", "高原": "Highlander", "海兰德": "Highlander", "铁道": "Highlander",
    "wildhunt": "WildHunt", "狂猎": "WildHunt", "狂猎艺术学院": "WildHunt",
    "tokiwadai": "Tokiwadai", "常盘台": "Tokiwadai", "常盘台中学": "Tokiwadai",
    "sakugawa": "Sakugawa", "栅川": "Sakugawa", "栅川中学": "Sakugawa",
    "odyssey": "Odyssey", "奥德赛": "Odyssey",
    "etc": "ETC", "other": "ETC", "其他": "ETC", "联动": "ETC",
}

_TERRAIN_SYNONYMS = {
    "street": "Street", "urban": "Street", "市区": "Street", "街区": "Street", "市街": "Street", "城镇": "Street",
    "outdoor": "Outdoor", "outdoors": "Outdoor", "field": "Outdoor", "室外": "Outdoor", "野外": "Outdoor", "户外": "Outdoor",
    "indoor": "Indoor", "indoors": "Indoor", "室内": "Indoor", "屋内": "Indoor",
}

_WEAPON_SYNONYMS = {
    "sr": "SR", "狙击": "SR", "狙击枪": "SR", "狙": "SR",
    "ar": "AR", "步枪": "AR", "突击步枪": "AR",
    "sg": "SG", "霰弹": "SG", "霰弹枪": "SG", "喷子": "SG",
    "smg": "SMG", "冲锋": "SMG", "冲锋枪": "SMG",
    "hg": "HG", "手枪": "HG",
    "mg": "MG", "机枪": "MG",
    "rl": "RL", "火箭筒": "RL", "火箭": "RL",
    "gl": "GL", "榴弹": "GL", "榴弹炮": "GL", "榴弹发射器": "GL",
    "mt": "MT", "迫击炮": "MT",
    "rg": "RG", "轨道炮": "RG", "电磁炮": "RG",
    "ft": "FT", "喷火器": "FT", "火焰喷射器": "FT",
}

_LIMITED_SYNONYMS = {
    "0": "0", "常驻": "0", "常规": "0", "常规招募": "0", "普池": "0", "非限定": "non_limited",
    "1": "1", "限定": "1", "限定招募": "1",
    "2": "2", "活动": "2", "活动奖励": "2", "活动赠送": "2", "赠送": "2", "白嫖": "2",
    "3": "3", "庆典": "3", "fes": "3", "周年": "3", "周年纪念": "3", "周年纪念招募": "3",
    "4": "4", "档案": "4", "档案招募": "4",
    "all_limited": "any_limited", "所有限定": "any_limited", "全部限定": "any_limited",
}

_UTC8 = datetime.timezone(datetime.timedelta(hours=8))
_NICK_SPLIT_RE = re.compile(r"[，,、/／；;]")
_TAG_NAMED_RE = re.compile(r"<([bdcs]):([^=>]+)=['\"]([^'\"]+)['\"]>")
_TAG_KEY_RE = re.compile(r"<([bdcs]):([^>]+)>")
_PARAM_RE = re.compile(r"<\?(\d+)>")
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")


# ------------------------------------------------------------------ 内部工具
def _resolve_student(data_dir: str, keyword: str) -> tuple[dict | None, dict | None]:
    """统一解析学生：成功返回 (ctx, None)，失败返回 (None, error_dict)。"""
    bundle = directory.load_all(data_dir)
    students = bundle["students"]
    names = bundle["names"]
    r = directory.resolve(data_dir, keyword)
    if not r.get("ok"):
        kind = r.get("kind") or "typo"
        reason = (
            "没查到该学生：形态词或叫法不认识"
            if kind == "variant"
            else "没有查询到此学生，建议检查拼写"
        )
        return None, {
            "ok": False,
            "kind": kind,
            "reason": reason,
            "suggest": r.get("suggest") or [],
        }

    top = r["matches"][0]
    sid = str(top["id"])
    student = students.get(sid) or next(
        (s for s in students.values() if str(s.get("Id")) == sid),
        None,
    )
    if not student:
        return None, {
            "ok": False,
            "kind": "typo",
            "reason": f"学生记录缺失：{sid}",
            "suggest": [],
        }

    kivo_map = bundle.get("kivo") or {}
    kivo_entry = kivo_map.get(sid) or {}
    return {
        "sid": sid,
        "id_int": int(student.get("Id") or sid),
        "student": student,
        "students": students,
        "names": names,
        "by_lang": names.get(sid) or {},
        "display": directory.display_name(data_dir, sid),
        "kivo": kivo_entry,
        "bundle": bundle,
        "top": top,
    }, None


def _safe_load(fn, data_dir: str, default):
    """安全调用 schaledb 辅助表，避免单表缺失拖垮主查询。"""
    try:
        res = fn(data_dir)
        return res if res is not None else default
    except Exception:  # noqa: BLE001
        return default


def _lookup_int_or_str(table: dict, key) -> dict | None:
    if not isinstance(table, dict) or key is None:
        return None
    if key in table:
        return table[key]
    try:
        ik = int(key)
        if ik in table:
            return table[ik]
    except (TypeError, ValueError):
        pass
    sk = str(key)
    return table.get(sk)


def _clean_rich_text(
    text: str,
    loc: dict | None = None,
    params=None,
    param_idx: int | None = None,
) -> str:
    """清理 SchaleDB 技能/Boss 描述里的自定义标签与 HTML，并可选代入参数。"""
    if not text:
        return ""
    t = str(text)
    buff_names = (loc or {}).get("BuffName") or {}
    prefix_map = {"b": "Buff_", "d": "Debuff_", "c": "CC_", "s": "Special_"}

    if params:
        def _sub_param(m: re.Match) -> str:
            idx = int(m.group(1)) - 1
            # 兼容两种结构：[['578%', ...], ...] 或 ['25,000', '100,000', ...]
            if isinstance(params, list) and params:
                if isinstance(params[0], list):
                    if 0 <= idx < len(params):
                        row = params[idx]
                        if row:
                            if param_idx is not None:
                                return str(row[max(0, min(param_idx, len(row) - 1))])
                            return str(row[-1]) if row[0] == row[-1] else f"{row[0]}~{row[-1]}"
                else:
                    if param_idx is not None:
                        return str(params[max(0, min(param_idx, len(params) - 1))])
                    if len(params) == 1:
                        return str(params[0])
                    return f"{params[0]}~{params[-1]}"
            return "?"
        t = _PARAM_RE.sub(_sub_param, t)
    else:
        t = _PARAM_RE.sub("?", t)

    # 1) <b:ATK='攻击力增加'> -> 攻击力增加
    t = _TAG_NAMED_RE.sub(lambda m: m.group(3), t)

    # 2) <b:ATK> / <d:Dodge> / <c:Stunned> -> 优先查 localization.BuffName
    def _sub_tag(m: re.Match) -> str:
        kind = m.group(1).lower()
        key = m.group(2).strip()
        cand_keys = [prefix_map.get(kind, "Buff_") + key, "Buff_" + key, "Debuff_" + key, "CC_" + key, "Special_" + key]
        for ck in cand_keys:
            if ck in buff_names:
                return str(buff_names[ck])
        return skills.STAT_LABELS.get(key.upper(), key)

    t = _TAG_KEY_RE.sub(_sub_tag, t)
    t = _HTML_TAG_RE.sub("", t)
    t = (
        t.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&#37;", "%")
    )
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in t.splitlines()]
    # 合并连续空行
    out_lines: list[str] = []
    for ln in lines:
        if ln or (out_lines and out_lines[-1] != ""):
            out_lines.append(ln)
    return "\n".join(out_lines).strip()


def _released_flags(arr) -> dict[str, bool]:
    flags = list(arr) if isinstance(arr, (list, tuple)) else []
    return {
        "jp": bool(flags[0]) if len(flags) > 0 else False,
        "global": bool(flags[1]) if len(flags) > 1 else False,
        "cn": bool(flags[2]) if len(flags) > 2 else False,
    }


def _limited_map(student: dict, loc: dict | None = None) -> tuple[dict[str, str], str]:
    raw = student.get("IsLimited")
    loc_filter = (loc or {}).get("IsLimitedFilter") or {}

    def _label(v) -> str:
        if v is None:
            return "未知"
        iv = int(v)
        return str(loc_filter.get(str(iv)) or IS_LIMITED_LABEL.get(iv, str(iv)))

    if isinstance(raw, (list, tuple)):
        vals = [raw[i] if i < len(raw) else raw[-1] for i in range(3)] if raw else [0, 0, 0]
        by_srv = {"jp": _label(vals[0]), "global": _label(vals[1]), "cn": _label(vals[2])}
        released = _released_flags(student.get("IsReleased"))
        primary = by_srv["cn"] if released["cn"] else by_srv["jp"]
        return by_srv, primary
    lbl = _label(raw if raw is not None else 0)
    return {"jp": lbl, "global": lbl, "cn": lbl}, lbl


def _aliases_dict(by_lang: dict, kivo_entry: dict) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for lang, name in (by_lang or {}).items():
        if not name:
            continue
        label = "通用中文" if lang == schaledb.PRIMARY_LANG else schaledb.LANG_CN.get(lang, lang)
        aliases[label] = name
    cn = (kivo_entry or {}).get("cn") or ""
    if cn and cn != aliases.get("通用中文"):
        aliases["国服"] = cn
    return aliases


def _weapon_stats_at(weapon: dict, level: int) -> dict[str, int]:
    if not weapon or level <= 0:
        return {"AttackPower": 0, "MaxHP": 0, "HealPower": 0}
    scale = (level - 1) / 99.0
    if weapon.get("StatLevelUpType") == "Standard":
        scale = round(scale, 4)
    out: dict[str, int] = {}
    for stat in ("AttackPower", "MaxHP", "HealPower"):
        first = weapon.get(stat + "1") or 0
        last = weapon.get(stat + "100") or 0
        out[stat] = stats_src._js_round(first + (last - first) * scale)
    return out


def _fmt_ts(ts: int | float | None) -> str:
    if not ts:
        return ""
    dt = datetime.datetime.fromtimestamp(float(ts), tz=_UTC8)
    return dt.strftime("%Y-%m-%d %H:%M")


def _period_status_ts(start: int | float | None, end: int | float | None, now: float) -> str:
    if start and now < float(start):
        return "即将开始"
    if end and now > float(end):
        return "已结束"
    if start or end:
        return "进行中"
    return "未知"


def _period_status_str(start_s: str, end_s: str, now_s: str) -> str:
    if start_s and now_s < start_s:
        return "即将开始"
    if end_s and now_s > end_s:
        return "已结束"
    if start_s or end_s:
        return "进行中"
    return "未知"


def _parse_levels(text: str, size: int, lo: int, hi: int) -> list[int] | None:
    if not text:
        return None
    parts = [p for p in str(text).replace("-", "/").split("/") if p.strip() != ""]
    try:
        nums = [max(lo, min(int(p), hi)) for p in parts]
    except ValueError:
        return None
    if not nums:
        return None
    if len(nums) == 1:
        return nums * size
    return (nums + [nums[-1]] * size)[:size]


def _item_meta(items_table: dict, item_id: int, amount: int) -> dict:
    it = _lookup_int_or_str(items_table, item_id) or {}
    return {
        "id": int(item_id),
        "name": str(it.get("Name") or f"道具#{item_id}"),
        "icon": str(it.get("Icon") or ""),
        "rarity": str(it.get("Rarity") or ""),
        "category": str(it.get("SubCategory") or it.get("Category") or "Material"),
        "amount": int(amount),
    }


def _norm_key(text: str) -> str:
    return directory.normalize(text or "")


def _format_duration_seconds(secs: int) -> str:
    secs = max(0, int(secs or 0))
    m, s = divmod(secs, 60)
    return f"{m}分{s:02d}秒" if m else f"{s}秒"


# ================================================================== B 组
# ------------------------------------------------------------------ 1. 角色档案
def student_profile(data_dir: str, keyword: str) -> dict:
    """查询角色完整档案：多语言名/学院社团/战斗定位/个人资料/实装日期/L2D/家具/专武/爱用品/好感奖励。"""
    ctx, err = _resolve_student(data_dir, keyword)
    if err:
        return err

    sid = ctx["sid"]
    student = ctx["student"]
    students_map = ctx["students"]
    kivo_entry = ctx["kivo"]
    loc = _safe_load(schaledb.localization, data_dir, {})
    furn_table = _safe_load(schaledb.furniture, data_dir, {})

    released = _released_flags(student.get("IsReleased"))
    limited_by_srv, rarity_type = _limited_map(student, loc)

    family_name = (
        (kivo_entry.get("family_cn") if released["cn"] else "")
        or student.get("FamilyName")
        or kivo_entry.get("family_zh")
        or ""
    ).strip()
    personal_name = (
        (kivo_entry.get("cn") if released["cn"] else "")
        or student.get("PersonalName")
        or kivo_entry.get("zh")
        or student.get("Name")
        or ""
    ).strip()
    full_name = f"{family_name}{personal_name}" if family_name and personal_name else (personal_name or ctx["display"])

    nicknames = [
        n.strip()
        for n in _NICK_SPLIT_RE.split(kivo_entry.get("nick") or "")
        if n.strip()
    ]

    school_key = str(student.get("School") or "")
    school_cn = (loc.get("School") or {}).get(school_key) or stats_src.SCHOOL_LABEL.get(school_key, school_key or "-")
    school_long = (loc.get("SchoolLong") or {}).get(school_key) or school_cn

    club_key = str(student.get("Club") or "")
    club_cn = (loc.get("Club") or {}).get(club_key) or (club_key if club_key and club_key != "EmptyClub" else "无")

    school_year = str(student.get("SchoolYear") or kivo_entry.get("grade") or "-").strip() or "-"

    lbl_base = stats_src.labels(student, ue_tier=0)
    lbl_ue3 = stats_src.labels(student, ue_tier=3)
    equip_cats = list(student.get("Equipment") or [])[:3]
    equip_cn = [EQUIP_CATEGORY_CN.get(c, c) for c in equip_cats]

    # 个人资料（融合 SchaleDB + kivo）
    birthday = str(student.get("Birthday") or "").strip()
    birthday_md = str(student.get("BirthDay") or "").strip()
    if (not birthday or birthday == "-") and kivo_entry.get("birthday"):
        kv_bd = str(kivo_entry["birthday"]).strip()
        m_bd = re.match(r"^(\d{1,2})[-/](\d{1,2})$", kv_bd)
        if m_bd:
            birthday = f"{int(m_bd.group(1))}月{int(m_bd.group(2))}日"
            birthday_md = f"{int(m_bd.group(1))}/{int(m_bd.group(2))}"
        else:
            birthday = kv_bd

    age = str(student.get("CharacterAge") or "").strip()
    if (not age or age == "-") and kivo_entry.get("age"):
        age = f"{kivo_entry['age']}岁" if str(kivo_entry["age"]).isdigit() else str(kivo_entry["age"])
    height = str(student.get("CharHeightMetric") or "").strip()
    if (not height or height == "-") and kivo_entry.get("height"):
        height = f"{kivo_entry['height']}cm" if str(kivo_entry["height"]).isdigit() else str(kivo_entry["height"])

    cv_jp = str(student.get("CharacterVoice") or kivo_entry.get("character_voice") or "").strip()
    cv_cn = str(kivo_entry.get("character_voice_cn") or "").strip()
    illustrator = str(student.get("Illustrator") or kivo_entry.get("illustrator") or "").strip()
    designer = str(student.get("Designer") or "").strip()
    hobby = str(student.get("Hobby") or kivo_entry.get("hobby") or "").strip()
    intro = _clean_rich_text(student.get("ProfileIntroduction") or "", loc)
    quote = _clean_rich_text(student.get("CharacterSSRNew") or "", loc)

    release_dates = {
        "jp": str(kivo_entry.get("release_date") or "").strip(),
        "global": str(kivo_entry.get("release_date_global") or "").strip(),
        "cn": str(kivo_entry.get("release_date_cn") or "").strip(),
    }

    # 纪念大厅（L2D）
    ml_raw = student.get("MemoryLobby")
    unlock_bond: int | None = None
    if isinstance(ml_raw, (list, tuple)) and ml_raw:
        # 优先国服，次选日服，再兜底首个正整数
        for idx in (2, 0, 1):
            if idx < len(ml_raw) and ml_raw[idx]:
                unlock_bond = int(ml_raw[idx])
                break
    elif isinstance(ml_raw, (int, float)) and ml_raw:
        unlock_bond = int(ml_raw)

    bgm_id = student.get("MemoryLobbyBGM")
    bgm_id_int = int(bgm_id) if bgm_id is not None else None
    bgm_name = str((loc.get("BGM") or {}).get(str(bgm_id_int), "")) if bgm_id_int is not None else ""

    # 咖啡厅互动家具
    fi_raw = student.get("FurnitureInteraction") or []
    cn_furn_ids: set[int] = set()
    if isinstance(fi_raw, list) and len(fi_raw) >= 3 and isinstance(fi_raw[2], list):
        for pair in fi_raw[2]:
            if isinstance(pair, (list, tuple)) and pair:
                cn_furn_ids.add(int(pair[0]))

    inter_loc = loc.get("InteractionType") or {"0": "必需", "1": "常态", "2": "可选"}
    furniture_list: list[dict] = []
    seen_fid: set[int] = set()
    # 优先以日服列表为全集，兼顾仅有国服条目的情况
    region_lists = []
    if isinstance(fi_raw, list):
        for idx in (0, 2, 1):
            if idx < len(fi_raw) and isinstance(fi_raw[idx], list):
                region_lists.append(fi_raw[idx])
    for flist in region_lists:
        for pair in flist:
            if not isinstance(pair, (list, tuple)) or not pair:
                continue
            fid = int(pair[0])
            if fid in seen_fid:
                continue
            seen_fid.add(fid)
            itype = int(pair[1]) if len(pair) > 1 and pair[1] is not None else 0
            frec = _lookup_int_or_str(furn_table, fid) or {}
            frel = _released_flags(frec.get("IsReleased"))
            furniture_list.append({
                "id": fid,
                "name": str(frec.get("Name") or f"家具#{fid}"),
                "icon": str(frec.get("Icon") or ""),
                "rarity": str(frec.get("Rarity") or ""),
                "comfort": int(frec.get("ComfortBonus") or 0),
                "interaction_type": str(inter_loc.get(str(itype), str(itype))),
                "released_cn": bool(fid in cn_furn_ids or frel["cn"]),
            })

    # 固有武器摘要
    wp = student.get("Weapon") or {}
    adapt_terrain_key = str(wp.get("AdaptationType") or "")
    weapon_info = {
        "name": str(wp.get("Name") or ""),
        "type": str(student.get("WeaponType") or ""),
        "icon": str(student.get("WeaponImg") or ""),
        "desc": _clean_rich_text(wp.get("Desc") or "", loc),
        "adaptation_terrain": stats_src.TERRAIN_LABEL.get(adapt_terrain_key, adapt_terrain_key),
        "max_stats_50": _weapon_stats_at(wp, 50),
        "max_stats_60": _weapon_stats_at(wp, 60),
    }

    # 爱用品摘要
    gear_raw = student.get("Gear") or {}
    gear_info: dict | None = None
    if gear_raw.get("Name") or gear_raw.get("StatType"):
        gear_stats: dict[str, int] = {}
        gtypes = gear_raw.get("StatType") or []
        gvals = gear_raw.get("StatValue") or []
        for i, st_key in enumerate(gtypes):
            if i < len(gvals) and gvals[i]:
                base_key = str(st_key).partition("_")[0]
                lbl = stats_src.STAT_LABEL.get(base_key, base_key)
                gear_stats[lbl] = int(gvals[i][-1])
        gear_info = {
            "name": str(gear_raw.get("Name") or ""),
            "desc": _clean_rich_text(gear_raw.get("Desc") or "", loc),
            "released": _released_flags(gear_raw.get("Released")),
            "stats": gear_stats,
        }

    # 好感满级奖励摘要
    raw_20 = stats_src.bond_bonus(student, 20)
    raw_50 = stats_src.bond_bonus(student, 50)
    stats_20 = {stats_src.STAT_LABEL.get(k, k): int(v) for k, v in raw_20.items()}
    stats_50 = {stats_src.STAT_LABEL.get(k, k): int(v) for k, v in raw_50.items()}
    alts_list: list[dict] = []
    for alt_id in student.get("FavorAlts") or []:
        alt_rec = students_map.get(str(alt_id)) or students_map.get(alt_id)
        if not alt_rec:
            continue
        alt_50 = stats_src.bond_bonus(alt_rec, 50)
        alts_list.append({
            "id": str(alt_id),
            "name": directory.display_name(data_dir, alt_id),
            "stats_50": {stats_src.STAT_LABEL.get(k, k): int(v) for k, v in alt_50.items()},
        })
    parts = [f"{k} +{v:,}" for k, v in stats_50.items() if v]
    bond_summary = f"Lv50: {' / '.join(parts)}" if parts else "无好感属性加成"
    if alts_list:
        bond_summary += f"（另含 {len(alts_list)} 个换皮共享好感）"

    has_kivo = bool(kivo_entry)
    return {
        "ok": True,
        "id": sid,
        "dev_name": str(student.get("DevName") or ""),
        "name": ctx["display"],
        "full_name": full_name,
        "family_name": family_name,
        "personal_name": personal_name,
        "aliases": _aliases_dict(ctx["by_lang"], kivo_entry),
        "nicknames": nicknames,
        "star_grade": int(student.get("StarGrade") or 0),
        "rarity_type": rarity_type,
        "is_limited": limited_by_srv,
        "is_released": released,
        "school": school_cn,
        "school_long": school_long,
        "school_key": school_key,
        "school_year": school_year,
        "club": club_cn,
        "club_key": club_key,
        "combat": {
            "bullet": lbl_base["bullet"],
            "bullet_key": str(student.get("BulletType") or ""),
            "armor": lbl_base["armor"],
            "armor_key": str(student.get("ArmorType") or ""),
            "role": lbl_base["role"],
            "role_key": str(student.get("TacticRole") or ""),
            "squad": lbl_base["squad"],
            "squad_key": str(student.get("SquadType") or ""),
            "position": lbl_base["position"],
            "position_key": str(student.get("Position") or ""),
            "weapon_type": str(student.get("WeaponType") or ""),
            "cover": bool(student.get("Cover")),
            "equipment": equip_cats,
            "equipment_cn": equip_cn,
            "terrain": lbl_base["terrain"],
            "terrain_ue3": lbl_ue3["terrain"],
        },
        "bio": {
            "birthday": birthday or "-",
            "birthday_md": birthday_md or "-",
            "age": age or "-",
            "height": height or "-",
            "cv_jp": cv_jp or "-",
            "cv_cn": cv_cn,
            "illustrator": illustrator or "-",
            "designer": designer or "-",
            "hobby": hobby or "-",
            "introduction": intro,
            "quote": quote,
        },
        "release_dates": release_dates,
        "memory_lobby": {
            "unlock_bond": unlock_bond,
            "bgm_id": bgm_id_int,
            "bgm_name": bgm_name,
        },
        "furniture": furniture_list,
        "weapon": weapon_info,
        "gear": gear_info,
        "bond_bonus": {
            "max_level": stats_src.REGION["bond_max_level"],
            "stats_20": stats_20,
            "stats_50": stats_50,
            "raw_50": raw_50,
            "alts": alts_list,
            "summary": bond_summary,
        },
        "assets": {
            "icon": str(student.get("Icon") or sid),
            "weapon_img": str(student.get("WeaponImg") or ""),
            "collection_bg": str(student.get("CollectionBG") or ""),
            "path_name": str(student.get("PathName") or ""),
        },
        "attribution": SCHALE_KIVO_ATTR if has_kivo else SCHALE_ATTR,
    }


# ------------------------------------------------------------------ 2. 喜欢的礼物
def student_gifts(data_dir: str, keyword: str) -> dict:
    """按 SchaleDB 标签算法精确计算学生喜欢的礼物档位，并优先校验 kivo gift_data 一致性。"""
    ctx, err = _resolve_student(data_dir, keyword)
    if err:
        return err

    sid = ctx["sid"]
    student = ctx["student"]
    kivo_entry = ctx["kivo"]
    items_table = schaledb.items(data_dir)
    cfg = schaledb.config(data_dir)

    generic_tags = set(cfg.get("CommonFavorItemTags") or [])
    spec_tags = set(student.get("FavorItemTags") or []) | set(student.get("FavorItemUniqueTags") or [])
    all_tags = spec_tags | generic_tags

    tiers: dict[str, list[dict]] = {
        "240": [],
        "180": [],
        "120": [],
        "80": [],
        "60": [],
        "40": [],
    }
    favorite_gifts: list[dict] = []
    universal_gifts: list[dict] = []

    favor_items = [
        it for it in items_table.values()
        if isinstance(it, dict) and it.get("Category") == "Favor"
    ]
    favor_items.sort(key=lambda x: (-int(x.get("ExpValue") or 0), int(x.get("Id") or 0)))

    for it in favor_items:
        iid = int(it.get("Id") or 0)
        gtags = set(it.get("Tags") or [])
        generic_cnt = len(gtags & generic_tags)
        match_cnt = len(gtags & all_tags)
        favor_grade = min(match_cnt, 3)
        exp = int(it.get("ExpValue") or 20)
        points = exp * (favor_grade + 1)
        is_specific = (favor_grade - generic_cnt) > 0
        rel = _released_flags(it.get("IsReleased"))

        entry = {
            "id": iid,
            "name": str(it.get("Name") or f"礼物#{iid}"),
            "icon": str(it.get("Icon") or ""),
            "points": points,
            "rarity": str(it.get("Rarity") or ("SSR" if exp >= 60 else "SR")),
            "kind": "高级礼物" if exp >= 60 else "普通礼物",
            "favor_grade": favor_grade,
            "is_universal": not is_specific,
            "released_cn": rel["cn"],
        }

        if is_specific:
            tier_key = str(points)
            tiers.setdefault(tier_key, []).append(entry)
            favorite_gifts.append(entry)
        elif iid >= 5990 or (exp == 20 and points >= 60) or (exp >= 60 and points >= 240):
            # 全角色通用高好感礼物（清新/绚丽花束 +240，初音写真卡/闪耀花束 +60）
            universal_gifts.append(entry)
        elif exp >= 60 and points == 120:
            # 常规高级礼物非偏好基线 +120
            tiers["120"].append(entry)

    favorite_gifts.sort(key=lambda x: (-x["points"], x["id"]))
    universal_gifts.sort(key=lambda x: (-x["points"], x["id"]))
    for lst in tiers.values():
        lst.sort(key=lambda x: x["id"])

    # 校验与 kivo gift_data 的分档数量一致性
    schale_counts: dict[str, int] = {}
    for g in favorite_gifts:
        k = str(g["points"])
        schale_counts[k] = schale_counts.get(k, 0) + 1

    kv_raw = kivo_entry.get("gift_data") or []
    kivo_counts: dict[str, int] = {}
    if isinstance(kv_raw, list):
        for g in kv_raw:
            if isinstance(g, dict) and g.get("favorability"):
                k = str(int(g["favorability"]))
                kivo_counts[k] = kivo_counts.get(k, 0) + 1

    if kivo_counts:
        consistent = kivo_counts == schale_counts
        kivo_note = (
            "与 kivo.wiki 礼物分档完全一致"
            if consistent
            else f"与 kivo.wiki 略有差异（SchaleDB={schale_counts}, kivo={kivo_counts}，以 SchaleDB 实时表为准）"
        )
    else:
        consistent = None
        kivo_note = "本地暂无该学生 kivo 礼物校验数据，已按 SchaleDB 实时标签表计算"

    summary_parts = [
        f"+{tk}({len(tiers[tk])})"
        for tk in ("240", "180", "80", "60", "40")
        if tiers.get(tk)
    ]
    summary = " / ".join(summary_parts) if summary_parts else "无专属偏好礼物（通用高级礼物 +120 / 花束 +240）"

    return {
        "ok": True,
        "id": sid,
        "name": ctx["display"],
        "tiers": tiers,
        "favorite_gifts": favorite_gifts,
        "universal_gifts": universal_gifts,
        "kivo_check": {
            "available": bool(kivo_counts),
            "consistent": consistent,
            "kivo_tier_counts": kivo_counts,
            "schale_tier_counts": schale_counts,
            "note": kivo_note,
        },
        "summary": summary,
        "attribution": SCHALE_KIVO_ATTR if kivo_counts else SCHALE_ATTR,
    }


# ------------------------------------------------------------------ 3. 养成材料汇总
def _sort_materials(mat_map: dict[int, int], items_table: dict) -> list[dict]:
    """把 {item_id: amount} 转为带元数据且按类别/稀有度/ID 排序的材料列表。"""
    cat_order = {
        "CDItem": 0,
        "BookItem": 1,
        "Artifact": 2,
        "Material": 3,
        "Favor": 4,
    }
    rarity_order = {"N": 0, "R": 1, "SR": 2, "SSR": 3}
    out = [_item_meta(items_table, iid, amt) for iid, amt in mat_map.items() if amt > 0]
    out.sort(key=lambda m: (
        1 if m["id"] == SECRET_TECH_NOTE_ID else 0,
        cat_order.get(m["category"], 9),
        m["id"] // 10 if m["category"] in ("CDItem", "BookItem", "Artifact") else m["id"],
        rarity_order.get(m["rarity"], 9),
        m["id"],
    ))
    return out


def student_materials(data_dir: str, keyword: str) -> dict:
    """聚合 EX 1->5、NS/PS/SUB 1->10（3技能）、能力解放 0->25、爱用品、3槽装备 T1->T10 设计图与信用点。"""
    ctx, err = _resolve_student(data_dir, keyword)
    if err:
        return err

    sid = ctx["sid"]
    student = ctx["student"]
    items_table = schaledb.items(data_dir)
    equip_table = schaledb.equipment(data_dir)
    cfg = schaledb.config(data_dir)

    # 1) EX 技能 1 -> 5
    ex_map: dict[int, int] = defaultdict(int)
    ex_mats = student.get("SkillExMaterial") or []
    ex_amts = student.get("SkillExMaterialAmount") or []
    for lv_mats, lv_amts in zip(ex_mats, ex_amts):
        for iid, amt in zip(lv_mats or [], lv_amts or []):
            ex_map[int(iid)] += int(amt)
    ex_credits = sum(SKILL_EX_CREDITS[: max(len(ex_mats), 4)]) if ex_mats else sum(SKILL_EX_CREDITS)

    # 2) 普通/被动/辅助技能 1 -> 10（单技能与 3 技能汇总）
    ns_one_map: dict[int, int] = defaultdict(int)
    sk_mats = student.get("SkillMaterial") or []
    sk_amts = student.get("SkillMaterialAmount") or []
    for lv_mats, lv_amts in zip(sk_mats, sk_amts):
        for iid, amt in zip(lv_mats or [], lv_amts or []):
            ns_one_map[int(iid)] += int(amt)
    # 9 -> 10 固定消耗 1 本秘传笔记（9999）
    ns_one_map[SECRET_TECH_NOTE_ID] += 1
    ns_three_map: dict[int, int] = {iid: amt * 3 for iid, amt in ns_one_map.items()}
    ns_one_credits = sum(SKILL_NORMAL_CREDITS)
    ns_three_credits = ns_one_credits * 3

    # 3) 能力解放 0 -> 25（单项与三项汇总）
    pot_steps = cfg.get("PotentialMaterial") or []
    pm_base = student.get("PotentialMaterial")
    pot_one_map: dict[int, int] = defaultdict(int)
    pot_three_map: dict[int, int] = defaultdict(int)
    pot_one_credits = 0
    pot_book_per_stat = 0
    for step in pot_steps:
        if not isinstance(step, dict):
            continue
        pot_one_credits += int(step.get("CostAmount") or 0)
        pot_book_per_stat += int(step.get("BookAmount") or 0)
        if pm_base is not None:
            art_id = int(pm_base) + int(step.get("ArtifactGrade") or 0)
            art_amt = int(step.get("ArtifactAmount") or 0)
            pot_one_map[art_id] += art_amt
            pot_three_map[art_id] += art_amt * 3
    for _stat_key, wb_id in POTENTIAL_WORKBOOK_IDS:
        if pot_book_per_stat > 0:
            pot_three_map[wb_id] += pot_book_per_stat
    pot_three_credits = pot_one_credits * 3

    # 4) 爱用品 T1 -> T2（若有）
    gear_raw = student.get("Gear") or {}
    gear_info: dict | None = None
    gear_credits = 0
    if gear_raw.get("TierUpMaterial"):
        g_map: dict[int, int] = defaultdict(int)
        for lv_mats, lv_amts in zip(
            gear_raw.get("TierUpMaterial") or [],
            gear_raw.get("TierUpMaterialAmount") or [],
        ):
            for iid, amt in zip(lv_mats or [], lv_amts or []):
                g_map[int(iid)] += int(amt)
        gear_credits = GEAR_UPGRADE_CREDITS
        gear_info = {
            "name": str(gear_raw.get("Name") or ""),
            "materials": _sort_materials(g_map, items_table),
            "credits": gear_credits,
        }

    # 5) 3 槽装备 T1 -> T10 设计图汇总（从 equipment_zh.json 的 Recipe 计算）
    equip_slots: list[dict] = []
    bp_total_map: dict[int, int] = defaultdict(int)
    equip_total_credits = 0
    for slot_idx, category in enumerate((student.get("Equipment") or [])[:3], start=1):
        base_id = stats_src.GEAR_ID.get(category)
        slot_bp: dict[int, int] = defaultdict(int)
        slot_credits = 0
        max_tier = 0
        if base_id is not None:
            # 查找该类别存在的最高档位（通常为 T10）
            for t in range(1, 20):
                eq = _lookup_int_or_str(equip_table, base_id + t - 1)
                if not eq or eq.get("Category") != category:
                    break
                max_tier = int(eq.get("Tier") or t)
                slot_credits += int(eq.get("RecipeCost") or 0)
                for rec_pair in eq.get("Recipe") or []:
                    if isinstance(rec_pair, (list, tuple)) and len(rec_pair) >= 2:
                        bp_id = int(rec_pair[0])
                        bp_cnt = int(rec_pair[1])
                        slot_bp[bp_id] += bp_cnt
                        bp_total_map[bp_id] += bp_cnt
        equip_total_credits += slot_credits
        slot_bp_list = []
        for bp_id, amt in sorted(slot_bp.items()):
            bp_rec = _lookup_int_or_str(equip_table, bp_id) or _lookup_int_or_str(items_table, bp_id) or {}
            slot_bp_list.append({
                "id": bp_id,
                "name": str(bp_rec.get("Name") or f"设计图#{bp_id}"),
                "icon": str(bp_rec.get("Icon") or ""),
                "tier": int(bp_rec.get("Tier") or 0),
                "rarity": str(bp_rec.get("Rarity") or ""),
                "category": str(bp_rec.get("Category") or category),
                "amount": amt,
            })
        slot_bp_list.sort(key=lambda x: (x["tier"], x["id"]))
        equip_slots.append({
            "slot": slot_idx,
            "category": category,
            "category_cn": EQUIP_CATEGORY_CN.get(category, category),
            "max_tier": max_tier,
            "credits": slot_credits,
            "blueprints": slot_bp_list,
        })

    bp_total_list = []
    for bp_id, amt in sorted(bp_total_map.items()):
        bp_rec = _lookup_int_or_str(equip_table, bp_id) or _lookup_int_or_str(items_table, bp_id) or {}
        bp_total_list.append({
            "id": bp_id,
            "name": str(bp_rec.get("Name") or f"设计图#{bp_id}"),
            "icon": str(bp_rec.get("Icon") or ""),
            "tier": int(bp_rec.get("Tier") or 0),
            "rarity": str(bp_rec.get("Rarity") or ""),
            "category": str(bp_rec.get("Category") or ""),
            "amount": amt,
        })
    bp_total_list.sort(key=lambda x: (x["category"], x["tier"], x["id"]))

    # 6) 合并总表（技能全满 & 技能+能力解放全满）
    skill_all_map: dict[int, int] = defaultdict(int)
    for iid, amt in ex_map.items():
        skill_all_map[iid] += amt
    for iid, amt in ns_three_map.items():
        skill_all_map[iid] += amt

    all_with_pot_map: dict[int, int] = defaultdict(int, skill_all_map)
    for iid, amt in pot_three_map.items():
        all_with_pot_map[iid] += amt

    skill_all_list = _sort_materials(skill_all_map, items_table)
    all_with_pot_list = _sort_materials(all_with_pot_map, items_table)

    school_bd = [m for m in skill_all_list if m["category"] == "CDItem"]
    school_notes = [m for m in skill_all_list if m["category"] == "BookItem" and m["id"] != SECRET_TECH_NOTE_ID]
    artifacts = []
    for m in all_with_pot_list:
        if m["category"] == "Artifact":
            item_copy = dict(m)
            item_copy["skill_amount"] = int(skill_all_map.get(m["id"], 0))
            item_copy["potential_amount"] = int(pot_three_map.get(m["id"], 0))
            artifacts.append(item_copy)
    special_ids = {SECRET_TECH_NOTE_ID} | {wb_id for _, wb_id in POTENTIAL_WORKBOOK_IDS}
    special = [m for m in all_with_pot_list if m["id"] in special_ids]

    # 6.5) 角色升级 Lv 1 -> 90 经验书（活动报告）与升级信用点
    exp_credits = LEVEL_1_TO_90_EXP * LEVEL_EXP_CREDIT_RATE
    rem_exp = LEVEL_1_TO_90_EXP
    exp_reports_optimal: list[dict] = []
    for rep_id in EXP_REPORT_IDS:
        rep_rec = _lookup_int_or_str(items_table, rep_id) or {}
        val = int(rep_rec.get("ExpValue") or {13: 10000, 12: 2000, 11: 500, 10: 50}[rep_id])
        cnt = rem_exp // val
        rem_exp -= cnt * val
        if rep_id == 10 and rem_exp > 0:
            cnt += 1
            rem_exp = 0
        if cnt > 0:
            meta = _item_meta(items_table, rep_id, cnt)
            meta["exp_value"] = val
            exp_reports_optimal.append(meta)
    purple_rec = _lookup_int_or_str(items_table, 13) or {}
    purple_val = int(purple_rec.get("ExpValue") or 10000)
    purple_only = (LEVEL_1_TO_90_EXP + purple_val - 1) // purple_val
    level_exp_info = {
        "from_level": 1,
        "to_level": stats_src.REGION["student_max_level"],
        "total_exp": LEVEL_1_TO_90_EXP,
        "credits": exp_credits,
        "purple_reports_equivalent": purple_only,
        "reports": exp_reports_optimal,
    }

    skills_total_credits = ex_credits + ns_three_credits
    grand_total_credits = skills_total_credits + pot_three_credits + gear_credits + equip_total_credits
    grand_total_with_exp = grand_total_credits + exp_credits

    # 单项能力解放附带练习册数量说明（不含三本全算）
    pot_one_list = _sort_materials(pot_one_map, items_table)

    return {
        "ok": True,
        "id": sid,
        "name": ctx["display"],
        "level_exp": level_exp_info,
        "ex_skill": {
            "materials": _sort_materials(ex_map, items_table),
            "credits": ex_credits,
        },
        "normal_skills": {
            "per_skill": _sort_materials(ns_one_map, items_table),
            "total_3_skills": _sort_materials(ns_three_map, items_table),
            "credits_per_skill": ns_one_credits,
            "credits_3_skills": ns_three_credits,
        },
        "potential": {
            "artifact_base_id": int(pm_base) if pm_base is not None else None,
            "book_per_stat": pot_book_per_stat,
            "per_stat": pot_one_list,
            "total_3_stats": _sort_materials(pot_three_map, items_table),
            "credits_per_stat": pot_one_credits,
            "credits_3_stats": pot_three_credits,
        },
        "favorite_gear": gear_info,
        "equipment": {
            "slots": equip_slots,
            "blueprints_total": bp_total_list,
            "total_credits": equip_total_credits,
        },
        "totals": {
            "skill_all": skill_all_list,
            "skill_and_potential": all_with_pot_list,
            "school_bd": school_bd,
            "school_notes": school_notes,
            "artifacts": artifacts,
            "special": special,
            "credits": {
                "level_up": exp_credits,
                "ex": ex_credits,
                "normal_skills_3": ns_three_credits,
                "skills_total": skills_total_credits,
                "potential_3": pot_three_credits,
                "gear": gear_credits,
                "equipment": equip_total_credits,
                "grand_total": grand_total_credits,
                "grand_total_with_exp": grand_total_with_exp,
            },
        },
        "attribution": SCHALE_ATTR,
    }


# ------------------------------------------------------------------ 4. 碎片刷取关卡
def student_farm_stages(data_dir: str, keyword: str) -> dict:
    """查询该学生神名文字（Eleph）可刷取的 Hard 困难本关卡，以及不可刷取时的获取途径。"""
    ctx, err = _resolve_student(data_dir, keyword)
    if err:
        return err

    sid = ctx["sid"]
    sid_int = ctx["id_int"]
    student = ctx["student"]
    stages_table = schaledb.stages(data_dir)
    items_table = _safe_load(schaledb.items, data_dir, {})
    cfg = _safe_load(schaledb.config, data_dir, {})
    loc = _safe_load(schaledb.localization, data_dir, {})

    # 各区服主线开放最高章数
    campaign_max = {"jp": 30, "global": 30, "cn": 28}
    for reg in cfg.get("Regions") or []:
        rname = str(reg.get("Name") or "").lower()
        cmax = reg.get("CampaignMax")
        if cmax is not None and rname in campaign_max:
            campaign_max[rname] = int(cmax)

    found_stages: list[dict] = []
    for st in stages_table.values():
        if not isinstance(st, dict):
            continue
        if st.get("Category") != "Campaign" or st.get("Difficulty") != 1:
            continue
        drop_chance = None
        for rw in st.get("Rewards") or []:
            if not isinstance(rw, dict):
                continue
            if rw.get("Type") == "Item" and int(rw.get("Id") or -1) == sid_int and rw.get("RewardType") is None:
                drop_chance = float(rw.get("Chance") or 0.4)
                break
        if drop_chance is None:
            continue
        area = int(st.get("Area") or 0)
        stage_num = int(st.get("Stage") or 0)
        ap_cost = 20
        for ec in st.get("EntryCost") or []:
            if isinstance(ec, (list, tuple)) and len(ec) >= 2 and int(ec[0]) == 5:
                ap_cost = int(ec[1])
                break
        found_stages.append({
            "id": int(st.get("Id") or 0),
            "stage_code": f"{area}-{stage_num}H",
            "area": area,
            "stage": stage_num,
            "name": str(st.get("Name") or ""),
            "ap_cost": ap_cost,
            "drop_rate": round(drop_chance, 4),
            "released": {
                "jp": area <= campaign_max["jp"],
                "global": area <= campaign_max["global"],
                "cn": area <= campaign_max["cn"],
            },
        })

    found_stages.sort(key=lambda x: (x["area"], x["stage"]))

    eleph_rec = _lookup_int_or_str(items_table, sid_int) or {}
    eleph_info = {
        "id": sid_int,
        "name": str(eleph_rec.get("Name") or f"{ctx['display']}的神名文字"),
        "icon": str(eleph_rec.get("Icon") or ""),
        "craftable": _released_flags(eleph_rec.get("Craftable")),
        "stage_drop": _released_flags(eleph_rec.get("StageDrop")),
        "shop": _released_flags(eleph_rec.get("Shop")),
    }

    _lim_map, rarity_type = _limited_map(student, loc)
    obtain_ways: list[str] = [rarity_type]
    if found_stages:
        codes = " / ".join(s["stage_code"] for s in found_stages)
        obtain_ways.append(f"主线困难本刷取（{codes}）")
    if any(eleph_info["shop"].values()):
        obtain_ways.append("商店兑换（总力战/大决战/战术对抗赛/演习/精通证书等商店）")
    if any(eleph_info["craftable"].values()):
        obtain_ways.append("制造室/悬赏通缉随机获取或神名文字碎片兑换")
    else:
        obtain_ways.append("神名文字碎片商店（拥有该学生后可兑换）")

    if found_stages:
        cn_open = [s["stage_code"] for s in found_stages if s["released"]["cn"]]
        jp_only = [s["stage_code"] for s in found_stages if not s["released"]["cn"]]
        note = f"共 {len(found_stages)} 个困难本可刷取神名文字"
        if cn_open and jp_only:
            note += f"（国服已开：{'/'.join(cn_open)}；待实装：{'/'.join(jp_only)}）"
        elif not cn_open and jp_only:
            note += f"（国服暂未开放至对应章节，日服/国际服已开：{'/'.join(jp_only)}）"
    else:
        note = f"暂无主线困难本刷取关卡；获取途径：{' / '.join(obtain_ways)}"

    return {
        "ok": True,
        "id": sid,
        "name": ctx["display"],
        "eleph": eleph_info,
        "farmable": bool(found_stages),
        "stages": found_stages,
        "obtain_ways": obtain_ways,
        "rarity_type": rarity_type,
        "note": note,
        "attribution": SCHALE_ATTR,
    }


# ------------------------------------------------------------------ 5. 召唤物查询
def _summon_base_stats(summon: dict, level: int, s_meta: dict) -> dict[str, int]:
    """按 SchaleDB CharacterStats(summon, level, 1) 口径计算召唤物基础面板。"""
    sid = int(summon.get("Id") or 0)
    if sid == 99999 and s_meta.get("ObstacleMaxHP1") is not None:
        max_hp = stats_src.interpolate(
            float(s_meta.get("ObstacleMaxHP1") or 0),
            float(s_meta.get("ObstacleMaxHP100") or 0),
            level,
            1.0,
        )
    else:
        max_hp = stats_src.interpolate(
            float(summon.get("MaxHP1") or 0),
            float(summon.get("MaxHP100") or 0),
            level,
            1.0,
        )
    atk = stats_src.interpolate(
        float(summon.get("AttackPower1") or 0),
        float(summon.get("AttackPower100") or 0),
        level,
        1.0,
    )
    dfn = stats_src.interpolate(
        float(summon.get("DefensePower1") or 0),
        float(summon.get("DefensePower100") or 0),
        level,
        1.0,
    )
    heal = stats_src.interpolate(
        float(summon.get("HealPower1") or 0),
        float(summon.get("HealPower100") or 0),
        level,
        1.0,
    )
    return {
        "MaxHP": max_hp,
        "AttackPower": atk,
        "DefensePower": dfn,
        "HealPower": heal,
        "AccuracyPoint": int(summon.get("AccuracyPoint") or 0),
        "DodgePoint": int(summon.get("DodgePoint") or 0),
        "CriticalPoint": int(summon.get("CriticalPoint") or 0),
        "CriticalDamageRate": int(summon.get("CriticalDamageRate") or 0),
        "StabilityPoint": int(summon.get("StabilityPoint") or 0),
        "Range": int(summon.get("Range") or 0),
        "AmmoCount": int(summon.get("AmmoCount") or 0),
        "MoveSpeed": int(summon.get("MoveSpeed") or 0),
    }


def _summon_stats_with_caster_gear(
    student: dict,
    summon: dict,
    s_meta: dict,
    equip_table: dict,
    level: int,
    star: int,
) -> dict[str, int] | None:
    """对非 99999 掩体的召唤物，叠加本体装备/爱用品/武器（与 SchaleDB common.js 一致）。"""
    if int(summon.get("Id") or 0) == 99999 or summon.get("Type") == "Obstacle":
        return None
    s = stats_src.from_record(summon, level, 1)
    tiers = stats_src.default_equip_tiers(student, equip_table)
    for i, cat in enumerate((student.get("Equipment") or [])[:3]):
        if level < stats_src.EQUIP_UNLOCK_LEVEL[i]:
            continue
        tier = tiers[i] if i < len(tiers) else 0
        stats_src.add_equipment(s, equip_table, cat, tier)
    stats_src.add_gear(s, student)
    if star >= 5:
        stats_src.add_weapon(s, student.get("Weapon") or {}, stats_src.REGION["weapon_max_level"])
    keys = (
        "MaxHP", "AttackPower", "DefensePower", "HealPower",
        "AccuracyPoint", "DodgePoint", "CriticalPoint", "CriticalDamageRate",
        "StabilityPoint", "Range", "AmmoCount", "MoveSpeed",
    )
    return {k: s.total(k) for k in keys}


def student_summons(data_dir: str, keyword: str, level: int = 90, star: int = 5) -> dict:
    """查询学生的召唤物/载具/掩体基础与满级面板及召唤物技能。"""
    ctx, err = _resolve_student(data_dir, keyword)
    if err:
        return err

    sid = ctx["sid"]
    student = ctx["student"]
    level = max(1, min(int(level or 90), stats_src.REGION["student_max_level"]))
    star = max(1, min(int(star or 5), 5))

    s_summons = student.get("Summons") or []
    if not s_summons:
        return {
            "ok": True,
            "id": sid,
            "name": ctx["display"],
            "level": level,
            "star": star,
            "has_summons": False,
            "summons": [],
            "note": f"{ctx['display']}没有召唤物或载具。",
            "attribution": SCHALE_ATTR,
        }

    raw_summons = schaledb.summons(data_dir)
    if isinstance(raw_summons, list):
        summons_map = {int(x["Id"]): x for x in raw_summons if isinstance(x, dict) and x.get("Id") is not None}
    else:
        summons_map = raw_summons or {}

    equip_table = _safe_load(schaledb.equipment, data_dir, {})
    loc = _safe_load(schaledb.localization, data_dir, {})

    out_summons: list[dict] = []
    for s_meta in s_summons:
        if not isinstance(s_meta, dict):
            continue
        sm_id = int(s_meta.get("Id") or 0)
        sm = _lookup_int_or_str(summons_map, sm_id) or {}
        sm_type = str(sm.get("Type") or ("Obstacle" if sm_id >= 99990 else "Summoned"))
        src_skill = str(s_meta.get("SourceSkill") or "")

        terrain = {}
        for t_key, field in (
            ("Street", "StreetBattleAdaptation"),
            ("Outdoor", "OutdoorBattleAdaptation"),
            ("Indoor", "IndoorBattleAdaptation"),
        ):
            if field in sm and sm[field] is not None:
                terrain[t_key] = stats_src.TERRAIN_VALUE.get(sm[field], str(sm[field]))

        lv1_stats = _summon_base_stats(sm, 1, s_meta)
        lv_stats = _summon_base_stats(sm, level, s_meta)
        with_gear = _summon_stats_with_caster_gear(student, sm, s_meta, equip_table, level, star)

        # 解析召唤物技能（注意 summons.json 里 Skills 是 list[dict]）
        sm_skills: list[dict] = []
        raw_skills = sm.get("Skills") or []
        if isinstance(raw_skills, dict):
            raw_skills = list(raw_skills.values())
        for sk in raw_skills:
            if not isinstance(sk, dict):
                continue
            sk_type = str(sk.get("Type") or "")
            sk_name = _clean_rich_text(sk.get("Name") or "", loc)
            desc_raw = sk.get("Desc") or ""
            params = sk.get("Parameters") or []
            max_lv = max((len(p) for p in params if isinstance(p, list)), default=1) if params else 1
            if not sk_name and not desc_raw:
                # 纯普通攻击帧数据，记一个简要标识
                if sk_type == "Normal":
                    sm_skills.append({
                        "type": "Normal",
                        "type_cn": "普通攻击",
                        "name": "普通攻击",
                        "desc_lv1": "按基础攻击力进行普通攻击",
                        "desc_max": "按基础攻击力进行普通攻击",
                        "max_level": 1,
                    })
                continue
            desc_lv1 = _clean_rich_text(desc_raw, loc, params=params, param_idx=0)
            desc_max = _clean_rich_text(desc_raw, loc, params=params, param_idx=max_lv - 1)
            sm_skills.append({
                "type": sk_type,
                "type_cn": skills.SLOT_CN.get(sk_type, sk_type or "技能"),
                "name": sk_name or skills.SLOT_CN.get(sk_type, "技能"),
                "desc_lv1": desc_lv1,
                "desc_max": desc_max,
                "max_level": max_lv,
            })

        if sm_type == "Obstacle":
            inherit_note = "掩体召唤物不继承本体装备/专武，生命值随技能/等级成长。"
        elif sm_type == "Vehicle":
            inherit_note = "战术载具会继承本体装备、爱用品与专武基础属性，并在实战中受本体 EX 技能倍率及 T.S. 继承规则影响。"
        else:
            inherit_note = "召唤物可继承本体部分装备/专武及对应技能属性加成（具体比例以本体技能描述为准）。"

        out_summons.append({
            "id": sm_id,
            "name": str(sm.get("Name") or f"召唤物#{sm_id}"),
            "dev_name": str(sm.get("DevName") or ""),
            "type": sm_type,
            "type_cn": SUMMON_TYPE_CN.get(sm_type, sm_type),
            "source_skill": src_skill,
            "source_skill_cn": skills.SLOT_CN.get(src_skill, src_skill),
            "bullet": stats_src.BULLET_LABEL.get(sm.get("BulletType"), sm.get("BulletType") or "-"),
            "armor": stats_src.ARMOR_LABEL.get(sm.get("ArmorType"), sm.get("ArmorType") or "-"),
            "weapon_type": str(sm.get("WeaponType") or "-"),
            "terrain": terrain,
            "obstacle_size": s_meta.get("ObstacleSize"),
            "stats_lv1": lv1_stats,
            "stats_at_level": lv_stats,
            "stats_with_caster_gear": with_gear,
            "inheritance_note": inherit_note,
            "skills": sm_skills,
        })

    return {
        "ok": True,
        "id": sid,
        "name": ctx["display"],
        "level": level,
        "star": star,
        "has_summons": bool(out_summons),
        "summons": out_summons,
        "note": f"共 {len(out_summons)} 个召唤物（面板按 Lv.{level} / {star}★ 计算）",
        "attribution": SCHALE_ATTR,
    }


# ------------------------------------------------------------------ 6. 近期生日
def _next_birthday(month: int, day: int, today: datetime.date) -> datetime.date | None:
    """计算 >= today 的下一次生日日期（兼容闰年 2/29）。"""
    for year in (today.year, today.year + 1, today.year + 4):
        try:
            d = datetime.date(year, month, day)
        except ValueError:
            # 2 月 29 日在平年按 2 月 28 日或下一个闰年？优先取当年 2/28 避免错过庆祝
            if month == 2 and day == 29:
                d = datetime.date(year, 2, 28)
            else:
                return None
        if d >= today:
            return d
    return None


def upcoming_birthdays(
    data_dir: str,
    days: int = 14,
    *,
    today: datetime.date | None = None,
) -> dict:
    """查询今天及未来 N 天内过生日的学生列表（同角色换皮自动归并，按日期升序）。"""
    days = max(0, min(int(days if days is not None else 14), 365))
    ref_today = today or datetime.datetime.now(tz=_UTC8).date()

    bundle = directory.load_all(data_dir)
    students_map = bundle["students"]
    loc = _safe_load(schaledb.localization, data_dir, {})
    school_loc = loc.get("School") or {}

    # 按 (month, day, FamilyName, PersonalName) 归并同角色不同形态
    groups: dict[tuple, list[tuple[str, dict, str, datetime.date, int]]] = defaultdict(list)
    total_students = 0

    for sid, rec in students_map.items():
        if not isinstance(rec, dict):
            continue
        bd_raw = str(rec.get("BirthDay") or "").strip()
        m_bd = re.match(r"^(\d{1,2})/(\d{1,2})$", bd_raw)
        if not m_bd:
            continue
        month, day = int(m_bd.group(1)), int(m_bd.group(2))
        nxt = _next_birthday(month, day, ref_today)
        if nxt is None:
            continue
        delta = (nxt - ref_today).days
        if 0 <= delta <= days:
            total_students += 1
            disp = directory.display_name(data_dir, sid)
            gkey = (
                month,
                day,
                str(rec.get("FamilyName") or "").strip(),
                str(rec.get("PersonalName") or rec.get("Name") or sid).strip(),
            )
            groups[gkey].append((str(sid), rec, disp, nxt, delta))

    entries: list[dict] = []
    for (month, day, _fam, _per), members in groups.items():
        # 本体（名字不带括号形态的）排在最前面，其次按 ID 升序
        members.sort(key=lambda x: (1 if ("（" in x[2] or "(" in x[2]) else 0, int(x[0]) if x[0].isdigit() else 999999))
        rep_sid, rep_rec, rep_name, nxt_date, delta = members[0]
        school_key = str(rep_rec.get("School") or "")
        school_cn = school_loc.get(school_key) or stats_src.SCHOOL_LABEL.get(school_key, school_key or "-")
        variants = [m[2] for m in members[1:]]
        entries.append({
            "id": rep_sid,
            "name": rep_name,
            "birthday": f"{month}月{day}日",
            "date": nxt_date.isoformat(),
            "days_until": delta,
            "is_today": delta == 0,
            "school": school_cn,
            "variants": variants,
        })

    entries.sort(key=lambda x: (x["days_until"], int(x["id"]) if x["id"].isdigit() else 999999))

    return {
        "ok": True,
        "today": ref_today.isoformat(),
        "days": days,
        "total_characters": len(entries),
        "total_students": total_students,
        "birthdays": entries,
        "attribution": SCHALE_ATTR,
    }


# ================================================================== C 组
# ------------------------------------------------------------------ 7. Boss 机制查询
def _boss_max_diff_label(category: str, entry: dict, region_idx: int) -> str:
    released = entry.get("IsReleased") or []
    if region_idx < len(released) and not released[region_idx]:
        return "未实装"
    md = entry.get("MaxDifficulty")
    val = md[region_idx] if isinstance(md, list) and region_idx < len(md) else (md if isinstance(md, int) else None)
    if val is None:
        return "-"
    iv = int(val)
    if category == "Raid":
        if iv <= 0 and region_idx < len(released) and not released[region_idx]:
            return "未实装"
        return RAID_DIFFICULTY_NAMES[iv] if 0 <= iv < len(RAID_DIFFICULTY_NAMES) else f"难度{iv}"
    if category == "MultiFloorRaid":
        starts = entry.get("DifficultyStartFloor") or []
        floors = entry.get("RaidFloors") or []
        max_floor = len(floors) if floors else (starts[iv] if 0 <= iv < len(starts) else iv)
        start_f = starts[iv] if 0 <= iv < len(starts) else None
        if start_f is not None:
            return f"阶段{iv + 1}（{start_f}~{max_floor}层）"
        return f"阶段{iv + 1}"
    if category == "TimeAttack":
        return f"阶段 1~{iv + 1}"
    if category == "WorldRaid":
        dnames = entry.get("DifficultyName") or []
        if 0 <= iv < len(dnames):
            return str(dnames[iv])
        return f"难度{iv + 1}"
    return str(iv)


def _extract_raid_skills(
    category: str,
    entry: dict,
    raid_skills_map: dict,
    loc: dict,
) -> list[dict]:
    """从 RaidSkillList 聚合去重核心技能，标注首次出现难度并清理 HTML/标签。"""
    rsl = entry.get("RaidSkillList") or []
    if not isinstance(rsl, list):
        return []
    diff_labels = (
        RAID_DIFFICULTY_NAMES
        if category == "Raid"
        else [f"阶段{i + 1}" for i in range(len(rsl))]
    )

    seen_first: dict[str, int] = {}
    ordered_ids: list[str] = []
    for d_idx, skill_ids in enumerate(rsl):
        if not isinstance(skill_ids, list):
            continue
        for sk_id in skill_ids:
            sk_id_s = str(sk_id)
            if sk_id_s not in seen_first:
                seen_first[sk_id_s] = d_idx
                ordered_ids.append(sk_id_s)

    out: list[dict] = []
    for sk_id in ordered_ids:
        sk = raid_skills_map.get(sk_id)
        if not isinstance(sk, dict):
            continue
        d_idx = seen_first[sk_id]
        min_diff = diff_labels[d_idx] if d_idx < len(diff_labels) else f"难度{d_idx}"
        sk_type_raw = str(sk.get("SkillType") or "")
        sk_type_cn = skills.SLOT_CN.get(sk_type_raw, sk_type_raw or "机制")
        desc = _clean_rich_text(sk.get("Desc") or "", loc, params=sk.get("Parameters"))
        out.append({
            "id": sk_id,
            "name": _clean_rich_text(sk.get("Name") or sk_id, loc),
            "type": sk_type_cn,
            "atg_cost": int(sk.get("ATGCost") or 0),
            "desc": desc,
            "min_difficulty": min_diff,
        })
    return out


def _format_boss_entry(
    category: str,
    entry: dict,
    raids_data: dict,
    loc: dict,
    variants: list[dict] | None = None,
    other_matches: list[str] | None = None,
) -> dict:
    raid_skills_map = raids_data.get("RaidSkills") or {}
    bullet_loc = loc.get("BulletType") or stats_src.BULLET_LABEL
    armor_loc = loc.get("ArmorType") or stats_src.ARMOR_LABEL
    terrain_loc = loc.get("AdaptationType") or stats_src.TERRAIN_LABEL
    ta_stage_loc = loc.get("TimeAttackStage") or {}

    # 名称
    if category == "TimeAttack":
        dtype = str(entry.get("DungeonType") or "")
        dtype_cn = ta_stage_loc.get(dtype, dtype or "演习")
        name = f"综合战术测试 #{entry.get('Id')}（{dtype_cn}）"
    else:
        name = str(entry.get("Name") or entry.get("DevName") or entry.get("Id"))

    # 攻击类型（兼容字符串与 MultiFloorRaid 的按阶段数组）
    bt_raw = entry.get("BulletType")
    if isinstance(bt_raw, list) and bt_raw:
        bt_base = str(bt_raw[0])
        bt_high = str(bt_raw[-1])
        bullet_cn = bullet_loc.get(bt_base, bt_base)
        bullet_insane_cn = bullet_loc.get(bt_high, bt_high) if bt_high != bt_base else ""
    else:
        bt_base = str(bt_raw or "Normal")
        bullet_cn = bullet_loc.get(bt_base, bt_base)
        bt_ins = str(entry.get("BulletTypeInsane") or "")
        bullet_insane_cn = bullet_loc.get(bt_ins, bt_ins) if bt_ins and bt_ins != bt_base else ""

    armor_raw = str(entry.get("ArmorType") or "")
    armor_cn = armor_loc.get(armor_raw, armor_raw or "-")

    terrains_raw = entry.get("Terrain")
    if isinstance(terrains_raw, str):
        terrains_raw = [terrains_raw]
    terrains_cn = [terrain_loc.get(t, str(t)) for t in (terrains_raw or [])]

    bdur = entry.get("BattleDuration")
    if isinstance(bdur, list) and bdur:
        uniq_d = sorted({int(x) for x in bdur})
        dur_text = (
            _format_duration_seconds(uniq_d[0])
            if len(uniq_d) == 1
            else f"{_format_duration_seconds(uniq_d[0])} ~ {_format_duration_seconds(uniq_d[-1])}"
        )
    elif isinstance(bdur, (int, float)):
        dur_text = _format_duration_seconds(int(bdur))
    else:
        dur_text = "-"

    boss_skills: list[dict] = []
    ta_rules: list[dict] = []
    if category == "TimeAttack":
        rules_index = {
            int(r["Id"]): r
            for r in (raids_data.get("TimeAttackRules") or [])
            if isinstance(r, dict) and r.get("Id") is not None
        }
        seen_rids: set[tuple[int, str]] = set()
        for stage_idx, stage_rules in enumerate(entry.get("Rules") or [], start=1):
            for robj in stage_rules or []:
                if isinstance(robj, dict):
                    rid = int(robj.get("Id") or 0)
                    rparams = robj.get("Parameters")
                else:
                    rid = int(robj)
                    rparams = None
                dedup_key = (rid, str(rparams or ""))
                if dedup_key in seen_rids:
                    continue
                seen_rids.add(dedup_key)
                rdef = rules_index.get(rid) or {}
                eff_params = rparams if rparams is not None else rdef.get("Parameters")
                rname = _clean_rich_text(rdef.get("Name") or f"规则#{rid}", loc)
                rdesc = _clean_rich_text(rdef.get("Desc") or "", loc, params=eff_params)
                ta_rules.append({"stage": stage_idx, "name": rname, "desc": rdesc})
                boss_skills.append({
                    "id": str(rid),
                    "name": rname,
                    "type": f"阶段{stage_idx}起规则",
                    "atg_cost": 0,
                    "desc": rdesc,
                    "min_difficulty": f"阶段{stage_idx}",
                })
    else:
        boss_skills = _extract_raid_skills(category, entry, raid_skills_map, loc)

    return {
        "ok": True,
        "category": category,
        "category_cn": RAID_CATEGORY_CN.get(category, category),
        "id": int(entry.get("Id") or 0),
        "name": name,
        "dev_name": str(entry.get("DevName") or ""),
        "path_name": str(entry.get("PathName") or ""),
        "bullet_type": bullet_cn,
        "bullet_type_insane": bullet_insane_cn,
        "armor_type": armor_cn,
        "terrains": terrains_cn,
        "max_difficulty": {
            "jp": _boss_max_diff_label(category, entry, 0),
            "global": _boss_max_diff_label(category, entry, 1),
            "cn": _boss_max_diff_label(category, entry, 2),
        },
        "battle_duration": bdur,
        "battle_duration_text": dur_text,
        "skills": boss_skills,
        "rules": ta_rules,
        "variants": variants or [],
        "other_matches": other_matches or [],
        "attribution": SCHALE_ATTR,
    }


def query_boss(data_dir: str, keyword: str) -> dict:
    """按中/英/日名或简称查询总力战/制约解除决战/综合战术测试/联合作战 Boss 属性与机制。"""
    raw_kw = str(keyword or "").strip()
    kw = _norm_key(raw_kw)
    if not kw:
        return {"ok": False, "reason": "请输入要查询的 Boss 名称（如 大蛇 / 佩洛洛斯拉 / 赛特 / 综合战术测试）。", "suggest": []}

    raids_data = schaledb.raids(data_dir)
    loc = _safe_load(schaledb.localization, data_dir, {})
    ta_stage_loc = loc.get("TimeAttackStage") or {}
    armor_loc = loc.get("ArmorType") or stats_src.ARMOR_LABEL

    # 1) 特判综合战术测试 / 演习（支持「演习 54」「第54期演习」「射击演习」「综合战术测试」）
    ta_list = raids_data.get("TimeAttack") or []
    ta_type_map = {
        "射击": "Shooting", "shooting": "Shooting",
        "防御": "Defense", "defense": "Defense",
        "突破": "Destruction", "destruction": "Destruction",
        "护卫": "Escort", "escort": "Escort",
    }
    if any(w in kw for w in ("演习", "综合战术", "战术测试", "火力演习", "timeattack")) or any(
        k in kw for k in ("射击演习", "防御演习", "突破演习", "护卫演习")
    ):
        num_m = re.search(r"(\d+)", raw_kw)
        want_type = next((v for k, v in ta_type_map.items() if k in kw), None)
        chosen = None
        if num_m:
            want_id = int(num_m.group(1))
            chosen = next((t for t in ta_list if int(t.get("Id") or 0) == want_id), None)
        if chosen is None and want_type:
            matched_ta = [t for t in ta_list if t.get("DungeonType") == want_type]
            if matched_ta:
                chosen = matched_ta[-1]
        if chosen is None and ta_list:
            # 默认取最新一期已上线（优先国服，否则最新）
            cn_ta = [t for t in ta_list if (t.get("IsReleased") or [False, False, False])[2]]
            chosen = cn_ta[-1] if cn_ta else ta_list[-1]
        if chosen is not None:
            return _format_boss_entry("TimeAttack", chosen, raids_data, loc)

    # 2) 构建全部 Boss 候选（按优先级：Raid -> MultiFloorRaid -> WorldRaid）
    candidates: list[tuple[int, str, dict, list[str]]] = []
    cat_priority = {"Raid": 0, "MultiFloorRaid": 1, "WorldRaid": 2}
    for cat in ("Raid", "MultiFloorRaid", "WorldRaid"):
        for entry in raids_data.get(cat) or []:
            if not isinstance(entry, dict):
                continue
            pname = str(entry.get("PathName") or "").lower()
            name = str(entry.get("Name") or "")
            dname = str(entry.get("DevName") or "")
            armor_cn = armor_loc.get(entry.get("ArmorType"), "")
            terms = [name, dname, pname, str(entry.get("Id") or "")]
            if armor_cn and cat == "MultiFloorRaid":
                terms.append(f"{name}{armor_cn}")
                terms.append(f"{armor_cn}{name}")
            terms.extend(BOSS_ALIASES.get(pname, []))
            norm_terms = [_norm_key(t) for t in terms if t]
            candidates.append((cat_priority[cat], cat, entry, norm_terms))

    # 匹配打分：0 精确，1 子串，2 模糊
    scored: list[tuple[int, int, int, str, dict]] = []
    for prio, cat, entry, nterms in candidates:
        if kw in nterms:
            scored.append((0, prio, 0, cat, entry))
            continue
        sub_hit = False
        for t in nterms:
            if len(kw) >= 2 and (kw in t or (len(t) >= 2 and t in kw)):
                scored.append((1, prio, abs(len(t) - len(kw)), cat, entry))
                sub_hit = True
                break
        if sub_hit:
            continue
        # 模糊匹配
        best_ratio = max((difflib.SequenceMatcher(None, kw, t).ratio() for t in nterms if t), default=0.0)
        if best_ratio >= 0.58:
            scored.append((2, prio, int((1.0 - best_ratio) * 100), cat, entry))

    if not scored:
        all_names = [
            f"{e.get('Name')}（{RAID_CATEGORY_CN.get(c, c)}）"
            for _, c, e, _ in candidates
            if c in ("Raid", "MultiFloorRaid") and e.get("Name")
        ]
        # 去重保序
        uniq_suggest = list(dict.fromkeys(all_names))[:6]
        return {
            "ok": False,
            "reason": f"未找到与「{raw_kw}」匹配的 Boss。",
            "suggest": uniq_suggest,
        }

    scored.sort(key=lambda x: (x[0], x[1], x[2], int(x[4].get("Id") or 0)))
    _s, _p, _d, best_cat, best_entry = scored[0]

    # 同名多护甲版本（如制约解除的 赛特/Chokmah/Tiphareth）
    variants: list[dict] = []
    other_matches: list[str] = []
    best_id = best_entry.get("Id")
    best_name = best_entry.get("Name")
    for _sc, _pr, _di, c, e in scored[1:]:
        if e.get("Id") == best_id and c == best_cat:
            continue
        if c == best_cat and e.get("Name") == best_name:
            variants.append({
                "id": int(e.get("Id") or 0),
                "name": str(e.get("Name") or ""),
                "path_name": str(e.get("PathName") or ""),
                "armor_type": armor_loc.get(e.get("ArmorType"), str(e.get("ArmorType") or "")),
            })
        else:
            label = f"{e.get('Name')}（{RAID_CATEGORY_CN.get(c, c)}）"
            if label not in other_matches:
                other_matches.append(label)

    # 若主命中是 MultiFloorRaid 且同名的另一护甲不在 scored 里（如用户只搜「红赛特」或「赛特」），补齐兄弟甲
    if best_cat == "MultiFloorRaid" and not variants:
        for e in raids_data.get("MultiFloorRaid") or []:
            if e.get("Name") == best_name and e.get("Id") != best_id:
                variants.append({
                    "id": int(e.get("Id") or 0),
                    "name": str(e.get("Name") or ""),
                    "path_name": str(e.get("PathName") or ""),
                    "armor_type": armor_loc.get(e.get("ArmorType"), str(e.get("ArmorType") or "")),
                })

    return _format_boss_entry(
        best_cat,
        best_entry,
        raids_data,
        loc,
        variants=variants,
        other_matches=other_matches[:5],
    )


# ------------------------------------------------------------------ 8. 活动/卡池/总力战日程
def _resolve_server_kind(server: str) -> tuple[str, str, int]:
    """返回 (region_key: 'Jp'|'Global'|'Cn', 显示名, arona_server_id)。"""
    s = _norm_key(server or "国服")
    if s in ("日服", "日", "jp", "日文服", "日本服"):
        return "Jp", "日服", 3
    if s in (
        "国际服", "国际", "全球服", "全球", "global", "gl",
        "港澳台", "港澳台服", "台服", "繁中", "tw",
        "韩服", "韩国服", "kr",
        "亚服", "亚洲服", "asia",
        "北美", "北美服", "na",
    ):
        return "Global", "国际服", 5
    if s in ("b服", "bilibili", "bilibili服", "b站服", "渠道服"):
        return "Cn", "B服", 2
    return "Cn", "国服", 1


def _resolve_schale_raid_item(item: dict, raids_data: dict, loc: dict, now: float) -> dict:
    rtype = str(item.get("type") or "Raid")
    rid = item.get("raid")
    start_ts = item.get("start")
    end_ts = item.get("end")
    armor_loc = loc.get("ArmorType") or stats_src.ARMOR_LABEL
    terrain_loc = loc.get("AdaptationType") or stats_src.TERRAIN_LABEL
    ta_stage_loc = loc.get("TimeAttackStage") or {}

    name = f"{RAID_CATEGORY_CN.get(rtype, rtype)} #{rid}"
    armor = ""
    terrain = ""
    arr = raids_data.get(rtype) or []
    rec = next((x for x in arr if isinstance(x, dict) and str(x.get("Id")) == str(rid)), None)
    if rec:
        if rtype == "TimeAttack":
            dtype = str(rec.get("DungeonType") or "")
            name = f"综合战术测试 #{rid}（{ta_stage_loc.get(dtype, dtype)}）"
        else:
            name = str(rec.get("Name") or name)
        armor = armor_loc.get(rec.get("ArmorType"), str(rec.get("ArmorType") or ""))
        t_raw = rec.get("Terrain")
        if isinstance(t_raw, list):
            terrain = " / ".join(terrain_loc.get(t, str(t)) for t in t_raw)
        elif t_raw:
            terrain = terrain_loc.get(t_raw, str(t_raw))

    return {
        "type": rtype,
        "type_cn": RAID_CATEGORY_CN.get(rtype, rtype),
        "id": rid,
        "name": name,
        "season": None,
        "boss": name,
        "armor": armor,
        "terrain": terrain,
        "start": _fmt_ts(start_ts),
        "end": _fmt_ts(end_ts),
        "status": _period_status_ts(start_ts, end_ts, now),
    }


def _parse_schale_region_schedule(data_dir: str, region_name: str, now: float) -> tuple[list[dict], list[dict], list[dict]]:
    cfg = _safe_load(schaledb.config, data_dir, {})
    loc = _safe_load(schaledb.localization, data_dir, {})
    raids_data = _safe_load(schaledb.raids, data_dir, {})
    event_names = loc.get("EventName") or {}

    reg = next(
        (r for r in (cfg.get("Regions") or []) if str(r.get("Name") or "").lower() == region_name.lower()),
        {},
    )
    gacha_list: list[dict] = []
    for g in reg.get("CurrentGacha") or []:
        chars = [
            {"id": str(cid), "name": directory.display_name(data_dir, cid)}
            for cid in (g.get("characters") or [])
        ]
        gacha_list.append({
            "characters": chars,
            "start": _fmt_ts(g.get("start")),
            "end": _fmt_ts(g.get("end")),
            "status": _period_status_ts(g.get("start"), g.get("end"), now),
        })

    events_list: list[dict] = []
    for ev in reg.get("CurrentEvents") or []:
        eid = int(ev.get("event") or 0)
        is_rerun = False
        ename = event_names.get(str(eid))
        if not ename and eid >= 10000:
            base_id = eid - 10000
            base_name = event_names.get(str(base_id))
            if base_name:
                ename = f"{base_name}（复刻）"
                is_rerun = True
        if not ename:
            ename = f"活动 #{eid}"
        events_list.append({
            "id": eid,
            "name": str(ename),
            "is_rerun": is_rerun,
            "start": _fmt_ts(ev.get("start")),
            "end": _fmt_ts(ev.get("end")),
            "status": _period_status_ts(ev.get("start"), ev.get("end"), now),
        })

    raids_list = [
        _resolve_schale_raid_item(r, raids_data, loc, now)
        for r in (reg.get("CurrentRaid") or [])
        if isinstance(r, dict)
    ]
    return gacha_list, events_list, raids_list


def _pack_arona_season(kind: str, kind_cn: str, rec: dict, now_s: str) -> dict:
    start_s = str(rec.get("startTime") or "")
    end_s = str(rec.get("endTime") or "")
    season = rec.get("season")
    if kind == "Raid":
        boss = str(rec.get("boss") or rec.get("seasonName") or f"第{season}期总力战")
        terrain = str((rec.get("map") or {}).get("value") or "") if isinstance(rec.get("map"), dict) else ""
        armor = ""
    else:
        boss_infos = rec.get("bossInfo") or []
        boss = str(rec.get("seasonName") or (boss_infos[0].get("name") if boss_infos else f"第{season}期大决战"))
        terrains = []
        armors = []
        for b in boss_infos:
            mval = (b.get("map") or {}).get("value") if isinstance(b.get("map"), dict) else ""
            if mval and mval not in terrains:
                terrains.append(str(mval))
            at = b.get("armorType")
            if at is not None:
                albl = {0: "红甲", 1: "黄甲", 2: "蓝甲", 5: "紫甲"}.get(at, f"甲{at}")
                if albl not in armors:
                    armors.append(albl)
        terrain = " / ".join(terrains)
        armor = " / ".join(armors)

    return {
        "type": kind,
        "type_cn": kind_cn,
        "id": rec.get("bossId"),
        "name": f"第{season}期 {boss}" if season is not None else boss,
        "season": season,
        "boss": boss,
        "armor": armor,
        "terrain": terrain,
        "start": start_s,
        "end": end_s,
        "status": _period_status_str(start_s, end_s, now_s),
    }


def current_schedule(
    data_dir: str,
    server: str = "国服",
    arona_mod=None,
    *,
    now_ts: float | None = None,
) -> dict:
    """查询指定区服当期与下期预告日程（日服/国际服走 SchaleDB config；国服/B服走 arona.icu）。"""
    region_key, server_label, arona_srv = _resolve_server_kind(server)
    now = float(now_ts) if now_ts is not None else time.time()

    if region_key in ("Jp", "Global"):
        gacha, events, raids = _parse_schale_region_schedule(data_dir, region_key, now)
        note = ""
        if not (gacha or events or raids):
            note = f"SchaleDB 当前未录入{server_label}的进行中日程。"
        return {
            "ok": True,
            "server": server_label,
            "server_key": region_key,
            "gacha": gacha,
            "events": events,
            "raids": raids,
            "upcoming_raids": [],
            "note": note,
            "attribution": SCHALE_ATTR,
        }

    # 国服 / B服：优先查 SchaleDB CN（若未来有数据自动兼容），核心赛期由 arona.icu 提供
    gacha, events, schale_raids = _parse_schale_region_schedule(data_dir, "Cn", now)
    raids_list: list[dict] = list(schale_raids)
    upcoming_raids: list[dict] = []
    errors: list[str] = []

    mod = arona_mod
    if mod is None:
        try:
            from ..clients import arona as mod  # type: ignore[no-redef]
        except Exception as exc:  # noqa: BLE001
            errors.append(f"无法加载什亭之匣客户端：{exc}")
            mod = None

    now_s = datetime.datetime.fromtimestamp(now, tz=_UTC8).strftime("%Y-%m-%d %H:%M")
    if mod is not None:
        # 总力战当期 & 下期预告
        if hasattr(mod, "current_raid_season"):
            try:
                cur_raid = mod.current_raid_season(arona_srv, data_dir)
                if cur_raid:
                    raids_list.append(_pack_arona_season("Raid", "总力战", cur_raid, now_s))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"总力战当期查询失败：{exc}")
        if hasattr(mod, "next_raid_season"):
            try:
                nxt_raid = mod.next_raid_season(arona_srv, data_dir)
                if nxt_raid:
                    upcoming_raids.append(_pack_arona_season("Raid", "总力战预告", nxt_raid, now_s))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"总力战预告查询失败：{exc}")

        # 大决战当期 & 下期预告
        if hasattr(mod, "current_season"):
            try:
                cur_elim = mod.current_season(arona_srv, data_dir)
                if cur_elim:
                    raids_list.append(_pack_arona_season("EliminateRaid", "大决战", cur_elim, now_s))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"大决战当期查询失败：{exc}")
        if hasattr(mod, "next_season"):
            try:
                nxt_elim = mod.next_season(arona_srv, data_dir)
                if nxt_elim:
                    upcoming_raids.append(_pack_arona_season("EliminateRaid", "大决战预告", nxt_elim, now_s))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"大决战预告查询失败：{exc}")

    notes: list[str] = []
    if not gacha and not events:
        notes.append("SchaleDB 未收录国服卡池/活动日程，以下仅展示什亭之匣实时总力战/大决战赛期。")
    if errors:
        notes.extend(errors)

    has_any = bool(gacha or events or raids_list or upcoming_raids)
    return {
        "ok": has_any or not errors,
        "server": server_label,
        "server_key": region_key,
        "gacha": gacha,
        "events": events,
        "raids": raids_list,
        "upcoming_raids": upcoming_raids,
        "note": " ".join(notes),
        "attribution": f"{ARONA_ATTR} / SchaleDB" if (gacha or events or schale_raids) else ARONA_ATTR,
    }


# ================================================================== D 组
# ------------------------------------------------------------------ 9. 多维图鉴筛选
def _resolve_synonym(val: str, table: dict[str, str]) -> str | None:
    if not val:
        return ""
    k = _norm_key(val)
    if not k:
        return ""
    if k in table:
        return table[k]
    for syn, canon in table.items():
        if syn == k:
            return canon
    return None


def filter_students(
    data_dir: str,
    *,
    bullet: str = "",
    armor: str = "",
    role: str = "",
    squad: str = "",
    school: str = "",
    terrain: str = "",
    min_adapt: str = "S",
    weapon: str = "",
    limited: str = "",
    limit: int = 30,
) -> dict:
    """按攻击/护甲/职业/前锋后援/学院/地形适性/武器/限定类型毫秒级筛选学生。"""
    limit = max(1, min(int(limit or 30), 100))
    c_bullet = _resolve_synonym(bullet, _BULLET_SYNONYMS)
    c_armor = _resolve_synonym(armor, _ARMOR_SYNONYMS)
    c_role = _resolve_synonym(role, _ROLE_SYNONYMS)
    c_squad = _resolve_synonym(squad, _SQUAD_SYNONYMS)
    c_school = _resolve_synonym(school, _SCHOOL_SYNONYMS)
    c_terrain = _resolve_synonym(terrain, _TERRAIN_SYNONYMS)
    c_weapon = _resolve_synonym(weapon, _WEAPON_SYNONYMS)
    c_limited = _resolve_synonym(limited, _LIMITED_SYNONYMS)

    unknown: list[str] = []
    for fname, raw_v, parsed_v in (
        ("攻击类型", bullet, c_bullet),
        ("护甲类型", armor, c_armor),
        ("职业定位", role, c_role),
        ("前锋/后援", squad, c_squad),
        ("学院", school, c_school),
        ("地形", terrain, c_terrain),
        ("武器类型", weapon, c_weapon),
        ("获取/限定类型", limited, c_limited),
    ):
        if raw_v and parsed_v is None:
            unknown.append(f"{fname}={raw_v}")
    if unknown:
        return {
            "ok": False,
            "reason": f"无法识别的筛选条件：{', '.join(unknown)}",
            "attribution": SCHALE_ATTR,
        }

    adapt_key = (min_adapt or "S").strip().upper()
    if adapt_key not in TERRAIN_RANK_ORDER:
        return {
            "ok": False,
            "reason": f"地形适性门槛无效：{min_adapt}（支持 D/C/B/A/S/SS）",
            "attribution": SCHALE_ATTR,
        }
    min_adapt_rank = TERRAIN_RANK_ORDER[adapt_key]

    bundle = directory.load_all(data_dir)
    students_map = bundle["students"]
    loc = _safe_load(schaledb.localization, data_dir, {})

    matched: list[dict] = []
    for sid, rec in students_map.items():
        if not isinstance(rec, dict):
            continue
        if c_bullet and rec.get("BulletType") != c_bullet:
            continue
        if c_armor and rec.get("ArmorType") != c_armor:
            continue
        if c_role and rec.get("TacticRole") != c_role:
            continue
        if c_squad and rec.get("SquadType") != c_squad:
            continue
        if c_school and rec.get("School") != c_school:
            continue
        if c_weapon and str(rec.get("WeaponType") or "").upper() != c_weapon:
            continue

        # 限定类型判定（优先国服，国服未上线则按日服）
        rel = _released_flags(rec.get("IsReleased"))
        il_raw = rec.get("IsLimited")
        if isinstance(il_raw, list) and il_raw:
            lim_code = int(il_raw[2] if (rel["cn"] and len(il_raw) >= 3) else il_raw[0])
        else:
            lim_code = int(il_raw or 0)
        if c_limited:
            if c_limited == "non_limited":
                if lim_code in (1, 3):
                    continue
            elif c_limited == "any_limited":
                if lim_code not in (1, 3):
                    continue
            elif str(lim_code) != c_limited:
                continue

        lbl_base = stats_src.labels(rec, ue_tier=0)
        lbl_ue3 = stats_src.labels(rec, ue_tier=3)
        if c_terrain:
            # 若要求 SS，则按专3 强化后地形适性判定（基础最高为 S）；否则同时允许基础或专3 达到门槛
            t_grade = lbl_ue3["terrain"][c_terrain] if adapt_key == "SS" else lbl_base["terrain"][c_terrain]
            if TERRAIN_RANK_ORDER.get(t_grade, -1) < min_adapt_rank:
                continue

        _lim_map, lim_label = _limited_map(rec, loc)
        matched.append({
            "id": str(sid),
            "name": directory.display_name(data_dir, sid),
            "star": int(rec.get("StarGrade") or 0),
            "bullet": lbl_base["bullet"],
            "armor": lbl_base["armor"],
            "role": lbl_base["role"],
            "squad": lbl_base["squad"],
            "school": lbl_base["school"],
            "weapon": str(rec.get("WeaponType") or ""),
            "terrain": lbl_base["terrain"],
            "terrain_ue3": lbl_ue3["terrain"],
            "limited": lim_label,
            "released_cn": rel["cn"],
            "_sort_adapt": TERRAIN_RANK_ORDER.get(lbl_ue3["terrain"][c_terrain], 0) if c_terrain else 0,
        })

    # 排序：若按地形筛选则高适性优先；其次国服已实装 -> 初始星级降序 -> ID 升序
    matched.sort(key=lambda x: (
        -x["_sort_adapt"],
        0 if x["released_cn"] else 1,
        -x["star"],
        int(x["id"]) if x["id"].isdigit() else 999999,
    ))
    total = len(matched)
    shown_items = []
    for item in matched[:limit]:
        item.pop("_sort_adapt", None)
        shown_items.append(item)

    active_filters: dict[str, str] = {}
    if c_bullet:
        active_filters["攻击类型"] = stats_src.BULLET_LABEL.get(c_bullet, c_bullet)
    if c_armor:
        active_filters["护甲类型"] = stats_src.ARMOR_LABEL.get(c_armor, c_armor)
    if c_role:
        active_filters["职业"] = stats_src.ROLE_LABEL.get(c_role, c_role)
    if c_squad:
        active_filters["站位类型"] = "前锋" if c_squad == "Main" else "后援"
    if c_school:
        active_filters["学院"] = (loc.get("School") or {}).get(c_school) or stats_src.SCHOOL_LABEL.get(c_school, c_school)
    if c_terrain:
        active_filters["地形"] = f"{stats_src.TERRAIN_LABEL.get(c_terrain, c_terrain)}≥{adapt_key}"
    if c_weapon:
        active_filters["武器"] = c_weapon
    if c_limited:
        if c_limited == "non_limited":
            active_filters["限定类型"] = "非限定"
        elif c_limited == "any_limited":
            active_filters["限定类型"] = "全部限定/庆典"
        else:
            active_filters["限定类型"] = IS_LIMITED_LABEL.get(int(c_limited), c_limited)

    return {
        "ok": True,
        "filters": active_filters,
        "total": total,
        "shown": len(shown_items),
        "truncated": total > len(shown_items),
        "students": shown_items,
        "attribution": SCHALE_ATTR,
    }


# ------------------------------------------------------------------ 10. 双角色面板对比
def _compute_student_split(
    student: dict,
    equip_table: dict,
    students_map: dict,
    *,
    level: int,
    star: int,
    equip_tier: int,
    equip_tiers: str,
    favorite_item: bool,
    weapon_level: int | None,
    ue_tier: int,
    bond_level: int,
    potential: str | int,
    skill_level: int,
) -> tuple[dict, dict]:
    tiers = _parse_levels(equip_tiers, 3, 0, 10)
    if tiers is None:
        tiers = stats_src.default_equip_tiers(student, equip_table)
        if equip_tier:
            tiers = [max(0, min(int(equip_tier), 10))] * 3

    if isinstance(potential, int):
        pot = None if potential < 0 else potential
    else:
        parsed = _parse_levels(str(potential), 3, 0, stats_src.POTENTIAL_MAX)
        pot = None if parsed is None else {
            "MaxHP": parsed[0], "AttackPower": parsed[1], "HealPower": parsed[2],
        }

    w_lv = stats_src.WEAPON_CAP_BY_TIER[stats_src.WEAPON_TIER_MAX] if weapon_level is None else int(weapon_level)
    w_lv, eff_ue_tier = stats_src.clamp_weapon_level(w_lv, ue_tier)

    split = stats_src.compute_split(
        student,
        equip_table,
        level=level,
        star=star,
        equip_tiers=tiers,
        ue=favorite_item,
        weapon_level=w_lv,
        bond_level=bond_level,
        potential=pot,
        skill_level=skill_level,
        ue_tier=eff_ue_tier,
        students=students_map,
    )
    build_meta = {
        "level": level,
        "star": star,
        "equipment_tiers": tiers,
        "favorite_item": bool(split.get("gear")),
        "weapon_level": w_lv,
        "ue_tier": eff_ue_tier,
        "bond_level": split.get("bond", 0),
        "skill_level": split.get("skill_level", 10),
        "potential": split.get("potential", {}),
    }
    return split, build_meta


def compare_students(
    data_dir: str,
    student_a: str,
    student_b: str,
    *,
    level: int = 90,
    star: int = 5,
    equip_tier: int = 0,
    equip_tiers: str = "",
    favorite_item: bool = True,
    weapon_level: int | None = None,
    ue_tier: int = 0,
    bond_level: int = 50,
    potential: str | int = "",
    skill_level: int = 10,
) -> dict:
    """并排对比两名角色的核心基础信息与局外/局内双面板差异，并归纳核心优势项。"""
    ctx_a, err_a = _resolve_student(data_dir, student_a)
    if err_a:
        err_a["which"] = "a"
        err_a["keyword"] = student_a
        return err_a

    ctx_b, err_b = _resolve_student(data_dir, student_b)
    if err_b:
        err_b["which"] = "b"
        err_b["keyword"] = student_b
        return err_b

    level = max(1, min(int(level or 90), stats_src.REGION["student_max_level"]))
    star = max(1, min(int(star or 5), 5))
    equip_table = schaledb.equipment(data_dir)
    students_map = ctx_a["students"]

    opts = dict(
        level=level,
        star=star,
        equip_tier=equip_tier,
        equip_tiers=equip_tiers,
        favorite_item=favorite_item,
        weapon_level=weapon_level,
        ue_tier=ue_tier,
        bond_level=bond_level,
        potential=potential,
        skill_level=skill_level,
    )
    split_a, build_a = _compute_student_split(ctx_a["student"], equip_table, students_map, **opts)
    split_b, build_b = _compute_student_split(ctx_b["student"], equip_table, students_map, **opts)

    def _pack_side(ctx: dict, split: dict, build_meta: dict) -> dict:
        rec = ctx["student"]
        prof = stats_src.labels(rec, ue_tier=0)
        prof["terrain_battle"] = split["battle"]["terrain"]
        prof["weapon_type"] = str(rec.get("WeaponType") or "")
        prof["equipment_cn"] = [EQUIP_CATEGORY_CN.get(c, c) for c in (rec.get("Equipment") or [])[:3]]
        lobby_full = split["lobby"]["full"]
        battle_full = split["battle"]["full"]
        return {
            "id": ctx["sid"],
            "name": ctx["display"],
            "star_grade": int(rec.get("StarGrade") or 0),
            "profile": prof,
            "build": build_meta,
            "lobby": {stats_src.STAT_LABEL[k]: int(lobby_full[k]) for k in stats_src.DISPLAY_STATS},
            "lobby_text": {stats_src.STAT_LABEL[k]: stats_src.fmt_stat(k, lobby_full[k]) for k in stats_src.DISPLAY_STATS},
            "battle": {stats_src.STAT_LABEL[k]: int(battle_full[k]) for k in stats_src.DISPLAY_STATS},
            "battle_text": {stats_src.STAT_LABEL[k]: stats_src.fmt_stat(k, battle_full[k]) for k in stats_src.DISPLAY_STATS},
            "derived_lobby": split["lobby"]["derived"],
            "derived_battle": split["battle"]["derived"],
            "support_lobby": split["lobby"]["support_bonus"],
            "support_battle": split["battle"]["support_bonus"],
        }

    side_a = _pack_side(ctx_a, split_a, build_a)
    side_b = _pack_side(ctx_b, split_b, build_b)

    def _build_diff(panel_key: str) -> dict[str, dict]:
        full_a = split_a[panel_key]["full"]
        full_b = split_b[panel_key]["full"]
        out: dict[str, dict] = {}
        for k in stats_src.DISPLAY_STATS:
            lbl = stats_src.STAT_LABEL[k]
            va = int(full_a[k])
            vb = int(full_b[k])
            delta = va - vb
            pct = round((delta / vb) * 100.0, 2) if vb > 0 else None
            winner = "a" if delta > 0 else ("b" if delta < 0 else "tie")
            out[lbl] = {
                "key": k,
                "a": va,
                "b": vb,
                "a_text": stats_src.fmt_stat(k, va),
                "b_text": stats_src.fmt_stat(k, vb),
                "delta": delta,
                "pct": pct,
                "winner": winner,
            }
        return out

    diff_lobby = _build_diff("lobby")
    diff_battle = _build_diff("battle")

    # 归纳局内核心属性优势项（显著差异 >= 5%）
    core_keys = (
        "MaxHP", "AttackPower", "DefensePower", "HealPower",
        "AccuracyPoint", "DodgePoint", "CriticalPoint", "CriticalDamageRate",
        "StabilityPoint", "Range",
    )
    adv_a: list[str] = []
    adv_b: list[str] = []
    for k in core_keys:
        lbl = stats_src.STAT_LABEL[k]
        row = diff_battle[lbl]
        va, vb = row["a"], row["b"]
        if va == vb:
            continue
        hi, lo = (va, vb) if va > vb else (vb, va)
        rel_diff = ((hi - lo) / lo * 100.0) if lo > 0 else 100.0
        if rel_diff < 5.0:
            continue
        delta_abs = hi - lo
        delta_fmt = (
            f"+{delta_abs / 100:.0f}%"
            if k in stats_src.PERCENT_STATS and delta_abs % 100 == 0
            else (f"+{delta_abs / 100:.2f}%" if k in stats_src.PERCENT_STATS else f"+{delta_abs:,}")
        )
        pct_str = f" (+{rel_diff:.1f}%)" if lo > 0 and k not in stats_src.PERCENT_STATS else ""
        text = f"{lbl} {delta_fmt}{pct_str}"
        if va > vb:
            adv_a.append(text)
        else:
            adv_b.append(text)

    return {
        "ok": True,
        "build": {
            "level": level,
            "star": star,
            "weapon_level": build_a["weapon_level"],
            "ue_tier": build_a["ue_tier"],
            "bond_level": build_a["bond_level"],
            "skill_level": build_a["skill_level"],
            "favorite_item_requested": bool(favorite_item),
            "equip_tiers_requested": equip_tiers or (str(equip_tier) if equip_tier else "默认满档"),
        },
        "a": side_a,
        "b": side_b,
        "diff": {
            "lobby": diff_lobby,
            "battle": diff_battle,
        },
        "advantages": {
            "a": adv_a,
            "b": adv_b,
        },
        "attribution": SCHALE_ATTR,
    }
