"""指令分发层：/ba 的全部子命令分发（与 fuzzy.py 共用同一入口）。

入口为 handle_ba(plugin, event, text_override=None)。它复用插件实例上的
查询与状态方法，自己不持有状态，也不保存输出文案（文案全在 render.py）。
"""

from __future__ import annotations

import asyncio
import re

from astrbot.api.event import AstrMessageEvent

from . import directory, render, skills
from .clients import arona, bilibili

_BA_PREFIX_RE = re.compile(r"^[Bb][Aa](?:\s+|$)")
_TIER_WORDS = {
    "一档": 1, "1档": 1, "榜首": 1,
    "二档": 20001, "2档": 20001,
    "三档": 120001, "3档": 120001,
}
_SEASON_TOKEN_RE = re.compile(r"^(?:[sS](\d{1,3})|第?(\d{1,3})期)$")
_TOP_TOKEN_RE = re.compile(r"^(?:前|top)(\d{1,2})$", re.IGNORECASE)
_FRIEND_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{3,24}$")
_SERVER_LOWER_WORDS = {k.lower() for k in arona.SERVER_KEYWORDS}

_EXACT_SLOT_ALIASES = {k.lower().replace(" ", "") for k in skills.SLOT_ALIASES} | {
    "专武技能", "ns技能", "ps技能", "sub技能", "wp技能", "普攻",
}
_SLOT_NORMALIZE = {
    "专武技能": "wp",
    "ns技能": "ns",
    "ps技能": "ps",
    "sub技能": "sub",
    "wp技能": "wp",
    "普攻": "普通攻击",
}
_LEVEL_TOKEN_RE = re.compile(r"^(?:[Ll][Vv]\.?)?(\d{1,2})级?$")
_COMBINED_SLOT_LV_RE = re.compile(
    r"^(ex|ns\+|ns|ps|sub|wp|大招|被动|辅助|专武|普通技能\+|普通技能)\s*(?:[Ll][Vv]\.?)?(\d{1,2})级?$",
    re.IGNORECASE,
)


_ASSIST_NUM_CHOICES = {
    "1": 0, "①": 0, "一": 0,
    "2": 1, "②": 1, "二": 1,
    "3": 2, "③": 2, "三": 2,
    "4": 3, "④": 3, "四": 3,
    "5": 4, "⑤": 4, "五": 4,
}

_SERVER_NUM_CHOICES = {
    **_ASSIST_NUM_CHOICES,
    "6": 5, "⑥": 5, "六": 5,
    "7": 6, "⑦": 6, "七": 6,
}


def parse_assist_type_reply(text: str) -> int | None:
    """解析用户对「借哪种玩法助战」追问的回复：支持 1~5 或玩法名，未命中返回 None。"""
    clean = re.sub(r"[？?！!。．.~～、,，\s]+$", "", (text or "").strip()).strip()
    if not clean:
        return None
    bare = clean.rstrip(".．、)")
    choices = getattr(
        arona,
        "ASSIST_TYPE_CHOICES",
        ((2, "总力战（含大决战）"), (15, "战术考试"), (24, "无限制决战（制约解除）"), (11, "占领战"), (0, "全部")),
    )
    if bare in _ASSIST_NUM_CHOICES:
        idx = _ASSIST_NUM_CHOICES[bare]
        if 0 <= idx < len(choices):
            return int(choices[idx][0])
    left, atype = arona.extract_assist_type(clean)
    if atype is not None:
        for w in ("助战", "的", "类型", "吧", "啊", "呀", "谢谢", "感谢"):
            left = left.replace(w, " ")
        if not left.strip():
            return int(atype)
    return None


def parse_server_reply(
    text: str,
    choices: tuple[tuple[int, str], ...] | list | None = None,
) -> int | None:
    """解析用户对区服反问菜单的回复：支持 1~N 编号或精确区服名，歧义词或无关文本返回 None。"""
    clean = re.sub(r"[？?！!。．.~～、,，\s]+$", "", (text or "").strip()).strip()
    if not clean:
        return None
    bare = clean.rstrip(".．、)")
    opts = tuple(choices) if choices else arona.PLAYER_SERVER_CHOICES
    if bare in _SERVER_NUM_CHOICES:
        idx = _SERVER_NUM_CHOICES[bare]
        if 0 <= idx < len(opts):
            return int(opts[idx][0])
        return None
    intent = arona.parse_server_intent(clean)
    if intent["ambiguous"] or intent["server_id"] is None:
        return None
    left = intent["rest"]
    for w in ("服务器", "区服", "区", "的", "是", "吧", "啊", "呀", "谢谢", "感谢", "查", "看看", "帮我"):
        left = left.replace(w, " ")
    left = re.sub(r"[\(（\)）/／\s]+", "", left)
    if not left:
        return int(intent["server_id"])
    return None


def _is_pure_ambiguous_intl(text: str) -> bool:
    """判断消息是否为纯歧义国际服回复（如在 7 项菜单后仍回「国际服」），便于细化为 5 子服反问。"""
    clean = re.sub(r"[？?！!。．.~～、,，\s]+$", "", (text or "").strip()).strip()
    if not clean:
        return False
    intent = arona.parse_server_intent(clean)
    if not intent["ambiguous"]:
        return False
    left = intent["rest"]
    for w in ("服务器", "区服", "区", "的", "是", "吧", "啊", "呀", "谢谢", "感谢"):
        left = left.replace(w, " ")
    return not re.sub(r"[\(（\)）/／\s]+", "", left)


def match_pending_reply(plugin, umo: str, text: str) -> tuple[str, dict, int] | None:
    """检查同会话未过期的追问状态（好友码区服 / 助战国际子服 / 助战玩法），按最近写入优先匹配。"""
    p_player = plugin._pending_player_get(umo) if hasattr(plugin, "_pending_player_get") else None
    p_assist = plugin._pending_assist_get(umo) if hasattr(plugin, "_pending_assist_get") else None
    candidates: list[tuple[float, str, dict]] = []
    if p_player:
        candidates.append((float(p_player.get("ts") or 0.0), "player", p_player))
    if p_assist:
        candidates.append((float(p_assist.get("ts") or 0.0), "assist", p_assist))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)

    for _ts, which, st in candidates:
        if which == "player":
            choices = st.get("choices") or (
                arona.INTL_SERVER_CHOICES if st.get("kind") == "intl" else arona.PLAYER_SERVER_CHOICES
            )
            chosen_srv = parse_server_reply(text, choices)
            if chosen_srv is not None:
                popped = plugin._pending_player_pop(umo)
                if popped:
                    return ("player_server", popped, int(chosen_srv))
            if _is_pure_ambiguous_intl(text):
                updated = {**st, "kind": "intl", "choices": arona.INTL_SERVER_CHOICES}
                if hasattr(plugin, "_pending_player_set"):
                    plugin._pending_player_set(umo, updated)
                return ("player_ask_intl", updated, 0)
        else:
            awaiting = st.get("awaiting") or "type"
            if awaiting == "server":
                choices = st.get("choices") or arona.INTL_SERVER_CHOICES
                chosen_srv = parse_server_reply(text, choices)
                if chosen_srv is not None:
                    popped = plugin._pending_assist_pop(umo)
                    if popped:
                        return ("assist_server", popped, int(chosen_srv))
                if _is_pure_ambiguous_intl(text):
                    return ("assist_ask_intl", st, 0)
            else:
                chosen_type = parse_assist_type_reply(text)
                if chosen_type is not None:
                    popped = plugin._pending_assist_pop(umo)
                    if popped:
                        return ("assist_type", popped, int(chosen_type))
    return None


async def execute_pending_reply(plugin, event: AstrMessageEvent, matched: tuple[str, dict, int]):
    """消费已命中的追问回复并执行续查（或衔接下一级追问）。"""
    kind, pending, chosen = matched
    umo = event.unified_msg_origin

    if kind == "player_ask_intl":
        yield event.plain_result(
            render.player_ask_server(
                str(pending.get("code") or ""),
                kind="intl",
                choices=pending.get("choices") or arona.INTL_SERVER_CHOICES,
                refresh=bool(pending.get("refresh")),
            )
        )
        return

    if kind == "assist_ask_intl":
        yield event.plain_result(
            render.assist_ask_server(
                str(pending.get("name") or ""),
                pending.get("choices") or arona.INTL_SERVER_CHOICES,
            )
        )
        return

    if kind == "player_server":
        code = str(pending.get("code") or "").strip()
        want_refresh = bool(pending.get("refresh"))
        if want_refresh:
            res = await plugin._refresh_friend(code, int(chosen))
            if not res.get("ok"):
                yield event.plain_result(render.raid_failed(res.get("reason")))
                return
            yield event.plain_result(render.player_detail(res, plugin._name_of, refreshed=True))
            return
        res = await plugin._player_info(code, int(chosen))
        if not res.get("ok"):
            yield event.plain_result(render.raid_failed(res.get("reason")))
            return
        yield event.plain_result(
            render.player_detail(res, plugin._name_of, rank_res=res.get("rank_info"))
        )
        return

    if kind == "assist_server":
        atype = pending.get("echelon_type")
        if atype is None:
            ask_type = plugin._assist_ask_type() if hasattr(plugin, "_assist_ask_type") else True
            if ask_type and hasattr(plugin, "_pending_assist_set"):
                plugin._pending_assist_set(umo, {
                    "awaiting": "type",
                    "sid": int(pending["sid"]),
                    "name": pending["name"],
                    "server": int(chosen),
                    "filters": pending.get("filters") or {},
                })
                yield event.plain_result(render.assist_ask_type(pending["name"]))
                return
            atype = getattr(arona, "DEFAULT_ASSIST_TYPE", 2)
        st = {
            "sid": int(pending["sid"]),
            "name": pending["name"],
            "server": int(chosen),
            "echelon_type": int(atype),
            "filters": pending.get("filters") or {},
            "page": 1,
            "total_pages": 1,
        }
        try:
            res, new_st = await plugin._assist_page(st, 1)
            plugin._state_set(umo, new_st)
            yield event.plain_result(render.assist_page(res, arona.ASSIST_PAGE_SIZE))
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"查询失败：{exc}")
        return

    if kind == "assist_type":
        st = {**pending, "echelon_type": int(chosen), "page": 1, "total_pages": 1}
        st.pop("awaiting", None)
        st.pop("choices", None)
        try:
            res, new_st = await plugin._assist_page(st, 1)
            plugin._state_set(umo, new_st)
            yield event.plain_result(render.assist_page(res, arona.ASSIST_PAGE_SIZE))
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"查询失败：{exc}")
        return


def parse_assist_query(text: str) -> tuple[str, dict]:
    """从自由文本里拆出练度下限、好友数上限与剩余的学生名。

    支持（任意顺序、可任意组合）：
        5星 / 5★            -> min_star
        Lv90 / 90级         -> min_level
        专2 / 专武2          -> min_weapon_star
        EX5                 -> min_ex_level
        好友<=40 / 好友≤35 / 好友数<=40 / 好友40 / 好友数40以下 -> max_friend_count=40
        好友<40 / 好友小于40                                   -> max_friend_count=39
        好友不限 / 不限好友 / 满好友                            -> max_friend_count=0（显式不限）

    练度过滤都是「至少」语义，好友数是「至多（≤）」语义。
    """
    t = text or ""
    out: dict = {}

    m = re.search(r"(?:不限好友数?|好友数?不限|包含满好友|含满好友|满好友)", t)
    if m:
        out["max_friend_count"] = 0
        t = t.replace(m.group(0), " ")
    else:
        m = re.search(r"好友数?\s*(?:<|＜|小于|少于|低于)\s*(\d{1,2})\s*(?:人|个)?", t)
        if m:
            out["max_friend_count"] = max(0, int(m.group(1)) - 1)
            t = t.replace(m.group(0), " ")
        else:
            m = re.search(r"好友数?\s*(?:<=|≤|不超过|不大于|最多|上限)?\s*(\d{1,2})\s*(?:人|个)?(?:以下|以内)?", t)
            if not m:
                m = re.search(r"(\d{1,2})\s*(?:个|名)?好友(?:以下|以内)", t)
            if m:
                out["max_friend_count"] = max(0, min(int(m.group(1)), 50))
                t = t.replace(m.group(0), " ")

    m = re.search(r"(\d)\s*[星★]", t)
    if m:
        out["min_star"] = int(m.group(1))
        t = t.replace(m.group(0), " ")

    m = re.search(r"[Ll][Vv]\.?\s*(\d{1,3})", t)
    if m:
        out["min_level"] = int(m.group(1))
        t = t.replace(m.group(0), " ")
    else:
        m = re.search(r"(\d{1,3})\s*级", t)
        if m:
            out["min_level"] = int(m.group(1))
            t = t.replace(m.group(0), " ")

    m = re.search(r"专(?:武)?\s*(\d)", t)
    if m:
        out["min_weapon_star"] = int(m.group(1))
        t = t.replace(m.group(0), " ")

    m = re.search(r"[Ee][Xx]\s*(\d)", t)
    if m:
        out["min_ex_level"] = int(m.group(1))
        t = t.replace(m.group(0), " ")

    return " ".join(t.split()), out


def parse_stats_query(text: str) -> tuple[str, dict]:
    """从「面板」参数里拆出口径：Lv90 / 5星 / T10 / 能力解放25 / 无爱用品 / 无专武。

    未给出的项不放进 opts，由插件默认口径决定（Lv90、5★、专4/武器60、T10/T10/T10、
    爱用品有即计入、好感吃满含皮肤、能力解放25、技能10）。
    """
    t = text or ""
    out: dict = {}

    m = re.search(r"[Ll][Vv]\.?\s*(\d{1,3})", t)
    if not m:
        m = re.search(r"(\d{1,3})\s*级", t)
    if m:
        out["level"] = max(1, min(int(m.group(1)), 90))
        t = t.replace(m.group(0), " ")

    m = re.search(r"(\d)\s*[星★]", t)
    if m:
        out["star"] = max(1, min(int(m.group(1)), 5))
        t = t.replace(m.group(0), " ")

    m = re.search(r"\b[Tt]\s*(\d{1,2})\b", t)
    if m:
        out["equip_tier"] = max(1, min(int(m.group(1)), 10))
        t = t.replace(m.group(0), " ")

    m = re.search(r"能力解放\s*([\d/]{1,15})", t)
    if m:
        out["potential"] = m.group(1)
        t = t.replace(m.group(0), " ")

    m = re.search(r"装备\s*([\d/]{1,15})", t)
    if m:
        out["equip_tiers"] = m.group(1)
        t = t.replace(m.group(0), " ")

    m = re.search(r"好感\s*(\d{1,4})", t)
    if m:
        # 好感等级本身可以很高（实用上限约 400），面板加成另有星级上限，这里只做合理性夹取
        out["bond_level"] = max(0, min(int(m.group(1)), 999))
        t = t.replace(m.group(0), " ")

    m = re.search(r"技能\s*(\d{1,2})", t)
    if m:
        out["skill_level"] = max(1, min(int(m.group(1)), 10))
        t = t.replace(m.group(0), " ")

    m = re.search(r"武器\s*(\d{1,3})", t)
    if m:
        out["weapon_level"] = max(0, min(int(m.group(1)), 90))
        t = t.replace(m.group(0), " ")

    # 专精阶位决定武器等级上限（专1=30 … 专4=60），不直接改面板
    m = re.search(r"专(?:精)?\s*([1-4])", t)
    if m:
        out["ue_tier"] = int(m.group(1))
        t = t.replace(m.group(0), " ")

    if "满级" in t:
        out.setdefault("level", 90)
        t = t.replace("满级", " ")

    for pat in (r"技能全满", r"全满", r"满配"):
        t = re.sub(pat, " ", t)

    for word in ("无爱用品", "不带爱用品"):
        if word in t:
            out["favorite_item"] = False
            t = t.replace(word, " ")

    for word in ("无专武", "不带专武"):
        if word in t:
            out["weapon_level"] = 0
            out["ue_tier"] = 0
            t = t.replace(word, " ")

    return " ".join(t.split()), out


def parse_skill_query(parts: list[str]) -> tuple[str, str, int | None]:
    """从 `/ba` 默认分支参数里解析 (角色名, 技能槽位, 技能等级)。

    支持带空格英文名（如 `Swimsuit Hoshino ex`、`Hoshino (Swimsuit)`、`Hoshino (Swimsuit) ex 3`）：
    优先从尾部剥离合法等级（1~10）与精确匹配的技能槽位，剩余拼回完整角色名。
    """
    tokens = [p for p in (parts or []) if p]
    if not tokens:
        return "", "", None

    skill = ""
    level: int | None = None

    if len(tokens) >= 2:
        m_lv = _LEVEL_TOKEN_RE.match(tokens[-1])
        if m_lv:
            lv = int(m_lv.group(1))
            if 1 <= lv <= 10:
                level = lv
                tokens.pop()

    if len(tokens) >= 2:
        tail_key = tokens[-1].lower().replace(" ", "")
        if tail_key in _EXACT_SLOT_ALIASES:
            skill = _SLOT_NORMALIZE.get(tail_key, tokens[-1])
            tokens.pop()
        elif level is None:
            m_comb = _COMBINED_SLOT_LV_RE.match(tokens[-1])
            if m_comb:
                lv = int(m_comb.group(2))
                if 1 <= lv <= 10:
                    raw_sk = m_comb.group(1).lower()
                    skill = _SLOT_NORMALIZE.get(raw_sk, raw_sk)
                    level = lv
                    tokens.pop()

    if skill and level is None and len(tokens) >= 2:
        m_lv = _LEVEL_TOKEN_RE.match(tokens[-1])
        if m_lv:
            lv = int(m_lv.group(1))
            if 1 <= lv <= 10:
                level = lv
                tokens.pop()

    return " ".join(tokens), skill, level


def parse_raid_args(parts: list[str]) -> tuple[int, int | None, int, int]:
    """解析总力战 / 大决战参数，返回 (server_id, season, tier, top_n)。"""
    rest, srv = arona.extract_server(" ".join(parts))
    sid = srv or 1
    season: int | None = None
    tier = 1
    top_n = 3
    for p in rest.split():
        if p in _TIER_WORDS:
            tier = _TIER_WORDS[p]
            continue
        m_top = _TOP_TOKEN_RE.match(p)
        if m_top:
            top_n = max(1, min(int(m_top.group(1)), 10))
            continue
        m_sea = _SEASON_TOKEN_RE.match(p)
        if m_sea:
            season = int(m_sea.group(1) or m_sea.group(2))
            continue
        if p.isdigit():
            val = int(p)
            if val >= 1000:
                tier = val
            elif val >= 1 and season is None:
                season = val
    return sid, season, tier, top_n


_FILTER_BULLET = {
    "爆炸": "爆炸", "爆发": "爆炸", "红": "爆炸", "红攻": "爆炸", "explosion": "爆炸",
    "贯通": "贯通", "黄": "贯通", "黄攻": "贯通", "pierce": "贯通",
    "神秘": "神秘", "蓝": "神秘", "蓝攻": "神秘", "mystic": "神秘",
    "振动": "振动", "紫": "振动", "紫攻": "振动", "sonic": "振动",
}
_FILTER_ARMOR = {
    "轻型护甲": "轻型护甲", "轻甲": "轻型护甲", "轻装": "轻型护甲", "红甲": "轻型护甲", "light": "轻型护甲", "lightarmor": "轻型护甲",
    "重型装甲": "重型装甲", "重甲": "重型装甲", "重装": "重型装甲", "黄甲": "重型装甲", "heavy": "重型装甲", "heavyarmor": "重型装甲",
    "特殊装甲": "特殊装甲", "特甲": "特殊装甲", "蓝甲": "特殊装甲", "unarmed": "特殊装甲", "special": "特殊装甲",
    "弹性装甲": "弹性装甲", "弹甲": "弹性装甲", "紫甲": "弹性装甲", "elastic": "弹性装甲", "elasticarmor": "弹性装甲",
    "复合装甲": "复合装甲", "复合甲": "复合装甲", "composite": "复合装甲", "compositearmor": "复合装甲",
}
_FILTER_ROLE = {
    "输出": "输出", "打手": "输出", "dps": "输出", "damagedealer": "输出",
    "坦克": "坦克", "肉盾": "坦克", "tank": "坦克", "tanker": "坦克",
    "治疗": "治疗", "奶妈": "治疗", "奶": "治疗", "healer": "治疗",
    "辅助": "辅助", "拐": "辅助", "supporter": "辅助",
    "战术支援": "战术支援", "载具": "战术支援", "vehicle": "战术支援", "ts": "战术支援",
}
_FILTER_SQUAD = {
    "前锋": "前锋", "前排学生": "前锋", "主战": "前锋", "striker": "前锋", "main": "前锋",
    "后援": "后援", "支援": "后援", "后排学生": "后援", "special": "后援", "support": "后援",
}
_FILTER_TERRAIN = {
    "市区": "市区", "街区": "市区", "街道": "市区", "street": "市区",
    "室外": "室外", "野外": "室外", "户外": "室外", "outdoor": "室外",
    "室内": "室内", "屋内": "室内", "indoor": "室内",
}
_FILTER_ADAPT = {"ss": "SS", "s": "S", "a": "A", "b": "B", "c": "C", "d": "D"}
_FILTER_SCHOOLS = {
    "阿拜多斯": "阿拜多斯", "abydos": "阿拜多斯",
    "阿里乌斯": "阿里乌斯", "arius": "阿里乌斯",
    "格黑娜": "格黑娜", "gehenna": "格黑娜",
    "百鬼夜行": "百鬼夜行", "百鬼": "百鬼夜行", "hyakkiyako": "百鬼夜行",
    "千年": "千年", "千禧年": "千年", "millennium": "千年",
    "红冬": "红冬", "redwinter": "红冬",
    "山海经": "山海经", "shanhaijing": "山海经",
    "srt": "SRT",
    "三一": "三一", "圣三一": "三一", "trinity": "三一",
    "瓦尔基里": "瓦尔基里", "valkyrie": "瓦尔基里",
    "常盘台": "常盘台", "tokiwadai": "常盘台",
    "栅川": "栅川", "sakugawa": "栅川",
    "高原众": "高原众", "highlander": "高原众",
    "狂猎": "狂猎", "wildhunt": "狂猎",
    "奥德赛": "奥德赛", "odyssey": "奥德赛",
    "其他": "其他", "etc": "其他",
    "联动": "联动", "collab": "联动",
}
_FILTER_WEAPONS = {"ar", "smg", "sr", "sg", "hg", "mg", "gl", "rl", "mt", "rg", "ft"}
_FILTER_LIMITED = {
    "限定": "限定", "limited": "限定",
    "常驻": "常驻", "regular": "常驻", "permanent": "常驻",
    "fes": "FES", "周年": "FES", "unique": "FES",
    "活动": "活动", "赠送": "活动", "event": "活动",
    "档案": "档案招募", "档案招募": "档案招募",
}


def parse_filter_query(parts: list[str]) -> dict:
    """把 `/ba 筛选 神秘 室内 SS 输出` 这类自由条件拆成 wiki_queries.filter_students 参数。"""
    opts: dict = {}
    for raw in parts:
        tok = raw.strip()
        if not tok:
            continue
        if "=" in tok:
            k, v = tok.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k in ("bullet", "armor", "role", "squad", "school", "terrain", "min_adapt", "weapon", "limited"):
                opts[k] = v
                continue
            if k == "limit" and v.isdigit():
                opts["limit"] = max(1, min(int(v), 60))
                continue
        low = tok.lower()
        if low in _FILTER_BULLET:
            opts["bullet"] = _FILTER_BULLET[low]
        elif low in _FILTER_ARMOR:
            opts["armor"] = _FILTER_ARMOR[low]
        elif low in _FILTER_ROLE:
            opts["role"] = _FILTER_ROLE[low]
        elif low in _FILTER_SQUAD:
            opts["squad"] = _FILTER_SQUAD[low]
        elif low in _FILTER_TERRAIN:
            opts["terrain"] = _FILTER_TERRAIN[low]
        elif low in _FILTER_ADAPT:
            opts["min_adapt"] = _FILTER_ADAPT[low]
        elif low in _FILTER_SCHOOLS:
            opts["school"] = _FILTER_SCHOOLS[low]
        elif low in _FILTER_WEAPONS:
            opts["weapon"] = low.upper()
        elif low in _FILTER_LIMITED:
            opts["limited"] = _FILTER_LIMITED[low]
        elif tok.isdigit():
            opts["limit"] = max(1, min(int(tok), 60))
    return opts


def parse_compare_query(parts: list[str], data_dir: str = "") -> tuple[str, str, dict]:
    """解析 `/ba 对比 <角色A> <角色B> [面板参数]`，支持带空格英文名。"""
    rest, opts = parse_stats_query(" ".join(parts))
    rest = rest.strip()
    if not rest:
        return "", "", opts

    for sep in (r"\s+[vV][sS]\s+", r"\s*/\s*", r"\s+(?:和|与|跟)\s+"):
        segs = re.split(sep, rest, maxsplit=1)
        if len(segs) == 2 and segs[0].strip() and segs[1].strip():
            return segs[0].strip(), segs[1].strip(), opts

    toks = rest.split()
    if len(toks) < 2:
        return rest, "", opts
    if len(toks) == 2:
        return toks[0], toks[1], opts

    if data_dir:
        for i in range(1, len(toks)):
            a = " ".join(toks[:i])
            b = " ".join(toks[i:])
            try:
                if directory.resolve(data_dir, a).get("ok") and directory.resolve(data_dir, b).get("ok"):
                    return a, b, opts
            except Exception:  # noqa: BLE001
                break
    return toks[0], " ".join(toks[1:]), opts


def parse_player_intent(parts: list[str]) -> tuple[str, dict]:
    """安全解析 `(friend_code, server_intent)`，避免区服匹配误删好友码中的字母，并区分精确/歧义/缺失区服。"""
    code = ""
    rest: list[str] = []
    for p in parts:
        if not code and p.lower() not in _SERVER_LOWER_WORDS and _FRIEND_CODE_RE.match(p):
            code = p
        else:
            rest.append(p)
    intent = arona.parse_server_intent(" ".join(rest))
    return code, intent


def parse_player_args(parts: list[str]) -> tuple[str, int]:
    """安全解析 `(friend_code, server_id)`（向后兼容旧签名），避免区服匹配误删好友码中的字母。"""
    code, intent = parse_player_intent(parts)
    if intent["server_id"] is not None:
        return code, int(intent["server_id"])
    if intent["ambiguous"] and intent["kind"] == "intl":
        return code, 5
    return code, 1


def is_event_admin(event) -> bool:
    """检查事件发送者是否为管理员（fail-closed：无 is_admin 方法或异常时返回 False）。"""
    fn = getattr(event, "is_admin", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:  # noqa: BLE001
            return False
    return False


async def handle_ba_skill_default(plugin, event: AstrMessageEvent, text: str):
    """仅执行默认技能查询路径（供 `/ba 技能` 与 `/ba <角色> [槽位] [等级]` 低优先级兜底使用）。"""
    parts = (text or "").strip().split()
    if not parts:
        yield event.plain_result(render.skill_usage())
        return
    keyword, skill, level = parse_skill_query(parts)
    result = await plugin._query(keyword, skill, level)
    if not result.get("ok"):
        yield event.plain_result(
            render.skill_not_found(result.get("reason", "未知原因"), result.get("suggest"))
        )
        return
    yield event.plain_result(render.skill_text(result))


async def handle_ba(
    plugin,
    event: AstrMessageEvent,
    text_override: str | None = None,
    *,
    admin_verified: bool = False,
):
    """把一条 /ba 指令（或泛指令翻译后的子命令）转成回复消息（async generator）。"""
    raw = event.message_str if text_override is None else text_override
    text = (raw or "").strip()
    if text_override is None and _BA_PREFIX_RE.match(text):
        text = text[2:].strip()
    parts = text.split()
    if not parts:
        yield event.plain_result(render.main_help())
        return

    head = parts[0]
    head_low = head.lower()

    if head_low in ("帮助", "help", "?"):
        yield event.plain_result(render.main_help())
        return

    # 显式技能子指令：/ba 技能 <角色> [槽位] [等级]
    if head_low in ("技能", "skill", "skills"):
        if not parts[1:]:
            yield event.plain_result(render.skill_usage())
            return
        async for item in handle_ba_skill_default(plugin, event, " ".join(parts[1:])):
            yield item
        return

    # [管理员] 字体：检查/修复文本转图片用的 CJK 字体
    if head_low in ("字体", "font", "字体修复"):
        if not admin_verified and not is_event_admin(event):
            yield event.plain_result(render.admin_only("字体"))
            return
        from .sources import font as font_src

        want_fix = any(p.lower() in ("修复", "下载", "fix", "download", "install") for p in parts[1:]) or head == "字体修复"
        mirror_prefix = plugin._font_mirror_prefix() if hasattr(plugin, "_font_mirror_prefix") else ""
        try:
            res = await asyncio.to_thread(
                font_src.ensure,
                getattr(plugin, "font_dir", plugin.data_dir),
                want_fix,
                None,
                mirror_prefix=mirror_prefix,
            )
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"字体检查失败：{exc}")
            return
        yield event.plain_result(render.font_report(res))
        return

    # [管理员] 卡片状态：查看 SQLite 综合卡片预生成进度
    if head_low in ("卡片状态", "card_status", "图鉴状态"):
        if not admin_verified and not is_event_admin(event):
            yield event.plain_result(render.admin_only("卡片状态"))
            return
        res = await plugin._card_store_status()
        if not res.get("ok", True) and res.get("reason"):
            yield event.plain_result(render.card_failed(res))
            return
        yield event.plain_result(render.card_store_status(res))
        return

    # [管理员] 卡片预生成：触发增量/全量预构建或停止任务
    if head_low in ("卡片预生成", "card_prebuild", "预生成卡片"):
        if not admin_verified and not is_event_admin(event):
            yield event.plain_result(render.admin_only("卡片预生成"))
            return
        rest_low = {p.lower() for p in parts[1:]}
        if rest_low & {"停止", "取消", "stop", "cancel"}:
            stop_fn = getattr(plugin, "_stop_card_prebuild", None)
            stopped = bool(stop_fn()) if callable(stop_fn) else False
            if stopped:
                yield event.plain_result("已发送停止信号，正在优雅中止后台综合卡片预构建任务。")
            else:
                yield event.plain_result("当前没有正在运行的后台综合卡片预构建任务。")
            return
        want_force = bool(rest_low & {"强制", "全量", "重绘", "force"})
        task = plugin._kick_card_prebuild(force=want_force, delay=0.0)
        if task is None:
            yield event.plain_result("后台预生成未能启动（当前没有可用事件循环）。")
        else:
            mode_s = "全量强制重绘" if want_force else "增量预构建"
            scope_s = "将重绘全部角色" if want_force else "仅处理新增/数据变动角色"
            yield event.plain_result(
                f"已启动综合卡片后台{mode_s}（{scope_s}），"
                "稍后可发 /ba 卡片状态 查看进度。"
            )
        return

    # [管理员] 卡片重绘：强制重绘单张角色综合卡片
    if head_low in ("卡片重绘", "重绘卡片", "card_rebuild"):
        if not admin_verified and not is_event_admin(event):
            yield event.plain_result(render.admin_only("卡片重绘"))
            return
        kw = " ".join(parts[1:]).strip()
        if not kw:
            yield event.plain_result(render.card_rebuild_usage())
            return
        res = await plugin._student_card(kw, force=True)
        if not res.get("ok"):
            yield event.plain_result(render.card_failed(res))
            return
        path = res.get("image_path") or ""
        if path:
            yield event.image_result(path)
        yield event.plain_result(render.card_rebuild_caption(res))
        return

    # [管理员] 清缓存：按目标清理进程内存 / 查询 / 会话 / 图标素材 / 测评图缓存
    if head_low in ("清缓存", "清理缓存", "clear_cache"):
        if not admin_verified and not is_event_admin(event):
            yield event.plain_result(render.admin_only("清缓存"))
            return
        target_arg = " ".join(parts[1:]).strip().lower()
        target_map = {
            "": "memory",
            "内存": "memory",
            "缓存": "memory",
            "memory": "memory",
            "cache": "memory",
            "查询": "query",
            "arona": "query",
            "b站": "query",
            "bilibili": "query",
            "query": "query",
            "会话": "sessions",
            "翻页": "sessions",
            "session": "sessions",
            "sessions": "sessions",
            "素材": "card_assets",
            "图标": "card_assets",
            "图标素材": "card_assets",
            "assets": "card_assets",
            "card_assets": "card_assets",
            "测评图": "review_images",
            "测评缓存": "review_images",
            "测评": "review_images",
            "review": "review_images",
            "review_images": "review_images",
            "全部": "all",
            "全量": "all",
            "all": "all",
        }
        target = target_map.get(target_arg)
        if target is None:
            yield event.plain_result(render.cache_clear_usage())
            return
        clear_fn = getattr(plugin, "_clear_caches", None)
        if callable(clear_fn):
            res = await clear_fn(target)
            if not res.get("ok"):
                yield event.plain_result(f"清理缓存失败：{res.get('reason') or '未知错误'}")
                return
            yield event.plain_result(render.cache_clear_report(res))
            return
        refresh_fn = getattr(plugin, "_refresh_all_data", None)
        if callable(refresh_fn):
            res = await refresh_fn(cache_only=True, force=False)
            yield event.plain_result(render.refresh_data_report(res))
            return
        yield event.plain_result("当前插件实例不支持缓存清理接口。")
        return

    # [管理员] 刷新数据
    if head_low in ("刷新数据", "reload_data", "同步数据"):
        if not admin_verified and not is_event_admin(event):
            yield event.plain_result(render.admin_only("刷新数据"))
            return
        rest_low = {p.lower() for p in parts[1:]}
        cache_only = bool(rest_low & {"缓存", "清缓存", "cache"})
        want_force = bool(rest_low & {"强制", "全量", "force"})
        refresh_fn = getattr(plugin, "_refresh_all_data", None)
        if not callable(refresh_fn):
            yield event.plain_result("当前插件实例不支持数据刷新接口。")
            return
        res = await refresh_fn(cache_only=cache_only, force=want_force)
        yield event.plain_result(render.refresh_data_report(res))
        return

    # 综合卡片：高清 PNG 长图（兼容旧写法 /ba 卡片 状态、/ba 卡片 预生成，带管理员守卫防绕过）
    if head_low in ("卡片", "图鉴", "card"):
        rest_parts = parts[1:]
        if not rest_parts:
            yield event.plain_result(render.card_usage())
            return
        sub0 = rest_parts[0].lower()
        if sub0 in ("状态", "进度", "status"):
            if not admin_verified and not is_event_admin(event):
                yield event.plain_result(render.admin_only("卡片状态"))
                return
            res = await plugin._card_store_status()
            if not res.get("ok", True) and res.get("reason"):
                yield event.plain_result(render.card_failed(res))
                return
            yield event.plain_result(render.card_store_status(res))
            return
        if sub0 in ("预生成", "预构建", "全量生成", "prebuild"):
            if not admin_verified and not is_event_admin(event):
                yield event.plain_result(render.admin_only("卡片预生成"))
                return
            rest_low = {p.lower() for p in rest_parts[1:]}
            if rest_low & {"停止", "取消", "stop", "cancel"}:
                stop_fn = getattr(plugin, "_stop_card_prebuild", None)
                stopped = bool(stop_fn()) if callable(stop_fn) else False
                yield event.plain_result(
                    "已发送停止信号，正在优雅中止后台综合卡片预构建任务。"
                    if stopped
                    else "当前没有正在运行的后台综合卡片预构建任务。"
                )
                return
            want_force = bool(rest_low & {"强制", "全量", "重绘", "force"})
            task = plugin._kick_card_prebuild(force=want_force, delay=0.0)
            if task is None:
                yield event.plain_result("后台预生成未能启动（当前没有可用事件循环）。")
            else:
                mode_s = "全量强制重绘" if want_force else "增量预构建"
                yield event.plain_result(
                    f"已启动综合卡片后台{mode_s}（{'将重绘全部角色' if want_force else '仅处理新增/数据变动角色'}），"
                    "稍后可发 /ba 卡片状态 查看进度。"
                )
            return

        force = False
        cleaned: list[str] = []
        for p in rest_parts:
            if p.lower() in ("重绘", "刷新", "强制", "force", "refresh"):
                force = True
            else:
                cleaned.append(p)
        if force and not admin_verified and not is_event_admin(event):
            yield event.plain_result(render.admin_only("卡片重绘"))
            return
        kw = " ".join(cleaned).strip()
        if not kw:
            yield event.plain_result(render.card_usage())
            return
        res = await plugin._student_card(kw, force=force)
        if not res.get("ok"):
            yield event.plain_result(render.card_failed(res))
            return
        path = res.get("image_path") or ""
        if path:
            yield event.image_result(path)
        else:
            yield event.plain_result(render.card_failed({"reason": "卡片生成结果缺少图片路径"}))
        return

    # 借学生模式：先解析精确/歧义区服 -> 再拆玩法类型 -> 再拆练度与好友数上限；
    # 命中歧义「国际服」0 请求先反问 5 个国际子服；缺失玩法且开启追问则暂存追问
    if head_low in ("借", "助战", "assist"):
        srv_intent = arona.parse_server_intent(" ".join(parts[1:]))
        rest = srv_intent["rest"]
        srv = srv_intent["server_id"]
        rest, atype = arona.extract_assist_type(rest)
        kw, filt = parse_assist_query(rest)
        if not kw:
            yield event.plain_result(render.assist_usage())
            return
        if "max_friend_count" in filt:
            if not filt["max_friend_count"]:
                filt.pop("max_friend_count", None)
        else:
            default_mf = plugin._default_max_friends() if hasattr(plugin, "_default_max_friends") else 45
            if default_mf > 0:
                filt["max_friend_count"] = default_mf
        stu, err = await plugin._resolve_student(kw)
        if err:
            yield event.plain_result(err)
            return

        umo = event.unified_msg_origin
        if srv_intent["ambiguous"]:
            choices = srv_intent["choices"] or arona.INTL_SERVER_CHOICES
            if hasattr(plugin, "_pending_assist_set"):
                plugin._pending_assist_set(umo, {
                    "awaiting": "server",
                    "choices": choices,
                    "sid": int(stu["id"]),
                    "name": stu["name"],
                    "server": None,
                    "echelon_type": int(atype) if atype is not None else None,
                    "filters": filt,
                })
            yield event.plain_result(render.assist_ask_server(stu["name"], choices))
            return

        if atype is None:
            ask_type = plugin._assist_ask_type() if hasattr(plugin, "_assist_ask_type") else True
            if ask_type and hasattr(plugin, "_pending_assist_set"):
                plugin._pending_assist_set(umo, {
                    "awaiting": "type",
                    "sid": int(stu["id"]),
                    "name": stu["name"],
                    "server": srv or 1,
                    "filters": filt,
                })
                yield event.plain_result(render.assist_ask_type(stu["name"]))
                return
            atype = getattr(arona, "DEFAULT_ASSIST_TYPE", 2)
        elif hasattr(plugin, "_pending_assist_pop"):
            plugin._pending_assist_pop(umo)

        st = {
            "sid": int(stu["id"]), "name": stu["name"], "server": srv or 1,
            "echelon_type": int(atype), "filters": filt, "page": 1, "total_pages": 1,
        }
        try:
            res, new_st = await plugin._assist_page(st, 1)
            plugin._state_set(umo, new_st)
            yield event.plain_result(render.assist_page(res, arona.ASSIST_PAGE_SIZE))
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"查询失败：{exc}")
        return

    # 面板：角色自身数值（支持 /ba 面板、/ba 局外面板、/ba 局内面板）
    if head_low in ("面板", "局外面板", "局内面板", "属性", "数值", "stats", "stat"):
        mode = "both"
        if head == "局外面板":
            mode = "lobby"
        elif head == "局内面板":
            mode = "battle"
        kw, opts = parse_stats_query(" ".join(parts[1:]))
        if not kw:
            yield event.plain_result(render.stats_usage())
            return
        res = await plugin._stats(kw, mode=mode, **opts)
        if not res.get("ok"):
            yield event.plain_result(render.skill_not_found(res.get("reason"), res.get("suggest")))
            return
        yield event.plain_result(render.stats_text(res))
        return

    # 翻页
    if head_low in ("下页", "下一页", "next", "上页", "上一页", "prev"):
        umo = event.unified_msg_origin
        st = plugin._state_get(umo)
        if not st:
            yield event.plain_result(render.no_page_state())
            return
        delta = -1 if head_low in ("上页", "上一页", "prev") else 1
        cur = int(st.get("page") or 1)
        tp = int(st.get("total_pages") or 1)
        target = cur + delta
        if target < 1 or target > tp:
            yield event.plain_result(render.page_edge(delta, tp))
            return
        try:
            res, new_st = await plugin._assist_page(st, target)
            plugin._state_set(umo, new_st)
            yield event.plain_result(render.assist_page(res, arona.ASSIST_PAGE_SIZE))
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"翻页失败：{exc}")
        return

    # 总力战综合查询：Boss、档线、各难度人数与榜首配队
    if head_low in ("总力战", "总力", "total", "ta"):
        sid, season, tier, top_n = parse_raid_args(parts[1:])
        res = await plugin._total_assault(sid, season, top_n, tier)
        if not res.get("ok"):
            yield event.plain_result(render.raid_failed(res.get("reason")))
            return
        yield event.plain_result(render.total_assault_summary(res, plugin._name_of))
        return

    # 大决战榜单模式：档线 + 真实榜单配队
    if head_low in ("大决战", "榜单", "raid"):
        sid, season, tier, top_n = parse_raid_args(parts[1:])
        res = await plugin._raid_team(sid, season, top_n, tier)
        if not res.get("ok"):
            yield event.plain_result(render.raid_failed(res.get("reason")))
            return
        yield event.plain_result(render.raid_teams(res, plugin._name_of))
        return

    # 查玩家：按好友码与精确区服查询玩家档案 / 助战（缺区服或歧义国际服 0 请求反问）
    if head_low in ("查玩家", "玩家", "player"):
        if not parts[1:]:
            yield event.plain_result(render.player_usage())
            return
        code, srv_intent = parse_player_intent(parts[1:])
        if not code:
            yield event.plain_result(
                "未识别到合法好友码：好友码是字母数字串（如 7 位 abcd123），不支持昵称查询。\n"
                + render.player_usage()
            )
            return
        umo = event.unified_msg_origin
        if srv_intent["ambiguous"]:
            choices = srv_intent["choices"] or arona.INTL_SERVER_CHOICES
            if hasattr(plugin, "_pending_player_set"):
                plugin._pending_player_set(umo, {
                    "code": code,
                    "refresh": False,
                    "kind": "intl",
                    "choices": choices,
                })
            yield event.plain_result(render.player_ask_server(code, kind="intl", choices=choices, refresh=False))
            return
        if srv_intent["server_id"] is None:
            choices = arona.PLAYER_SERVER_CHOICES
            if hasattr(plugin, "_pending_player_set"):
                plugin._pending_player_set(umo, {
                    "code": code,
                    "refresh": False,
                    "kind": "missing",
                    "choices": choices,
                })
            yield event.plain_result(render.player_ask_server(code, kind="missing", choices=choices, refresh=False))
            return
        if hasattr(plugin, "_pending_player_pop"):
            plugin._pending_player_pop(umo)
        res = await plugin._player_info(code, int(srv_intent["server_id"]))
        if not res.get("ok"):
            yield event.plain_result(render.raid_failed(res.get("reason")))
            return
        yield event.plain_result(
            render.player_detail(res, plugin._name_of, rank_res=res.get("rank_info"))
        )
        return

    # 刷新好友码：向什亭之匣强制刷新玩家最新档案与助战（缺区服或歧义国际服 0 请求反问）
    if head_low in ("刷新好友码", "刷新玩家", "refresh"):
        if not parts[1:]:
            yield event.plain_result(render.refresh_usage())
            return
        code, srv_intent = parse_player_intent(parts[1:])
        if not code:
            yield event.plain_result(
                "未识别到合法好友码：好友码是字母数字串（如 7 位 abcd123）。\n"
                + render.refresh_usage()
            )
            return
        umo = event.unified_msg_origin
        if srv_intent["ambiguous"]:
            choices = srv_intent["choices"] or arona.INTL_SERVER_CHOICES
            if hasattr(plugin, "_pending_player_set"):
                plugin._pending_player_set(umo, {
                    "code": code,
                    "refresh": True,
                    "kind": "intl",
                    "choices": choices,
                })
            yield event.plain_result(render.player_ask_server(code, kind="intl", choices=choices, refresh=True))
            return
        if srv_intent["server_id"] is None:
            choices = arona.PLAYER_SERVER_CHOICES
            if hasattr(plugin, "_pending_player_set"):
                plugin._pending_player_set(umo, {
                    "code": code,
                    "refresh": True,
                    "kind": "missing",
                    "choices": choices,
                })
            yield event.plain_result(render.player_ask_server(code, kind="missing", choices=choices, refresh=True))
            return
        if hasattr(plugin, "_pending_player_pop"):
            plugin._pending_player_pop(umo)
        res = await plugin._refresh_friend(code, int(srv_intent["server_id"]))
        if not res.get("ok"):
            yield event.plain_result(render.raid_failed(res.get("reason")))
            return
        yield event.plain_result(render.player_detail(res, plugin._name_of, refreshed=True))
        return

    # 测评卡：发一张校委会攻略组做的角色评分卡（强度评级 / 就业场合 / 抽取建议）
    if head_low in ("测评", "评测", "评价", "角评", "强度", "review"):
        kw = " ".join(parts[1:]).strip()
        if not kw:
            yield event.plain_result(render.review_usage())
            return
        res = await plugin._review_card(kw)
        if not res.get("ok"):
            yield event.plain_result(render.review_failed(res))
            return
        target = res.get("image_path") or res.get("image")
        if target:
            yield event.image_result(target)
        yield event.plain_result(render.review_caption(res))
        return

    # B 组：角色档案 / 喜欢礼物 / 养成材料 / 困难本碎片 / 召唤物 / 近期生日
    if head_low in ("档案", "资料", "profile"):
        kw = " ".join(parts[1:]).strip()
        if not kw:
            yield event.plain_result(render.profile_usage())
            return
        res = await plugin._wiki_student_info(kw, "profile")
        if not res.get("ok"):
            yield event.plain_result(render.skill_not_found(res.get("reason"), res.get("suggest")))
            return
        yield event.plain_result(render.student_profile(res))
        return

    if head_low in ("礼物", "好感礼物", "送礼", "gift", "gifts"):
        kw = " ".join(parts[1:]).strip()
        if not kw:
            yield event.plain_result(render.gifts_usage())
            return
        res = await plugin._wiki_student_info(kw, "gifts")
        if not res.get("ok"):
            yield event.plain_result(render.skill_not_found(res.get("reason"), res.get("suggest")))
            return
        yield event.plain_result(render.student_gifts(res))
        return

    if head_low in ("材料", "养成", "素材", "material", "materials"):
        kw = " ".join(parts[1:]).strip()
        if not kw:
            yield event.plain_result(render.materials_usage())
            return
        res = await plugin._wiki_student_info(kw, "materials")
        if not res.get("ok"):
            yield event.plain_result(render.skill_not_found(res.get("reason"), res.get("suggest")))
            return
        yield event.plain_result(render.student_materials(res))
        return

    if head_low in ("碎片", "神名文字", "困难本", "farm"):
        kw = " ".join(parts[1:]).strip()
        if not kw:
            yield event.plain_result(render.farm_usage())
            return
        res = await plugin._wiki_student_info(kw, "farm")
        if not res.get("ok"):
            yield event.plain_result(render.skill_not_found(res.get("reason"), res.get("suggest")))
            return
        yield event.plain_result(render.student_farm_stages(res))
        return

    if head_low in ("召唤物", "summon", "summons"):
        kw, opts = parse_stats_query(" ".join(parts[1:]))
        if not kw:
            yield event.plain_result(render.summons_usage())
            return
        res = await plugin._wiki_student_info(
            kw, "summons",
            level=int(opts.get("level", 90)),
            star=int(opts.get("star", 5)),
        )
        if not res.get("ok"):
            yield event.plain_result(render.skill_not_found(res.get("reason"), res.get("suggest")))
            return
        yield event.plain_result(render.student_summons(res))
        return

    if head_low in ("生日", "birthday", "birthdays"):
        days = 14
        for p in parts[1:]:
            m_d = re.match(r"^(\d{1,2})天?$", p)
            if m_d:
                days = max(1, min(int(m_d.group(1)), 60))
                break
        res = await plugin._wiki_birthdays(days)
        if not res.get("ok"):
            yield event.plain_result(render.raid_failed(res.get("reason")))
            return
        yield event.plain_result(render.upcoming_birthdays(res))
        return

    # C 组：Boss 机制 / 活动与卡池日程
    if head_low in ("boss", "首领"):
        kw = " ".join(parts[1:]).strip()
        if not kw:
            yield event.plain_result(render.boss_usage())
            return
        res = await plugin._wiki_boss(kw)
        if not res.get("ok"):
            yield event.plain_result(render.skill_not_found(res.get("reason"), res.get("suggest")))
            return
        yield event.plain_result(render.boss_info(res))
        return

    if head_low in ("日程", "活动", "卡池", "schedule"):
        arg_text = " ".join(parts[1:]).strip()
        _left, srv_id = arona.extract_server(arg_text)
        srv_name = arona.SERVER_NAME.get(srv_id, arg_text or "国服") if srv_id else (arg_text or "国服")
        res = await plugin._wiki_schedule(srv_name)
        if not res.get("ok"):
            yield event.plain_result(render.raid_failed(res.get("reason")))
            return
        yield event.plain_result(render.schedule_text(res))
        return

    # D 组：图鉴筛选 / 双角色面板对比
    if head_low in ("筛选", "筛", "找学生", "filter"):
        if not parts[1:]:
            yield event.plain_result(render.filter_usage())
            return
        flt = parse_filter_query(parts[1:])
        if not flt:
            yield event.plain_result(render.filter_usage())
            return
        res = await plugin._wiki_filter(**flt)
        if not res.get("ok"):
            yield event.plain_result(render.raid_failed(res.get("reason")))
            return
        yield event.plain_result(render.filter_students(res))
        return

    if head_low in ("对比", "compare"):
        a, b, opts = parse_compare_query(parts[1:], getattr(plugin, "data_dir", ""))
        if not a or not b:
            yield event.plain_result(render.compare_usage())
            return
        res = await plugin._wiki_compare(a, b, **opts)
        if not res.get("ok"):
            yield event.plain_result(render.skill_not_found(res.get("reason"), res.get("suggest")))
            return
        yield event.plain_result(render.compare_students(res))
        return

    # 攻略模式：只给 B 站视频链接，不自己编排配队
    if head_low in ("攻略", "作业", "guide"):
        kw = " ".join(parts[1:]).strip()
        if not kw:
            yield event.plain_result(render.guide_usage())
            return
        res = await asyncio.to_thread(bilibili.search, kw, 4)
        if not res.get("ok"):
            yield event.plain_result(render.search_failed(res.get("reason")))
            return
        yield event.plain_result(render.guide_text(kw, res.get("videos", [])))
        return

    # 兼容用户在 `/ba <编号或区服名>` 中直接回复未过期的反问追问
    pending_hit = match_pending_reply(plugin, event.unified_msg_origin, " ".join(parts))
    if pending_hit is not None:
        async for item in execute_pending_reply(plugin, event, pending_hit):
            yield item
        return

    async for item in handle_ba_skill_default(plugin, event, " ".join(parts)):
        yield item
