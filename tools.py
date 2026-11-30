"""工具层：LLM 工具的定义 + 工具返回结果的组装。

docstring 就是模型路由契约（模型判断该不该调哪个工具全靠它）。

注意：AstrBot 只把 __module__ 等于插件主模块的 handler 绑定到插件实例
（star_manager: ft.handler.__module__ == metadata.module_path），所以 main.py
里把 TOOL_NAMES 里的工具函数的 __module__ 对齐到了主模块。本类必须由
BAWikiPlugin 混入（BAToolsMixin），工具体依赖实例上的 _query / _resolve_student / _name_of。
"""

from __future__ import annotations

import asyncio
import json

from astrbot.api import llm_tool
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Image

from . import directory, render, skills
from .clients import arona, bilibili
from .sources import schaledb, stats as stats_src

TOOL_NAMES = (
    "query_ba_skill",
    "query_ba_stats",
    "search_ba_guide",
    "query_ba_raid_team",
    "query_ba_total_assault",
    "query_ba_player",
    "query_ba_assist",
    "query_ba_review_card",
    "query_ba_student_card",
    "query_ba_student_info",
    "query_ba_birthdays",
    "query_ba_boss",
    "query_ba_schedule",
    "filter_ba_students",
    "compare_ba_students",
)


_VALID_EXACT_SERVER_IDS: frozenset[int] = frozenset({1, 2, 3, 5, 6, 7, 8, 9})


def _resolve_server_id(server: str, default: int = 1) -> int:
    """将区服名或别名（国服/官服/B服/日服/全球/港澳台/韩服/亚服/北美等）转为 arona server id。"""
    raw = str(server or "").strip()
    if not raw:
        return default
    if raw.isdigit() and int(raw) in arona.SERVER_NAME:
        return int(raw)
    _rest, sid = arona.extract_server(raw)
    if sid:
        return sid
    name_map = {v: k for k, v in arona.SERVER_NAME.items()}
    return name_map.get(raw, default)


def _parse_strict_server_param(server: str) -> tuple[int | None, str]:
    """严格解析工具的 server 参数，返回 `(server_id, status)`。

    status:
      - `"ok"`: 精确区服，server_id in {1,2,3,5,6,7,8,9}
      - `"missing"`: 空字符串
      - `"ambiguous_intl"`: 歧义国际服统称（如 国际服/国际/国际服(全球)/海外服/外服/4）
      - `"unknown"`: 无法识别的非空区服字符串
    """
    raw = str(server or "").strip()
    if not raw:
        return None, "missing"
    if raw.isdigit():
        num = int(raw)
        if num in _VALID_EXACT_SERVER_IDS:
            return num, "ok"
        if num == 4:
            return None, "ambiguous_intl"
        return None, "unknown"
    intent = arona.parse_server_intent(raw)
    if intent["ambiguous"]:
        return None, "ambiguous_intl"
    if intent["server_id"] is not None:
        return int(intent["server_id"]), "ok"
    return None, "unknown"


def build_skill_payload(data_dir: str, keyword: str, skill: str = "", level: int | None = None) -> dict:
    """关键词 -> 学生记录 -> 技能数值，组装成工具返回的 dict。

    字段与重构前 ba_data.query 一致（键的插入顺序也一致）：这是喂给模型的 JSON，
    形状变了就等于改了行为。
    """
    bundle = directory.load_all(data_dir)
    students, names = bundle["students"], bundle["names"]
    r = directory.resolve(data_dir, keyword)
    if not r.get("ok"):
        if r.get("kind") == "variant":
            return {
                "ok": False,
                "reason": "没查到该学生：形态词或叫法不认识",
                "suggest": r.get("suggest") or [],
                "hint": "用户给的形态词不认识，把 suggest 念给用户让他选，不要自己猜是哪一个。",
            }
        return {
            "ok": False,
            "reason": "没有查询到此学生，建议检查拼写",
            "suggest": r.get("suggest") or [],
            "hint": "用户可能拼错了学生名。把 suggest（若有）给用户确认；不要凭记忆编造数值。",
        }
    hits = r["matches"]

    top = hits[0]
    sid = top["id"]
    student = students.get(sid) or next((s for s in students.values() if str(s.get("Id")) == sid), {})
    by_lang = names.get(sid, {})
    # 标签要说真话：SchaleDB 的 zh 是「通用中文」，国服译名只有 kivo 有（T4 实测）
    aliases = {}
    for lang, name in by_lang.items():
        if not name:
            continue
        label = "通用中文" if lang == schaledb.PRIMARY_LANG else schaledb.LANG_CN.get(lang, lang)
        aliases[label] = name
    kivo_entry = (bundle["profiles"].get(sid) or {}).get("kivo") or {}
    if kivo_entry.get("cn") and kivo_entry["cn"] != aliases.get("通用中文"):
        aliases["国服"] = kivo_entry["cn"]

    base = {
        "ok": True,
        "name": top.get("display") or by_lang.get(schaledb.PRIMARY_LANG)
                or by_lang.get("en") or student.get("Name"),
        "name_note": "name 字段是国服译名，回答时优先用它",
        "aliases": aliases,
        "matched_as": f"{top['matched_alias']}（{schaledb.LANG_CN.get(top['matched_lang'], top['matched_lang'])}）",
        "id": student.get("Id"),
        "school": student.get("School"),
        "star": student.get("StarGrade"),
        "role": student.get("TacticRole"),
        "other_matches": [h["name"] for h in hits[1:]],
    }

    slot_key = skills.resolve_slot(skill)
    if not slot_key:
        base["skills"] = skills.overview(student)
        base["hint"] = (
            "未指定技能槽位，返回全部技能概览。"
            "可用槽位：ex(EX技能)、ns(普通技能)、ns+(专武强化普通技能)、"
            "ps(被动)、sub(辅助技能)、wp(武器被动)、普通攻击。"
        )
        return base

    slot = (student.get("Skills") or {}).get(slot_key)
    if not isinstance(slot, dict):
        base["ok"] = False
        base["reason"] = f"该角色没有「{skills.SLOT_CN.get(slot_key, slot_key)}」这一槽位"
        base["skills"] = skills.overview(student)
        return base

    base["skill"] = skills.describe_skill(slot_key, slot, [level] if level else None)
    return base


def _parse_levels(text: str, size: int, lo: int, hi: int) -> list[int] | None:
    """把 "10/9/9"、"9"、"0/25/0" 这类参数解析成长度 size 的列表。"""
    if not text:
        return None
    parts = [p for p in str(text).replace("-", "/").split("/") if p.strip() != ""]
    try:
        nums = [max(lo, min(int(p), hi)) for p in parts]
    except ValueError:
        return None
    if len(nums) == 1:
        return nums * size
    return (nums + [nums[-1]] * size)[:size]


def _normalize_stats_mode(mode: str) -> str:
    m = str(mode or "both").strip().lower()
    if m in ("lobby", "out", "hall", "局外", "大厅", "站街"):
        return "lobby"
    if m in ("battle", "in", "combat", "局内", "战斗", "进图"):
        return "battle"
    return "both"


def _pack_stats_side(side: dict) -> dict:
    full = side.get("full") or {}
    return {
        "stats": dict(side.get("display") or {}),
        "stats_full": {label: full.get(key, 0) for key, label, _d, _p in stats_src.FULL_STATS},
        "stats_full_text": dict(side.get("full_text") or {}),
        "derived": dict(side.get("derived") or {}),
        "terrain": dict(side.get("terrain") or {}),
        "support_bonus": dict(side.get("support_bonus") or {}),
    }


def build_stats_payload(data_dir: str, keyword: str, *, level: int = 90, star: int = 5,
                        equip_tier: int = 0, equip_tiers: str = "", favorite_item: bool = True,
                        weapon_level: int | None = None, ue_tier: int = 0,
                        bond_level: int = 50, potential: str | int = "",
                        skill_level: int = 10, mode: str = "both") -> dict:
    """关键词 -> 学生记录 -> 局外/局内双面板（含装备/爱用品/专武/武器/好感/能力解放/被动技能）。

    与 build_skill_payload 一样返回喂给模型的 JSON，形状稳定。
    采用单一口径（默认满配，不按区服是否实装过滤）：
    Lv90、5★、专4/武器60、T10/T10/T10、爱用品有即计入、好感吃满含皮肤、能力解放25、被动技能10。
    严格区分局外面板（大厅纯养成，不含 Passive/专2/辅助自Buff 与专4克制）与局内面板（战斗中）。
    """
    bundle = directory.load_all(data_dir)
    students, names = bundle["students"], bundle["names"]
    r = directory.resolve(data_dir, keyword)
    if not r.get("ok"):
        if r.get("kind") == "variant":
            return {
                "ok": False,
                "reason": "没查到该学生：形态词或叫法不认识",
                "suggest": r.get("suggest") or [],
                "hint": "用户给的形态词不认识，把 suggest 念给用户让他选，不要自己猜是哪一个。",
            }
        return {
            "ok": False,
            "reason": "没有查询到此学生，建议检查拼写",
            "suggest": r.get("suggest") or [],
            "hint": "用户可能拼错了学生名。把 suggest（若有）给用户确认；不要凭记忆编造数值。",
        }

    top = r["matches"][0]
    sid = top["id"]
    student = students.get(sid) or next((s for s in students.values() if str(s.get("Id")) == sid), {})
    level = max(1, min(int(level or 90), stats_src.REGION["student_max_level"]))
    star = max(1, min(int(star or 5), 5))
    norm_mode = _normalize_stats_mode(mode)

    table = schaledb.equipment(data_dir)
    tiers = _parse_levels(equip_tiers, 3, 0, 10)
    if tiers is None:
        tiers = stats_src.default_equip_tiers(student, table)
        if equip_tier:
            tiers = [max(0, min(int(equip_tier), 10))] * 3

    if isinstance(potential, int):
        pot = None if potential < 0 else potential
    else:
        parsed = _parse_levels(potential, 3, 0, stats_src.POTENTIAL_MAX)
        pot = None if parsed is None else {
            "MaxHP": parsed[0], "AttackPower": parsed[1], "HealPower": parsed[2],
        }

    # 默认按「满配」：专4 + 武器 60（专4 才能到 60）
    if weapon_level is None:
        weapon_level = stats_src.WEAPON_CAP_BY_TIER[stats_src.WEAPON_TIER_MAX]
    weapon_level, ue_tier = stats_src.clamp_weapon_level(weapon_level, ue_tier)
    weapon_cap = stats_src.WEAPON_CAP_BY_TIER.get(ue_tier, 0)
    bond_requested = max(0, int(bond_level))

    split = stats_src.compute_split(
        student, table, level=level, star=star, equip_tiers=tiers,
        ue=favorite_item, weapon_level=weapon_level, bond_level=bond_level,
        potential=pot, skill_level=skill_level, ue_tier=ue_tier, students=students,
    )
    lobby_pack = _pack_stats_side(split["lobby"])
    battle_pack = _pack_stats_side(split["battle"])
    primary = lobby_pack if norm_mode == "lobby" else battle_pack

    profile = stats_src.labels(student, 0 if norm_mode == "lobby" else ue_tier)
    by_lang = names.get(sid, {})
    aliases = {}
    for lang, name in by_lang.items():
        if not name:
            continue
        label = "通用中文" if lang == schaledb.PRIMARY_LANG else schaledb.LANG_CN.get(lang, lang)
        aliases[label] = name

    payload = {
        "ok": True,
        "id": sid,
        "name": directory.display_name(data_dir, sid),
        "aliases": aliases,
        "mode": norm_mode,
        "profile": profile,
        "build": {
            "level": level,
            "star": star,
            "equipment_tiers": tiers,
            "favorite_item": bool(split.get("gear")),
            "weapon_level": weapon_level,
            "weapon_cap": weapon_cap,
            "ue_tier": ue_tier,
            "bond_level": split.get("bond", 0),
            "bond_alt_level": split.get("bond_alt_level", 0),
            "bond_variants": split.get("bond_variants", 0),
            "bond_total": split.get("bond_total", 0),
            "bond_requested": bond_requested,
            "skill_level": split.get("skill_level", 10),
            "potential": split.get("potential", {}),
        },
        # 顶层保留兼容字段（mode=lobby 时取局外，否则取局内）
        "stats": primary["stats"],
        "stats_full": primary["stats_full"],
        "stats_full_text": primary["stats_full_text"],
        "derived": primary["derived"],
        "support_bonus": dict(split.get("support_bonus") or {}),
        "note": (
            "严格区分局外（大厅纯养成，不含 Passive/专2/辅助自Buff 与专4克制）与局内（战斗中叠加技能与专武强化）；"
            "支援属性仅对后援（Special，SquadType==Support）角色按局外面板折算。"
        ),
        "attribution": "数据来源：SchaleDB https://schaledb.com",
    }
    if norm_mode in ("both", "lobby"):
        payload["lobby"] = lobby_pack
    if norm_mode in ("both", "battle"):
        payload["battle"] = battle_pack
    if norm_mode == "both":
        payload["diff"] = split.get("diff") or {}
        payload["terrain_diff"] = split.get("terrain_diff") or {}
    return payload


class BAToolsMixin:
    """LLM 工具集合。需要与 BAWikiPlugin 混入同一个实例。"""

    @llm_tool(name="query_ba_stats")
    async def query_ba_stats(
        self,
        event: AstrMessageEvent,
        student: str,
        level: int = 90,
        star: int = 5,
        equip_tier: int = 0,
        equip_tiers: str = "",
        favorite_item: bool = True,
        weapon_level: int = -1,
        ue_tier: int = 0,
        bond_level: int = 50,
        potential: str = "",
        skill_level: int = 10,
        mode: str = "both",
    ) -> str:
        """查询《蔚蓝档案》角色的完整面板数值（严格区分局外大厅面板与局内战斗面板）。

        当用户问「XX 90 级多少血」「XX 的面板」「局外面板 / 局内面板」「攻击力多少」「防御多少」「满级多少」时调用。
        与 query_ba_skill 的分工：技能倍率问 query_ba_skill；角色自身面板用本工具。

        数值口径与 SchaleDB 一致，采用单一口径（默认满配，不按区服实装过滤）：
        Lv90、5★、专4/武器60、T10/T10/T10、爱用品有即计入、好感吃满含皮肤、能力解放25、被动技能10。
        默认同时返回 `lobby`（局外纯养成：不含 Passive/专2/辅助自Buff 与专4克制）和 `battle`（局内战斗：叠加技能与专武强化）及差异项 `diff`。

        名称支持：国服简体名、繁中名、英文名、日文名、韩文名、泰文名、角色 ID 与绰号。

        Args:
            student(string): 角色名，任何区服说法都行，如「若藻」「ワカモ」「ツムギ」「10033」。
            level(int): 等级 1~90，默认 90。
            star(int): 星级 1~5，默认 5。
            equip_tier(int): 三个装备槽统一档位 1~10；0 表示按数据最高档（默认 T10/T10/T10）。
            equip_tiers(string): 分槽档位，如「10/10/9」（按装备槽顺序），优先级高于 equip_tier。
            favorite_item(bool): 是否计入爱用品（SchaleDB 的 Gear），默认 True（有即计入，无数据时自动忽略）。
            weapon_level(int): 专武武器等级 0~60；-1 表示默认满配（专4/武器60），0 表示无专武。
                上限由专精阶位决定：专1=30、专2=40、专3=50、专4=60。
            ue_tier(int): 专精阶位 0~4（专1~专4）。0 表示由 weapon_level 自动推导，
                超出该阶上限的等级会被夹到上限。
            bond_level(int): 好感每份等级，默认 50（吃满含皮肤：本体按星级封顶、延伸皮肤各按此值合计生效）。
            potential(string): 能力解放等级，三项各自独立，如「0/25/0」=生命0/攻击25/治愈0；
                单个数字表示三项同级；留空表示 90 级时按满级 25、否则 0。
            skill_level(int): 被动技能等级 1~10，默认 10（按满级算）。
            mode(string): 返回模式，可选 `"both"`（默认，同时给局外+局内+差异）、`"lobby"`（仅局外）、`"battle"`（仅局内）。

        Returns:
            JSON。`lobby` 与 `battle` 分别给局外与局内完整 35 项面板与派生值，`diff` 列出局内变化项；
            `support_bonus` 仅对后援（Special，SquadType=="Support"）角色按局外面板输出给前排的支援属性加成；
            `build` 记录本次口径。展示时请明确区分局外与局内口径，并保留 attribution 的来源行。
        """
        await self._ensure_ready()
        try:
            result = await asyncio.to_thread(
                build_stats_payload, self.data_dir, student,
                level=level, star=star, equip_tier=equip_tier, equip_tiers=equip_tiers,
                favorite_item=favorite_item, ue_tier=ue_tier,
                weapon_level=None if weapon_level < 0 else weapon_level,
                bond_level=bond_level, potential=potential,
                skill_level=skill_level, mode=mode,
            )
        except FileNotFoundError:
            return json.dumps({"ok": False, "reason": "本地装备数据缺失且下载失败，请检查能否访问 schaledb.com"},
                              ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"ok": False, "reason": f"查询出错：{exc}"}, ensure_ascii=False)
        return json.dumps(result, ensure_ascii=False)

    @llm_tool(name="query_ba_skill")
    async def query_ba_skill(
        self,
        event: AstrMessageEvent,
        student: str,
        skill: str = "",
        level: int = 0,
    ) -> str:
        """查询《蔚蓝档案》(Blue Archive) 角色的技能描述与各等级具体数值。

        当用户询问某个角色的技能、数值、倍率、冷却、专武强化效果时调用。
        数据来自 SchaleDB，比凭记忆回答可靠；**不要自己编数值**。

        **工具分工（重要）**：
        - 具体数值 / 倍率 / 技能描述 → **优先用本工具**。不要改用联网搜索，
          搜索返回的是摘要，经常缺分档数值，反而更容易答错。
        - 「怎么打」「这期作业」「一档怎么上」这类需要配队手法的 → 用 search_ba_guide 搜 B 站视频，
          **不要自己编排配队**。
        - 复刻时间、版本讨论 → 联网搜索。

        名称支持：国服简体名、繁中名、英文名、日文名（片假名/平假名）、韩文名、
        泰文名、越南文名、角色 ID，以及绰号表里的自定义叫法。轻微的错别字也能命中。

        Args:
            student(string): 角色名，任何区服的说法都行，例如「若藻」「Wakamo」「ワカモ」「10033」。
            skill(string): 技能槽位，留空则返回该角色全部技能概览。
                常用对应：ex=EX技能，ns=普通技能(NS)，ns+=专武强化版普通技能，
                ps=被动技能，sub=辅助技能，wp=武器被动(专武)，普通攻击=平A。
            level(int): 只返回某一级（1 起）。0 表示返回全部等级。

        Returns:
            JSON 字符串。`name` 是**国服译名**，回答时优先使用它；`aliases` 里是其他区服叫法，
            当用户用的是日文名/英文名时可以顺带说明对应关系。
            逐级展开的完整描述在 `skill.levels`，原始分档数值在 `skill.parameters`。
            没找到时返回 ok=false 与 suggest（可疑候选），请让用户确认，不要凭空回答。
        """
        result = await self._query(student, skill, level or None)
        return json.dumps(result, ensure_ascii=False)

    @llm_tool(name="search_ba_guide")
    async def search_ba_guide(self, event: AstrMessageEvent, keyword: str) -> str:
        """搜索 B 站上的《蔚蓝档案》攻略 / 作业视频。

        当用户问「XX 大决战怎么打」「这期作业」「一档怎么上」「配队推荐」这类
        需要具体配队和手法的问题时调用。**不要自己编排配队和作业**，
        也不要用联网搜索去猜——直接搜 B 站，把视频标题和链接给用户。

        Args:
            keyword(string): 搜索关键词，带上区服和玩法，例如
                「国服 大决战 大蛇」「日服 总力战 若藻」「国际服 大决战 街区 大蛇」。

        Returns:
            JSON。`videos` 是标题/链接/播放量/日期；`reply_hint` 是要转达给用户的说明
            （作业主观性大，让用户自己挑，不要照抄）。
        """
        res = await asyncio.to_thread(bilibili.search, keyword, 5)
        res["reply_hint"] = (
            "作业主观性很大，受 box、练度、手法影响，不要照着别人的队硬套。"
            "把 2~3 个视频的标题和链接给用户，让用户自己挑，并说明这点。"
        )
        return json.dumps(res, ensure_ascii=False)

    @llm_tool(name="query_ba_raid_team")
    async def query_ba_raid_team(
        self,
        event: AstrMessageEvent,
        server: str = "国服",
        season: int = 0,
        top: int = 3,
        tier: int = 1,
    ) -> str:
        """查询《蔚蓝档案》大决战榜单前列玩家的实际配队（用了哪些角色）。

        当用户问「XX 大决战一档怎么打」「第一名用的什么队」「这期作业」时调用。
        返回的是真实榜单数据里各期第一名的角色阵容，不是编的。

        注意：目前只能拿到「各期第 1 名」和「各期第 20001 名」两个固定点位，
        拿不到第 2~5 名。如果用户要「前几名」，说明只有榜首数据可用。

        **区服覆盖**：大决战榜单只有**国服**有数据。日服 / 全球 / 港澳台等区服
        返回空数据，遇到这类区服的问法要直接说明「日服大决战数据查不到」，
        不要拿国服榜单凑答案。

        Args:
            server(string): 区服，可选 国服 / B服 / 日服 / 全球 / 港澳台 / 韩服 / 亚服 / 北美服。
            season(int): 大决战期数。0 表示自动取当前进行中（或最近一期）。
            top(int): 取前几名玩家，默认 3，建议不超过 5。
            tier(int): 档位。1=一档，20001=二档，120001=三档。

        Returns:
            JSON。`tier_lines` 是各档分数线；`players[].teams` 按甲分组，每组的 characters 是角色 ID/星级/是否借人；
            另外附 boss_info（各甲名称、护甲类型、难度上限）与 `rendered` 成品文本。展示时必须带上 attribution 里的来源。
        """
        sid = _resolve_server_id(server, default=1)
        result = await self._raid_team(sid, season or None, max(1, min(top, 10)), tier)
        if result.get("ok"):
            result["rendered"] = render.raid_teams(result, self._name_of)
        return json.dumps(result, ensure_ascii=False)

    @llm_tool(name="query_ba_total_assault")
    async def query_ba_total_assault(
        self,
        event: AstrMessageEvent,
        server: str = "国服",
        season: int = 0,
        top: int = 3,
        tier: int = 1,
    ) -> str:
        """查询《蔚蓝档案》总力战当期或指定期的综合情报：Boss、时间、一二三档分数线、各难度通关人数、榜首配队与下期预告。

        当用户问「这期总力战打什么」「总力战档线多少」「多少人过了 TM / LU」「总力战榜首配队」「下期总力战是什么」时调用。
        与 query_ba_raid_team 的分工：总力战（单甲）用本工具；大决战（三甲）用 query_ba_raid_team。

        Args:
            server(string): 区服，可选 国服 / 官服 / B服 / 日服 / 国际服(全球) / 港澳台 / 韩服 / 亚服 / 北美服。默认国服。
            season(int): 总力战期数。0 表示自动取当前进行中（或最近已开）赛期。
            top(int): 取前几名榜首配队，默认 3，建议不超过 5。
            tier(int): 榜首配队档位点位。1=榜首，20001=二档点位。

        Returns:
            JSON。含 boss、season_range、status、next_season（下期预告）、tier_lines（各档分数线）、
            total_players、difficulties（各难度通关人数与最高/最低分）、players（榜首配队）及 rendered 成品文本。
            展示时必须带上 attribution 里的来源。
        """
        sid = _resolve_server_id(server, default=1)
        result = await self._total_assault(sid, season or None, max(1, min(top, 10)), tier)
        if result.get("ok"):
            result["rendered"] = render.total_assault_summary(result, self._name_of)
        return json.dumps(result, ensure_ascii=False)

    @llm_tool(name="query_ba_player")
    async def query_ba_player(
        self,
        event: AstrMessageEvent,
        friend_code: str = "",
        server: str = "",
        refresh: bool = False,
    ) -> str:
        """按好友码和精确区服查询（或强制刷新）玩家在《蔚蓝档案》的档案、助战练度与主线进度（主调 `/api/friends/find`，首次查询会自动收录新码）。

        **重要规则（必读）：**
        1. 只支持好友码（字母数字串，如 7 位 `p6xq9v2` / `abcd123`，不是纯数字 QQ 号），不支持昵称查询；
        2. **严禁在用户未指定区服或仅说『国际服』时自行猜测或回退默认区服，必须反问用户确认具体区服后再调用！**
           每日查询额度有限：国际服分为 全球服 / 港澳台 / 韩服 / 亚服 / 北美服 5 个独立服务器，不可默认回退全球服或国服；
           若返回 `need_clarification=True` 与 `ask_user`，必须原样向用户确认区服后再调用；
        3. **国服（官服与 B服）在什亭之匣底层自动合并查询，并在返回结果中标明真实归属（国服/官服 或 B服）**，绝不需要分别查国服和 B服；
        4. **严禁轮询或并行枚举全部区服！** 若查询返回 `ok=False` 或 `stop_retry=True`（尤其是 `quota_exhausted=True`），必须立刻停止调用本工具，直接向用户说明原因并请对方核对好友码与区服，严禁反复重试耗尽令牌额度。

        当用户用昵称问「查一下『星落城心』的练度」时：不要猜测、不要编造，直接反问好友码与区服。用户明确要求「刷新好友码」时传 `refresh=True`。

        Args:
            friend_code(string): 好友码，字母数字串（如 7 位 `p6xq9v2` / `abcd123`）。为空时本工具会提示缺少参数。
            server(string): 必填精确区服（无默认值！切勿留空或填「国际服」）。可选：国服 / 官服 / B服 / 日服 / 全球服 / 港澳台 / 韩服 / 亚服 / 北美服（国服与 B服底层自动合并识别）。
            refresh(bool): 是否强制向什亭之匣刷新该好友码的最新数据，默认 False。

        Returns:
            JSON。`profile` 是玩家资料摘要，`assists` 是挂出的助战学生与练度列表，`server` 是真实区服，
            `rendered` 是可直接展示的格式化文本，`attribution` 是必须一起给出的数据来源。
            若返回 `need_clarification=True` 或 `stop_retry=True`，请立即停止重试并直接回复/反问用户。
        """
        code = str(friend_code or "").strip()
        if not code:
            return json.dumps({
                "ok": False,
                "stop_retry": True,
                "reason": "没有提供好友码",
                "ask_user": "能给我他的好友码和所在区服吗？这个查询只认好友码（字母数字串，如 abcd123），昵称查不到。",
            }, ensure_ascii=False)

        raw_srv = str(server or "").strip()
        sid, status = _parse_strict_server_param(raw_srv)
        if status == "missing":
            return json.dumps({
                "ok": False,
                "need_clarification": True,
                "stop_retry": True,
                "reason": "未指定服务器",
                "choices": [label for _sid, label in arona.PLAYER_SERVER_CHOICES],
                "ask_user": (
                    f"请问好友码 {code} 属于哪个服务器？请明确告知："
                    "国服（含官服/B服）/ 日服 / 全球服 / 港澳台 / 韩服 / 亚服 / 北美服"
                    "（每日查询额度有限，确认服务器后再查）。"
                ),
            }, ensure_ascii=False)
        if status == "ambiguous_intl":
            return json.dumps({
                "ok": False,
                "need_clarification": True,
                "stop_retry": True,
                "reason": "国际服存在多个独立服务器",
                "choices": [label for _sid, label in arona.INTL_SERVER_CHOICES],
                "ask_user": (
                    "国际服分为多个独立服务器，请问具体是哪一个？请明确告知："
                    "全球服 / 港澳台 / 韩服 / 亚服 / 北美服"
                    "（每日查询额度有限，确认子服后再查）。"
                ),
            }, ensure_ascii=False)
        if status != "ok" or sid is None:
            return json.dumps({
                "ok": False,
                "need_clarification": True,
                "stop_retry": True,
                "reason": f"无法识别的服务器：{raw_srv}",
                "choices": [label for _sid, label in arona.PLAYER_SERVER_CHOICES],
                "ask_user": (
                    f"无法识别服务器「{raw_srv}」，请问好友码 {code} 属于哪个服务器？请明确告知："
                    "国服（含官服/B服）/ 日服 / 全球服 / 港澳台 / 韩服 / 亚服 / 北美服"
                    "（每日查询额度有限，确认服务器后再查）。"
                ),
            }, ensure_ascii=False)

        await self._ensure_ready()
        if refresh:
            res = await self._refresh_friend(code, sid)
        else:
            res = await self._player_info(code, sid)
        if isinstance(res, dict) and res.get("ok"):
            out = dict(res)
            out["rendered"] = render.player_detail(out, self._name_of, refreshed=bool(refresh))
            return json.dumps(out, ensure_ascii=False)

        err_out = dict(res) if isinstance(res, dict) else {"ok": False, "reason": "玩家查询失败"}
        err_out["ok"] = False
        err_out["stop_retry"] = True
        if err_out.get("quota_exhausted"):
            err_out.setdefault(
                "hint",
                "什亭之匣接口额度暂时用尽（4003），请立即停止重试，提醒用户稍后再试。",
            )
        else:
            err_out.setdefault(
                "hint",
                "请勿轮询其他区服重试！国服与 B服已自动合并查询；请直接请用户核对好友码与所属区服（如日服/全球服/港澳台/韩服/亚服/北美服等）。",
            )
        return json.dumps(err_out, ensure_ascii=False)

    @llm_tool(name="query_ba_assist")
    async def query_ba_assist(
        self,
        event: AstrMessageEvent,
        student: str,
        server: str = "国服",
        assist_type: str = "",
        limit: int = 5,
        min_star: int = 0,
        min_level: int = 0,
        min_weapon_star: int = 0,
        min_ex_level: int = 0,
        max_friend_count: int = -1,
    ) -> str:
        """查「谁把这个学生挂在助战位」，返回好友码，可按玩法类型、练度下限与好友数上限筛选。

        当用户问「谁挂了若藻可以借」「借个 XX」「有没有大佬挂 XX 助战」时调用。
        **重要（区服与国际服子服）**：国际服分为 全球服 / 港澳台 / 韩服 / 亚服 / 北美服 5 个独立服务器，
        若用户只提「国际服」「海外服」而未指明具体子服，严禁猜测回退为全球服或国服，必须先反问用户确认具体子服后再调用。
        **重要（玩法类型）**：不同玩法的助战栏位互不通用（总力战含大决战 / 战术考试 / 无限制决战即制约解除 / 占领战 / 全部）。
        若用户未说明借哪种玩法，且配置开启了追问，本工具会返回 `need_clarification=True` 与 `ask_user`，
        请先向用户确认要借哪种玩法，拿到答复后带上 `assist_type` 再调用本工具。

        用户若给了练度要求（如「5星 Lv90 专2 EX5」），把对应数字填进参数，
        **这些是「至少」语义**，不是精确匹配。
        好友数上限默认按配置取 ≤45（避免查出一堆满好友玩家）；用户若明确说「好友不限」则传 0，
        说「好友<=40」则传 40，说「好友<40」则传 39。

        返回的好友码是**字母数字串**（如 abcd123），不是纯数字 QQ 号。

        Args:
            student(string): 学生名，任意区服叫法/绰号/形态都行（「泳装星野」也能认）。
            server(string): 8 个精确区服之一：官服(国服) / B服 / 日服 / 全球服 / 港澳台 / 韩服 / 亚服 / 北美服。默认国服；若用户仅说「国际服」切勿擅自选全球服，必须先反问具体子服。
            assist_type(string): 助战玩法类型，可选：总力战 / 大决战 / 战术考试 / 无限制决战 / 制约解除 / 占领战 / 全部。留空时若开启追问会先让用户选择。
            limit(int): 返回几名玩家，默认 5，最多 10。
            min_star(int): 最低星级，0 表示不限。
            min_level(int): 最低等级，0 表示不限。
            min_weapon_star(int): 最低专武星级，0 表示不限。
            min_ex_level(int): 最低 EX 技能等级，0 表示不限。
            max_friend_count(int): 好友数上限（≤ N）。-1 表示用插件配置默认（默认 45）；0 表示不限；正数表示好友数 ≤ 该值。

        Returns:
            JSON。players[] 含 nickname、friend_code、friend_count、comment 与该学生的星级/专武/技能/echelon_label；
            assist_type_label 与 filters 回显生效的筛选条件；展示时带上 attribution 来源。
        """
        raw_srv = str(server or "").strip()
        if not raw_srv:
            srv = 1
        else:
            parsed_srv, srv_status = _parse_strict_server_param(raw_srv)
            if srv_status == "ambiguous_intl":
                return json.dumps({
                    "ok": False,
                    "need_clarification": True,
                    "stop_retry": True,
                    "reason": "国际服存在多个独立服务器",
                    "choices": [label for _sid, label in arona.INTL_SERVER_CHOICES],
                    "ask_user": (
                        "国际服分为多个独立服务器，请问要查哪一个的助战？请告知："
                        "全球服 / 港澳台 / 韩服 / 亚服 / 北美服。"
                    ),
                }, ensure_ascii=False)
            if srv_status != "ok" or parsed_srv is None:
                return json.dumps({
                    "ok": False,
                    "need_clarification": True,
                    "stop_retry": True,
                    "reason": f"无法识别的服务器：{raw_srv}",
                    "choices": ["国服（官服）", "B服", "日服", "全球服", "港澳台", "韩服", "亚服", "北美服"],
                    "ask_user": (
                        f"无法识别服务器「{raw_srv}」，请问要查哪个服务器的助战？请告知："
                        "国服（官服）/ B服 / 日服 / 全球服 / 港澳台 / 韩服 / 亚服 / 北美服。"
                    ),
                }, ensure_ascii=False)
            srv = int(parsed_srv)

        await self._ensure_ready()
        stu, err = await self._resolve_student(student)
        if err:
            return json.dumps({"ok": False, "reason": err}, ensure_ascii=False)

        sid = int(stu["id"])
        name = stu["name"]
        n = max(1, min(int(limit or 5), 10))
        if int(max_friend_count) < 0:
            eff_mf = self._default_max_friends() if hasattr(self, "_default_max_friends") else 45
        else:
            eff_mf = int(max_friend_count)

        # 解析助战玩法类型
        atype: int | None = None
        raw_at = str(assist_type or "").strip()
        if raw_at:
            if raw_at.isdigit() and int(raw_at) in getattr(arona, "ASSIST_TYPE_LABEL", {}):
                atype = int(raw_at)
            else:
                _left, parsed_at = arona.extract_assist_type(raw_at)
                atype = parsed_at

        if atype is None:
            ask_type = self._assist_ask_type() if hasattr(self, "_assist_ask_type") else True
            if ask_type:
                mf_hint = f"好友≤{eff_mf}" if eff_mf > 0 else "好友不限"
                return json.dumps({
                    "ok": False,
                    "need_clarification": True,
                    "student_name": name,
                    "ask_user": (
                        f"你要借哪种玩法的「{name}」助战？请告诉我："
                        f"总力战（含大决战）/ 战术考试 / 无限制决战（制约解除）/ 占领战 / 全部"
                        f"（也可顺带说明区服与好友数要求，默认官服、{mf_hint}）。"
                    ),
                }, ensure_ascii=False)
            atype = getattr(arona, "DEFAULT_ASSIST_TYPE", 2)

        kwargs: dict = {"echelon_type": int(atype)}
        if eff_mf > 0:
            kwargs["max_friend_count"] = eff_mf
        try:
            try:
                res = await asyncio.to_thread(
                    arona.assist_players, srv, sid, 1, n,
                    min_star or None, min_level or None,
                    min_weapon_star or None, min_ex_level or None,
                    self.data_dir,
                    **kwargs,
                )
            except TypeError:
                res = await asyncio.to_thread(
                    arona.assist_players, srv, sid, 1, n,
                    min_star or None, min_level or None,
                    min_weapon_star or None, min_ex_level or None,
                    self.data_dir,
                )
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"ok": False, "reason": str(exc)}, ensure_ascii=False)
        res["student_name"] = name
        res["rendered"] = render.assist_page(res, arona.ASSIST_PAGE_SIZE)
        return json.dumps(res, ensure_ascii=False)

    @llm_tool(name="query_ba_review_card")
    async def query_ba_review_card(self, event: AstrMessageEvent, student: str) -> str:
        """查《蔚蓝档案》角色的「测评卡」——一张把强度评级、就业场合、抽取建议放在一起的图。

        当用户问「XX 值不值得抽」「XX 强不强」「XX 就业环境怎么样」「XX 泛用吗」
        「抽 XX 还是等 XX」这类**要评价、要结论**的问题时调用。本工具会把卡片图片
        直接发到当前会话，你只需要接着用一两句话点出结论。

        **工具分工（重要）**：
        - 具体数值 / 倍率 / 面板 → query_ba_skill、query_ba_stats。**不要**用本工具报数值。
        - 配队手法 / 这期作业 / 一档怎么上 → search_ba_guide。
        - 「值不值得抽」「强不强」「怎么就业」→ 本工具（发卡 + 你补一句）。
        卡片只覆盖一部分角色；返回 ok=false 时如实说没有，**不要自己编强度结论**。

        卡片来源：gamekee 碧蓝档案 wiki 的「角色评分」专栏（校委会攻略组制作），
        按学园分篇，评分口径是日服环境，国服可当千里眼看。

        Args:
            student(string): 角色名，任意区服叫法/绰号/形态都行
                （「康娜（泳装）」「水局」「星野泳装」「ワカモ」）。

        Returns:
            JSON。ok=true 表示卡片已经发出：`name` 是国服译名，`version` 是角评版本，
            `attribution` 是必须转达的来源行，`url` 是原图地址，`hint` 说明接下来怎么说话。
            ok=false 时给出 reason / suggest。
        """
        res = await self._review_card(student)
        if not res.get("ok"):
            return json.dumps({
                "ok": False,
                "reason": res.get("reason") or "查不到测评卡",
                "name": res.get("name"),
                "suggest": res.get("suggest") or [],
                "hint": "如实告诉用户这个角色没有测评卡（可以给 suggest）；不要自己编强度 / 抽取结论。",
            }, ensure_ascii=False)

        url = res.get("image") or ""
        path = res.get("image_path") or ""
        sent = "failed"
        error = ""
        try:
            comp = Image.fromFileSystem(path) if path else Image.fromURL(url)
            await event.send(MessageChain([comp]))
            sent = "ok"
        except Exception as exc:  # noqa: BLE001
            error = str(exc)

        return json.dumps({
            "ok": True,
            "sent": sent,
            "name": res.get("name"),
            "raw_name": res.get("raw_name"),
            "version": res.get("version"),
            "article_title": res.get("article_title"),
            "attribution": res.get("attribution"),
            "url": url,
            "error": error or None,
            "hint": ("卡片已发出。用一两句话点出卡片上的关键结论（总力战/大决战评级、就业场合、"
                     "抽取与培养建议），不要复述整张卡，也不要自己补充卡片以外的数值。"
                     if sent == "ok" else
                     "图片没发出去。把 attribution 和 url 一起给用户，让他自己点开看；"
                     "不要凭空复述卡片内容。"),
        }, ensure_ascii=False)

    @llm_tool(name="query_ba_student_card")
    async def query_ba_student_card(
        self,
        event: AstrMessageEvent,
        student: str,
        include_review: bool = True,
    ) -> str:
        """生成并直接发送《蔚蓝档案》角色的高清综合卡片长图（含测评卡、养成材料、装备设计图、完整技能、角色档案、专武、羁绊、喜欢的礼物、互动家具）。

        当用户想要「看 XX 的综合图鉴卡 / 角色卡片 / 一图流」或希望一次性看全角色档案、材料、技能与礼物时调用。
        本工具会把 PNG 卡片直接发到当前会话。

        Args:
            student(string): 角色名，任意区服叫法/绰号/形态/ID 都行（如「若藻」「满（礼服）」「水星野」）。
            include_review(bool): 若有 gamekee 测评卡，是否在综合卡片顶部自动拼接，默认 True。

        Returns:
            JSON。ok=true 且 sent="ok" 表示高清综合卡片已发到会话；ok=false 时给出 reason / suggest。
        """
        res = await self._student_card(student, include_review=include_review)
        if not res.get("ok"):
            return json.dumps({
                "ok": False,
                "reason": res.get("reason") or "卡片生成失败",
                "suggest": res.get("suggest") or [],
                "hint": "把 reason 和 suggest（若有）转告用户确认角色名。",
            }, ensure_ascii=False)

        path = res.get("image_path") or ""
        sent = "failed"
        error = ""
        try:
            await event.send(MessageChain([Image.fromFileSystem(path)]))
            sent = "ok"
        except Exception as exc:  # noqa: BLE001
            error = str(exc)

        return json.dumps({
            "ok": True,
            "sent": sent,
            "name": res.get("name"),
            "card_code": res.get("card_code"),
            "has_review": bool(res.get("has_review")),
            "cached": bool(res.get("cached")),
            "elapsed_ms": res.get("elapsed_ms"),
            "attribution": res.get("attribution"),
            "error": error or None,
            "hint": ("综合卡片已发出。简短回应即可，不必重复抄写卡片上的全部内容。"
                     if sent == "ok" else
                     f"卡片已生成但发送失败（{error}），请如实告知用户。"),
        }, ensure_ascii=False)

    @llm_tool(name="query_ba_student_info")
    async def query_ba_student_info(
        self,
        event: AstrMessageEvent,
        student: str,
        section: str = "profile",
        level: int = 90,
        star: int = 5,
    ) -> str:
        """查询《蔚蓝档案》角色的档案、喜欢礼物、养成材料、困难本碎片刷取或召唤物数据。

        根据用户问题选择 `section`：
        - `profile`: 完整角色档案（学院/年级/社团/CV/原画/生日/身高/爱好/简介/实装日期/纪念大厅/互动家具/羁绊奖励）
        - `gifts`: 喜欢的礼物（按 +240 / +180 / +60 / +40 档位与通用高好感礼物）
        - `materials`: 拉满养成材料汇总（EX 1→5、NS/PS/SUB 1→10×3、能力解放 0→25、爱用品、3槽装备设计图 T1→T10 与信用点）
        - `farm`: 神名文字（碎片）可在哪几关 Hard 困难本刷取，以及获取途径（常驻/限定/商店等）
        - `summons`: 召唤物面板与技能（如伊吕波虎丸、日富美佩洛洛、歌原炮台等）

        Args:
            student(string): 角色名，任意区服叫法/绰号/形态/ID 均可。
            section(string): 查询分区，可选 `"profile"` / `"gifts"` / `"materials"` / `"farm"` / `"summons"`，默认 `"profile"`。
            level(int): 仅 `section="summons"` 生效，召唤物等级（默认 90）。
            star(int): 仅 `section="summons"` 生效，星级（默认 5）。

        Returns:
            JSON，含结构化字段与 `rendered` 成品文本，展示时保留 attribution 来源。
        """
        sec = str(section or "profile").strip().lower()
        res = await self._wiki_student_info(student, sec, level=level, star=star)
        if res.get("ok"):
            renderer = {
                "profile": render.student_profile,
                "gifts": render.student_gifts,
                "materials": render.student_materials,
                "farm": render.student_farm_stages,
                "summons": render.student_summons,
            }.get(sec)
            if renderer:
                res["rendered"] = renderer(res)
        return json.dumps(res, ensure_ascii=False)

    @llm_tool(name="query_ba_birthdays")
    async def query_ba_birthdays(
        self,
        event: AstrMessageEvent,
        days: int = 14,
    ) -> str:
        """查询《蔚蓝档案》今天及未来 N 天内过生日的学生列表。

        当用户问「今天谁过生日」「最近有哪位学生过生日」「这周学生生日」时调用。

        Args:
            days(int): 往后查询的天数（1~60），默认 14 天。

        Returns:
            JSON，含按日期排序的 `birthdays` 列表与 `rendered` 成品文本。
        """
        n = max(1, min(int(days or 14), 60))
        res = await self._wiki_birthdays(n)
        if res.get("ok"):
            res["rendered"] = render.upcoming_birthdays(res)
        return json.dumps(res, ensure_ascii=False)

    @llm_tool(name="query_ba_boss")
    async def query_ba_boss(
        self,
        event: AstrMessageEvent,
        keyword: str,
    ) -> str:
        """查询《蔚蓝档案》总力战 / 大决战 / 制约解除决战 / 综合战术测试 Boss 的属性与技能机制。

        当用户问「大蛇是什么甲」「INS 以上什么攻击类型」「鸡斯拉机制」「赛特技能」「这期演习规则」时调用。
        支持中/英/日名及常见简称（大蛇/球/黑白/主教/鸡斯拉/格兹/教皇/气垫船/黑猫/赛特/霍克玛/蒂法雷特/回转/霍德/格武拉/耶索德等）。

        Args:
            keyword(string): Boss 名称或常见简称。

        Returns:
            JSON，含攻击类型（含 INS+ 攻击变化）、护甲、地形、战斗时长、最高难度与技能/规则列表及 `rendered`。
        """
        res = await self._wiki_boss(keyword)
        if res.get("ok"):
            res["rendered"] = render.boss_info(res)
        return json.dumps(res, ensure_ascii=False)

    @llm_tool(name="query_ba_schedule")
    async def query_ba_schedule(
        self,
        event: AstrMessageEvent,
        server: str = "国服",
    ) -> str:
        """查询《蔚蓝档案》指定区服的当前及预告活动、卡池与总力战/大决战日程。

        当用户问「日服现在什么卡池」「国际服有什么活动」「国服当前/下期总力战和大决战是什么」时调用。
        日服/国际服来自 SchaleDB config；国服/B服结合什亭之匣实时赛期，不编造缺失日程。

        Args:
            server(string): 区服，可选 国服 / 官服 / B服 / 日服 / 国际服(全球)，默认国服。

        Returns:
            JSON，含 `gacha`、`events`、`raids`、`upcoming_raids` 与 `rendered` 成品文本。
        """
        res = await self._wiki_schedule(server or "国服")
        if res.get("ok"):
            res["rendered"] = render.schedule_text(res)
        return json.dumps(res, ensure_ascii=False)

    @llm_tool(name="filter_ba_students")
    async def filter_ba_students(
        self,
        event: AstrMessageEvent,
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
    ) -> str:
        """按多维条件筛选《蔚蓝档案》学生图鉴（攻击类型 / 护甲 / 职业 / 前锋后援 / 学院 / 地形适性 / 武器 / 限定）。

        当用户问「有哪些神秘室内 S 以上输出」「三一有哪些治疗」「爆发轻甲前排有哪些」「有哪些限定学生」时调用。
        所有条件留空表示不限制，支持中英文及常用简称；`min_adapt="SS"` 自动按专3 地形判定。

        Args:
            bullet(string): 攻击类型（爆炸/贯通/神秘/振动 或英文）。
            armor(string): 护甲类型（轻型护甲/重型装甲/特殊装甲/弹性装甲/复合装甲 或简称）。
            role(string): 职业（输出/坦克/治疗/辅助/战术支援）。
            squad(string): 部队类型（前锋/后援 或 striker/special）。
            school(string): 学院（三一/格黑娜/千年/阿拜多斯/百鬼夜行/山海经/红冬/瓦尔基里/SRT/阿里乌斯/联动 等）。
            terrain(string): 地形（市区/室外/室内）。
            min_adapt(string): 配合 `terrain` 的最低地形适性（SS/S/A/B/C/D），默认 `"S"`。
            weapon(string): 武器类型（AR/SMG/SR/SG/HG/MG/GL/RL/MT/RG/FT）。
            limited(string): 获取/限定类型（限定/常驻/FES/活动/档案招募 等）。
            limit(int): 最多返回多少名学生，默认 30，最大 60。

        Returns:
            JSON，含总数 `total`、筛选结果 `students` 与 `rendered` 成品文本。
        """
        res = await self._wiki_filter(
            bullet=bullet, armor=armor, role=role, squad=squad, school=school,
            terrain=terrain, min_adapt=min_adapt, weapon=weapon, limited=limited,
            limit=max(1, min(int(limit or 30), 60)),
        )
        if res.get("ok"):
            res["rendered"] = render.filter_students(res)
        return json.dumps(res, ensure_ascii=False)

    @llm_tool(name="compare_ba_students")
    async def compare_ba_students(
        self,
        event: AstrMessageEvent,
        student_a: str,
        student_b: str,
        level: int = 90,
        star: int = 5,
        ue_tier: int = 4,
        weapon_level: int = -1,
        bond_level: int = 50,
    ) -> str:
        """在相同练度口径下并排对比两名《蔚蓝档案》学生的局外面板与局内面板差异。

        当用户问「未花和若藻面板谁高」「对比一下水星野和临战星野的面板」「A 和 B 谁攻击高」时调用。
        若用户问的是「谁更值得抽/强度评价」，可配合 query_ba_review_card 一起参考。

        Args:
            student_a(string): 第一名学生名（任意语言/绰号/形态）。
            student_b(string): 第二名学生名（任意语言/绰号/形态）。
            level(int): 统一等级 1~90，默认 90。
            star(int): 统一星级 1~5，默认 5。
            ue_tier(int): 统一专精阶位 0~4，默认 4。
            weapon_level(int): 统一武器等级；-1 表示按该阶位上限满级（专4=60）。
            bond_level(int): 统一好感每份等级，默认 50。

        Returns:
            JSON，含双方局外/局内面板、逐项差值 `diff`、关键优势项 `advantages` 及 `rendered` 成品文本。
        """
        opts: dict = {
            "level": level,
            "star": star,
            "ue_tier": ue_tier,
            "bond_level": bond_level,
        }
        if weapon_level >= 0:
            opts["weapon_level"] = weapon_level
        res = await self._wiki_compare(student_a, student_b, **opts)
        if res.get("ok"):
            res["rendered"] = render.compare_students(res)
        return json.dumps(res, ensure_ascii=False)
