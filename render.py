"""渲染层：所有给人看的文本集中在这里（含错误与候选提示）。

规则：
  - 数据类输出统一带来源行「数据来源：什亭之匣 https://arona.icu」
  - 助战分页固定格式「第 X/Y 页 · 共 N 人 · 每页 10」
  - 措辞即行为（tests/golden.md 逐条核对），改动这里等于改用户看到的结果

只做字符串拼装，不发请求、不读磁盘；需要角色名时由调用方传 name_of(id)。
"""

from __future__ import annotations

from typing import Callable

ATTRIBUTION = "数据来源：什亭之匣 https://arona.icu"
ATTRIBUTION_SCHALE = "数据来源：SchaleDB https://schaledb.com"


# ------------------------------------------------------------------ 用法与提示
def main_help() -> str:
    return (
        "用法：/ba <角色> [槽位] [等级] 或 /ba <子指令>（也支持免斜杠直接问，如「若藻面板」「借水星野」）\n"
        "【查询指令（所有人可用）】\n"
        "  /ba 技能 <角色> [槽位] [等级]   技能概览或逐级数值（可省略「技能」，如 /ba 若藻 ns）\n"
        "  /ba 卡片 <角色> [重绘]          高清综合卡片长图（直接发角色名也能出图）\n"
        "  /ba 面板 <角色> [练度参数]      局外 + 局内面板（支持 /ba 局外面板、/ba 局内面板）\n"
        "  /ba 测评 <角色>                 角色测评卡（强度/就业/抽取建议）\n"
        "  /ba 档案|礼物|材料|碎片|召唤物 <角色>  角色养成与羁绊\n"
        "  /ba 生日 [天数]                 近期过生日学生列表（默认 14 天）\n"
        "  /ba 总力战 [区服] [期数] [档位]  当期总力战档线、各难度人数与榜首配队\n"
        "  /ba 大决战 [区服] [期数] [档位]  大决战档线与榜首配队（支持期数/档位如 22 二档）\n"
        "  /ba 借 <学生> [区服] [玩法] [练度]  查助战好友码（/ba 下页 / /ba 上页 翻页）\n"
        "  /ba 查玩家 <好友码> [区服]      查玩家档案/助战（/ba 刷新好友码 强制刷新）\n"
        "  /ba boss <名> | /ba 日程 [区服] | /ba 筛选 <条件> | /ba 对比 <A> <B>\n"
        "  /ba 攻略 <关键词>               搜 B 站作业视频\n"
        "【维护指令（仅管理员可用）】\n"
        "  /ba 字体 [修复]                 检查或下载修复 CJK 字体\n"
        "  /ba 卡片状态                    查看 SQLite 综合卡片库就绪进度、排版版本与磁盘占用\n"
        "  /ba 卡片预生成 [强制|停止]       触发增量/全量卡片预构建或停止任务\n"
        "  /ba 卡片重绘 <角色>             强制重绘单张角色综合卡片并更新索引\n"
        "  /ba 刷新数据 [缓存|强制]        刷新上游数据源并清理内存缓存\n"
        "  /ba 清缓存 [内存|查询|会话|素材|测评图|全部]  按分类清理内存或磁盘素材缓存"
    )


def skill_usage() -> str:
    return (
        "用法：/ba 技能 <角色> [槽位] [等级]（也可省略「技能」直接发 /ba 若藻 ns）\n"
        "例：/ba 技能 若藻\n"
        "    /ba 技能 若藻 ns\n"
        "    /ba Swimsuit Hoshino ex 5"
    )


def admin_only(action: str = "") -> str:
    if action:
        return f"该维护指令（{action}）仅限管理员使用。"
    return "该维护指令仅限管理员使用。"


def stats_usage() -> str:
    return (
        "用法：/ba 面板|局外面板|局内面板 <学生> [Lv90] [5星] [专4] [武器60] [装备10/10/9] [能力解放25/25/25] [无专武] [无爱用品]\n"
        "例：/ba 面板 爱丽丝（临战）\n"
        "默认就是满配：Lv90 · 5★ · 专4/武器60 · T10/T10/T10 · 爱用品 · 好感吃满（含全部皮肤） · 能力解放25 · 技能10\n"
        "技能加成按 技能N 取对应等级（1~10，默认满级），例：/ba 面板 爱丽丝（临战） 技能1"
        "\n不按区服是否实装过滤；想改口径直接写参数，例：/ba 面板 ツムギ 装备10/9/9 好感50"
    )


def _potential_text(value) -> str:
    """能力解放：三项各自独立，全同则只写一个数字。"""
    if isinstance(value, dict):
        nums = [int(value.get(k, 0) or 0) for k in ("MaxHP", "AttackPower", "HealPower")]
        if len(set(nums)) == 1:
            return str(nums[0])
        return "生命%d/攻击%d/治愈%d" % tuple(nums)
    try:
        return str(int(value or 0))
    except (TypeError, ValueError):
        return "0"



def _render_stat_grid(full: dict, derived: dict) -> list[str]:
    from .sources.stats import FULL_STATS

    rows = [(label, full.get(label, "-")) for _k, label, _d, _p in FULL_STATS]
    pairs = []
    for i in range(0, len(rows), 2):
        left = rows[i]
        right = rows[i + 1] if i + 1 < len(rows) else None
        pairs.append((left, right))

    def cell(row) -> str:
        if not row:
            return ""
        label, text = row
        width = 10 if len(label) <= 5 else 12
        return f"{label:<{width}}{text}"

    lines = []
    extra = {"防御力": derived.get("防御伤害减免"), "稳定值": derived.get("最低伤害")}
    for left, right in pairs:
        left_label, left_value = left
        if extra.get(left_label):
            left_value = f"{left_value} ({extra[left_label]})"
        row_l = (left_label, left_value)
        row_r = right
        if row_r and extra.get(row_r[0]):
            row_r = (row_r[0], f"{row_r[1]} ({extra[row_r[0]]})")
        lines.append((cell(row_l) + "    " + cell(row_r)).rstrip())
    return lines


def _terrain_str(terrain: dict) -> str:
    return (
        f"市区{terrain.get('Street', '-')}/"
        f"室外{terrain.get('Outdoor', '-')}/"
        f"室内{terrain.get('Indoor', '-')}"
    )


def stats_text(payload: dict) -> str:
    """面板输出：严格区分【局外面板】与【局内面板】，同时兼容旧单表结构。"""
    build = payload.get("build") or {}
    profile = payload.get("profile") or {}
    tiers = build.get("equipment_tiers") or []
    tier_txt = "/".join(f"T{t}" for t in tiers) if tiers else "-"
    weapon = int(build.get("weapon_level", 0) or 0)
    ue_tier = int(build.get("ue_tier", 0) or 0)
    bits = [
        f"Lv{build.get('level', '-')}",
        f"{build.get('star', '-')}★",
        (f"专{ue_tier}/武器{weapon}" if ue_tier else ("无专武" if weapon == 0 else f"武器{weapon}")),
        tier_txt,
        f"好感{int(build.get('bond_total', build.get('bond_level', 0)) or 0)}",
        "爱用品" if build.get("favorite_item") else "无爱用品",
        "能力解放" + _potential_text(build.get("potential")),
        f"技能{build.get('skill_level', 10)}",
    ]
    squad_part = f"   部队 {profile.get('squad')}" if profile.get("squad") else ""
    type_line = (
        f"攻击类型 {profile.get('bullet', '-')}   装甲 {profile.get('armor', '-')}"
        f"   职业 {profile.get('role', '-')}{squad_part}"
    )

    lobby = payload.get("lobby")
    battle = payload.get("battle")
    mode = str(payload.get("mode") or "both").lower()

    # 兼容测试里无 lobby/battle 的旧结构
    if not isinstance(lobby, dict) and not isinstance(battle, dict):
        terrain = profile.get("terrain") or {}
        type_line2 = (
            f"学院 {profile.get('school', '-')}   站位 {profile.get('position', '-')}"
            f"   地形 {_terrain_str(terrain)}"
        )
        lines = _render_stat_grid(payload.get("stats_full_text") or {}, payload.get("derived") or {})
        support = payload.get("support_bonus") or {}
        if support:
            lines.append("")
            lines.append("作为支援时给前排：" + "  ".join(f"{k}+{v:,}" for k, v in support.items()))
        return (
            f"「{payload.get('name', '?')}」面板\n"
            f"{' · '.join(bits)}\n"
            f"{type_line}\n{type_line2}\n\n"
            + "\n".join(lines)
            + f"\n\n{ATTRIBUTION_SCHALE}"
        )

    title_map = {
        "lobby": f"「{payload.get('name', '?')}」局外面板（大厅）",
        "battle": f"「{payload.get('name', '?')}」局内面板（战斗）",
        "both": f"「{payload.get('name', '?')}」局外 / 局内面板",
    }
    base_terrain = (
        (lobby or {}).get("terrain")
        if mode == "lobby"
        else (battle or lobby or {}).get("terrain")
    ) or (profile.get("terrain") or {})
    type_line2 = (
        f"学院 {profile.get('school', '-')}   站位 {profile.get('position', '-')}"
        f"   地形 {_terrain_str(base_terrain)}"
    )

    body: list[str] = []
    support = payload.get("support_bonus") or {}

    if mode in ("both", "lobby") and isinstance(lobby, dict):
        body.append(
            f"【局外面板（大厅/纯养成）】地形 {_terrain_str(lobby.get('terrain') or {})}"
        )
        body.extend(_render_stat_grid(lobby.get("stats_full_text") or {}, lobby.get("derived") or {}))
        if support:
            body.append(
                "作为支援时给前排（按局外面板折算）："
                + "  ".join(f"{k}+{v:,}" for k, v in support.items())
            )

    if mode in ("both", "battle") and isinstance(battle, dict):
        if body:
            body.append("")
        body.append(
            f"【局内面板（战斗/含被动&专2&辅助自Buff、专3地形、专4克制）】"
            f"地形 {_terrain_str(battle.get('terrain') or {})}"
        )
        diff = payload.get("diff") or {}
        terrain_diff = payload.get("terrain_diff") or {}
        if mode == "both":
            changes = []
            for _k, info in diff.items():
                if not isinstance(info, dict):
                    continue
                delta_t = info.get("delta_text") or ""
                changes.append(
                    f"{info.get('label', _k)} {info.get('lobby_text', '')}→{info.get('battle_text', '')}"
                    + (f" ({delta_t})" if delta_t else "")
                )
            for _tk, td in terrain_diff.items():
                if isinstance(td, dict):
                    changes.append(f"{td.get('label', _tk)}地形 {td.get('lobby', '')}→{td.get('battle', '')}")
            if changes:
                body.append("局内变化项：" + "；".join(changes))
            else:
                body.append("局内变化项：无常驻被动/专武战斗增益差异")
        body.extend(_render_stat_grid(battle.get("stats_full_text") or {}, battle.get("derived") or {}))
        if mode == "battle" and support:
            body.append(
                "作为支援时给前排（按局外面板折算）："
                + "  ".join(f"{k}+{v:,}" for k, v in support.items())
            )

    return (
        f"{title_map.get(mode, title_map['both'])}\n"
        f"{' · '.join(bits)}\n"
        f"{type_line}\n{type_line2}\n\n"
        + "\n".join(body)
        + f"\n\n{ATTRIBUTION_SCHALE}"
    )


def assist_usage() -> str:
    return (
        "用法：/ba 借 <学生> [区服] [玩法类型] [5星] [Lv90] [专2] [EX5] [好友<=40 / 好友不限]\n"
        "例：/ba 借 若藻 总力战（默认好友≤45，避免满好友）\n"
        "    /ba 借 泳装星野 全球服 无限制决战 5星 Lv90 专3 EX5 好友<=40\n"
        "    /ba 借 若藻 全部 好友不限\n"
        "玩法类型：总力战（含大决战）/ 战术考试 / 无限制决战（制约解除）/ 占领战 / 全部\n"
        "8 个精确区服：官服(国服) / B服 / 日服 / 全球服 / 港澳台 / 韩服 / 亚服 / 北美服（写「国际服」将自动反问具体子服）\n"
        "翻页：/ba 下页  /  /ba 上页"
    )


def assist_ask_type(student_name: str) -> str:
    return (
        f"你要借哪种玩法的「{student_name}」助战？直接回复编号或类型即可：\n"
        "1. 总力战（含大决战）\n"
        "2. 战术考试\n"
        "3. 无限制决战（制约解除）\n"
        "4. 占领战\n"
        "5. 全部"
    )


def assist_ask_server(
    student_name: str,
    choices: tuple[tuple[int, str], ...] | list | None = None,
) -> str:
    opts = tuple(choices) if choices else (
        (5, "全球服"),
        (6, "港澳台"),
        (7, "韩服"),
        (8, "亚服"),
        (9, "北美服"),
    )
    lines = [
        f"国际服分为多个独立服务器，请问要查哪个子服的「{student_name}」助战？直接回复编号或区服名即可（每日查询额度有限，确认后再查）：",
    ]
    for i, (_sid, label) in enumerate(opts, start=1):
        lines.append(f"{i}. {label}")
    lines.append("（也可发 /ba <编号或区服名>，如 2 / 港澳台 / 北美服 / 韩服）")
    return "\n".join(lines)


def guide_usage() -> str:
    return "用法：/ba 攻略 <关键词>，例：/ba 攻略 国服 大决战 大蛇"


def no_page_state() -> str:
    return "没有可翻页的查询。先发 /ba 借 <学生> [条件]"


def page_edge(direction: int, total_pages: int) -> str:
    """direction<0 越下界，>0 越上界。"""
    if direction < 0:
        return f"已经是第一页了（共 {total_pages} 页）"
    return f"已经是最后一页了（共 {total_pages} 页）"


def raid_failed(reason) -> str:
    return f"查询失败：{reason}"


def search_failed(reason) -> str:
    return f"搜索失败：{reason}"


def resolve_failed(kind: str | None, suggest: list[str] | None) -> str:
    """名字没解析出来时给用户的话。

    - 形态词不认识（kind=variant）-> 「你是否想找：...」
    - 连基名都对不上（typ / typo）-> 「没有查询到此学生，建议检查拼写」
    """
    sug = suggest or []
    if kind == "variant":
        return "你是否想找：" + "、".join(sug) if sug else "没有查询到此学生，建议检查拼写"
    msg = "没有查询到此学生，建议检查拼写"
    if sug:
        msg += "\n你是不是想找：" + "、".join(sug)
    return msg


def skill_not_found(reason, suggest: list[str] | None) -> str:
    text = str(reason or "")
    msg = text if text.startswith("没查到") else f"没查到：{text}"
    if suggest:
        msg += "\n你是不是想找：" + "、".join(suggest)
    return msg


# ------------------------------------------------------------------ 技能
def skill_text(result: dict) -> str:
    """技能概览或某个槽位逐级数值。"""
    lines = [f"{result['name']}"]
    aliases = result.get("aliases") or {}
    others = [f"{k}:{v}" for k, v in aliases.items() if v and v != result["name"]]
    if others:
        lines.append("（" + " / ".join(others) + "）")

    skill_info = result.get("skill")
    if not skill_info:
        for s in result.get("skills", []):
            flag = "" if s.get("has_numbers") else "（无数值）"
            lines.append(f"· {s['slot_cn']}：{s['name']}{flag}")
        lines.append("加槽位看数值，例：/ba 若藻 ns")
        return "\n".join(lines)

    lines.append(f"【{skill_info['slot_cn']}】{skill_info['name']}")
    for lv, desc in skill_info.get("levels", {}).items():
        lines.append(f"Lv{lv}: {desc}")
    return "\n".join(lines)


# ------------------------------------------------------------------ 大决战 / 总力战榜单
_STATUS_CN = {
    "ongoing": "进行中",
    "ended": "已结束",
    "upcoming": "未开始",
    "unknown": "",
}


def _fmt_int(v) -> str:
    if isinstance(v, (int, float)):
        return f"{int(v):,}"
    return str(v) if v is not None else "-"


def _fmt_tier_line(tl: dict) -> str:
    label = tl.get("label") or f"{tl.get('tier', '?')}档"
    rank = tl.get("rank")
    score = tl.get("score")
    rank_s = f"#{_fmt_int(rank)}" if rank is not None else ""
    score_s = _fmt_int(score)
    line = f"  {label}（{rank_s}）：{score_s}" if rank_s else f"  {label}：{score_s}"
    extras = []
    if tl.get("hard"):
        extras.append(str(tl["hard"]))
    if tl.get("battle_time"):
        extras.append(str(tl["battle_time"]))
    if extras:
        line += f" [{' · '.join(extras)}]"
    return line


def raid_teams(result: dict, name_of: Callable[[object], str]) -> str:
    boss = {b["group"]: b for b in result.get("boss_info") or []}
    lines = [
        f"{result['server']} 大决战 season {result['season']}"
        + (f"（{result['season_range']}）" if result.get("season_range") else "")
    ]
    tier_lines = result.get("tier_lines") or []
    if tier_lines:
        lines.append("【档线】")
        for tl in tier_lines:
            lines.append(_fmt_tier_line(tl))
    for p in result.get("players") or []:
        lines.append(f"#{p['rank']} {p['nickname']} — {p['score']}")
        for gi in sorted(p.get("teams") or {}):
            t = p["teams"][gi]
            b = boss.get(gi, {})
            head = f"  {b.get('armor', '甲' + str(gi))}"
            if b.get("max_difficulty_label"):
                head += f"（上限 {b['max_difficulty_label']}）"
            who = "、".join(
                name_of(c["id"]) + ("(借)" if c.get("borrowed") else "")
                for c in t["characters"]
            )
            lines.append(f"{head}：{who}")
            if t.get("support"):
                back = "、".join(
                    name_of(c["id"]) + ("(借)" if c.get("borrowed") else "")
                    for c in t["support"]
                )
                if back:
                    lines.append(f"    后排：{back}")
    lines.append("")
    lines.append(ATTRIBUTION)
    lines.append("作业主观性大，box/练度/手法都不同，仅供参考。")
    return "\n".join(lines)


def total_assault_summary(result: dict, name_of: Callable[[object], str]) -> str:
    """渲染总力战综合情报（Boss、时间、档线、各难度通关人数、榜首配队、下期预告）。"""
    title = f"{result.get('server', '国服')} 总力战 season {result.get('season', '?')}"
    if result.get("boss"):
        title += f" · {result['boss']}"
    if result.get("map"):
        title += f"（{result['map']}）"
    status_txt = _STATUS_CN.get(str(result.get("status") or ""), "")
    if status_txt:
        title += f" [{status_txt}]"
    lines = [title]
    if result.get("season_range"):
        lines.append(f"时间：{result['season_range']}")

    tier_lines = result.get("tier_lines") or []
    if tier_lines:
        lines.append("【档线】")
        for tl in tier_lines:
            lines.append(_fmt_tier_line(tl))
    if result.get("total_players") is not None:
        lines.append(f"总参与人数：{_fmt_int(result['total_players'])}")

    diffs = result.get("difficulties") or []
    if diffs:
        lines.append("【各难度通关人数】")
        for d in diffs:
            hard = d.get("hard") or "?"
            cnt = f"{_fmt_int(d['count'])} 人" if d.get("count") is not None else "人数未知"
            parts = []
            if d.get("max_score") is not None:
                parts.append(f"最高 {_fmt_int(d['max_score'])}")
            if d.get("min_score") is not None:
                parts.append(f"最低 {_fmt_int(d['min_score'])}")
            extra = f"（{' / '.join(parts)}）" if parts else ""
            lines.append(f"  {hard}：{cnt}{extra}")

    players = result.get("players") or []
    if players:
        lines.append("【榜首配队】")
        for p in players:
            meta = []
            if p.get("hard"):
                meta.append(str(p["hard"]))
            if p.get("battle_time"):
                meta.append(str(p["battle_time"]))
            tag = f" [{' · '.join(meta)}]" if meta else ""
            lines.append(f"  #{p.get('rank', '?')} {p.get('nickname', '?')} — {_fmt_int(p.get('score'))}{tag}")
            tries = p.get("tries") or []
            for idx, tr in enumerate(tries, start=1):
                who = "、".join(
                    name_of(c["id"]) + ("(借)" if c.get("borrowed") else "")
                    for c in (tr.get("characters") or [])
                )
                back = "、".join(
                    name_of(c["id"]) + ("(借)" if c.get("borrowed") else "")
                    for c in (tr.get("support") or [])
                )
                prefix = f"    第{tr.get('try', idx)}刀：" if len(tries) > 1 else "    前排："
                if who:
                    lines.append(f"{prefix}{who}")
                if back:
                    lines.append(f"    后排：{back}")

    nxt = result.get("next_season")
    if isinstance(nxt, dict) and nxt.get("season"):
        nxt_line = f"下期预告：season {nxt['season']}"
        if nxt.get("boss"):
            nxt_line += f" · {nxt['boss']}"
        if nxt.get("map"):
            nxt_line += f"（{nxt['map']}）"
        if nxt.get("season_range"):
            nxt_line += f"（{nxt['season_range']}）"
        lines.append(nxt_line)

    if result.get("notice"):
        lines.append(f"注：{result['notice']}")

    lines.append("")
    lines.append(result.get("attribution") or ATTRIBUTION)
    lines.append("作业主观性大，box/练度/手法都不同，仅供参考。")
    return "\n".join(lines)


# ------------------------------------------------------------------ 玩家查询 / 刷新好友码
def player_usage() -> str:
    return (
        "用法：/ba 查玩家 <好友码> <区服>\n"
        "例：/ba 查玩家 abcd123 国服   /ba 查玩家 p6xq9v2 B服   /ba 查玩家 abcd123 港澳台\n"
        "支持区服：国服（自动涵盖官服/B服）/ 日服 / 全球服 / 港澳台 / 韩服 / 亚服 / 北美服\n"
        "好友码为字母数字串（如 7 位 abcd123），不支持昵称查询；未写区服或仅写「国际服」将先反问确认以节省每日额度。"
    )


def refresh_usage() -> str:
    return (
        "用法：/ba 刷新好友码 <好友码> <区服>\n"
        "例：/ba 刷新好友码 abcd123 国服   /ba 刷新好友码 p6xq9v2 B服\n"
        "支持区服：国服（自动涵盖官服/B服）/ 日服 / 全球服 / 港澳台 / 韩服 / 亚服 / 北美服\n"
        "强制向什亭之匣刷新该好友码的最新档案与助战位；未写区服或仅写「国际服」将先反问确认以节省每日额度。"
    )


def player_ask_server(
    code: str,
    kind: str = "missing",
    choices: tuple[tuple[int, str], ...] | list | None = None,
    *,
    refresh: bool = False,
) -> str:
    act = "刷新好友码" if refresh else "查询好友码"
    if kind == "intl":
        opts = tuple(choices) if choices else (
            (5, "全球服"),
            (6, "港澳台"),
            (7, "韩服"),
            (8, "亚服"),
            (9, "北美服"),
        )
        lines = [
            f"国际服分为多个独立服务器，请问要{act} {code} 的哪一个子服？直接回复编号或区服名即可（每日查询额度有限，确认后再查）：",
        ]
        hint = "（也可发 /ba <编号或区服名>，如 2 / 港澳台 / 北美服 / 韩服）"
    else:
        opts = tuple(choices) if choices else (
            (1, "国服（官服/B服）"),
            (3, "日服"),
            (5, "全球服"),
            (6, "港澳台"),
            (7, "韩服"),
            (8, "亚服"),
            (9, "北美服"),
        )
        lines = [
            f"请问要{act} {code} 属于哪个服务器？直接回复编号或区服名即可（国服自动涵盖官服/B服；每日查询额度有限，确认后再查）：",
        ]
        hint = "（也可发 /ba <编号或区服名>，如 1 / B服 / 港澳台 / 北美服）"
    for i, (_sid, label) in enumerate(opts, start=1):
        lines.append(f"{i}. {label}")
    lines.append(hint)
    return "\n".join(lines)


def player_detail(
    res: dict,
    name_of: Callable[[object], str],
    *,
    refreshed: bool = False,
    rank_res: dict | None = None,
) -> str:
    """渲染玩家档案、助战位及排名/总力战历史信息。"""
    prof = res.get("profile") or (rank_res or {}).get("profile") or {}
    srv = res.get("server") or prof.get("server") or (rank_res or {}).get("server") or "国服"
    code = res.get("friend_code") or (rank_res or {}).get("friend_code") or "?"
    tag = "（已强制刷新）" if (refreshed or res.get("refreshed")) else ""
    nick = prof.get("nickname") or "未知昵称"
    lv = prof.get("level")
    head = f"{srv} 玩家「{nick}」{tag}"
    if lv:
        head += f" · Lv{lv}"
    lines = [head, f"好友码：{code}"]

    meta_bits = []
    if prof.get("clan_name"):
        meta_bits.append(f"社团：{prof['clan_name']}")
    if prof.get("friend_count") is not None:
        meta_bits.append(f"好友数：{prof['friend_count']}")
    if prof.get("max_favor_rank"):
        meta_bits.append(f"最高好感：{prof['max_favor_rank']}")
    if meta_bits:
        lines.append(" · ".join(meta_bits))

    stage_bits = []
    if prof.get("normal_stage"):
        stage_bits.append(f"普通 {prof['normal_stage']}")
    if prof.get("hard_stage"):
        stage_bits.append(f"困难 {prof['hard_stage']}")
    if stage_bits:
        lines.append("主线进度：" + " / ".join(stage_bits))

    if prof.get("comment"):
        lines.append(f"签名：{prof['comment']}")
    if prof.get("updated_at"):
        lines.append(f"更新时间：{prof['updated_at']}")

    assists = res.get("assists") or []
    if assists:
        lines.append(f"【助战学生（{len(assists)} 名）】")
        for a in assists:
            sname = name_of(a.get("id")) if a.get("id") else "?"
            bits = []
            if a.get("star"):
                bits.append(f"{a['star']}★")
            if a.get("level"):
                bits.append(f"Lv{a['level']}")
            if a.get("weapon_star"):
                w = f"专{a['weapon_star']}"
                if a.get("weapon_level"):
                    w += f"(Lv{a['weapon_level']})"
                bits.append(w)
            sk = [a.get("ex_skill"), a.get("public_skill"), a.get("passive"), a.get("extra_passive")]
            if any(sk):
                bits.append("技能 " + "/".join(str(x or "-") for x in sk))
            echelon = f"[{a['echelon_label']}] " if a.get("echelon_label") else ""
            lines.append(f"  · {echelon}{sname}  {' '.join(bits)}")

    raid_history = res.get("raid_history") or []
    if isinstance(raid_history, list) and raid_history:
        lines.append("【近期总力战】")
        for item in raid_history[:3]:
            if not isinstance(item, dict):
                continue
            s_no = item.get("season")
            rk = item.get("rank")
            sc = item.get("score")
            hd = item.get("hard")
            prefix = f"  S{s_no}：" if s_no is not None else "  · "
            extra = f" [{hd}]" if hd else ""
            lines.append(f"{prefix}#{_fmt_int(rk)}（{_fmt_int(sc)}）{extra}")

    rank_data = (rank_res or {}).get("data")
    if isinstance(rank_data, dict) and rank_data:
        r_bits = []
        if rank_data.get("rank") is not None:
            r_bits.append(f"排名 #{_fmt_int(rank_data['rank'])}")
        if rank_data.get("bestRankingPoint") is not None:
            r_bits.append(f"最高分 {_fmt_int(rank_data['bestRankingPoint'])}")
        elif rank_data.get("score") is not None:
            r_bits.append(f"最高分 {_fmt_int(rank_data['score'])}")
        if r_bits:
            lines.append("【最新榜单】" + " · ".join(r_bits))
    elif isinstance(rank_data, list) and rank_data:
        lines.append("【近期排名】")
        for item in rank_data[:3]:
            if not isinstance(item, dict):
                continue
            s_no = item.get("season")
            rk = item.get("rank")
            sc = item.get("bestRankingPoint") or item.get("score")
            if rk is not None or sc is not None:
                prefix = f"  S{s_no}：" if s_no is not None else "  · "
                lines.append(f"{prefix}#{_fmt_int(rk)}（{_fmt_int(sc)}）")

    lines.append("")
    lines.append(res.get("attribution") or ATTRIBUTION)
    return "\n".join(lines)


# ------------------------------------------------------------------ 综合卡片
def card_usage() -> str:
    return (
        "用法：/ba 卡片 <角色>\n"
        "例：/ba 卡片 若藻   /ba 图鉴 爱丽丝（临战）\n"
        "会生成一张高清综合卡片长图（含测评卡、养成材料、装备设计图、完整技能、专武、礼物、家具等）。\n"
        "管理员维护：/ba 卡片状态  |  /ba 卡片预生成 [强制|停止]  |  /ba 卡片重绘 <角色>"
    )


def card_rebuild_usage() -> str:
    return (
        "用法：/ba 卡片重绘 <角色>\n"
        "例：/ba 卡片重绘 若藻   /ba 卡片重绘 水星野\n"
        "强制忽略已有缓存重绘单张综合卡片长图并刷新 SQLite 索引（仅管理员可用）。"
    )


def card_rebuild_caption(res: dict) -> str:
    name = res.get("name") or "目标角色"
    code = res.get("card_code") or "-"
    ver = res.get("schema_version")
    ver_s = f" · 排版 v{ver}" if ver else ""
    ms = int(res.get("elapsed_ms") or 0)
    rev = " · 含测评卡" if res.get("has_review") else ""
    return f"已强制重绘「{name}」综合卡片（编码 {code}{ver_s}{rev} · 耗时 {ms}ms）"


def card_store_status(res: dict) -> str:
    import time as _time

    total = int(res.get("total_students") or 0)
    ready = int(res.get("ready") or 0)
    stale = int(res.get("stale") or 0)
    missing = int(res.get("missing") or 0)
    with_rev = res.get("with_review")
    size_mb = res.get("total_size_mb", 0.0)
    running = bool(res.get("running"))
    rev_txt = f"（含测评卡拼接 {int(with_rev)} 张）" if with_rev is not None else ""
    ver = res.get("schema_version")
    ver_txt = f" · 排版 v{ver}" if ver else ""
    lines = [
        f"综合卡片预生成状态（{'后台构建中…' if running else '空闲'}{ver_txt}）",
        f"· 已就绪：{ready} / {total} 名学生{rev_txt}",
        f"· 待更新（上游有变动）：{stale} 名   未生成：{missing} 名",
        f"· 磁盘占用：成品图 {size_mb} MB",
    ]
    assets_mb = res.get("assets_size_mb")
    db_mb = res.get("db_size_mb")
    extra_disk = []
    if assets_mb is not None:
        extra_disk.append(f"图标素材 {assets_mb} MB")
    if db_mb is not None:
        extra_disk.append(f"SQLite 索引 {db_mb} MB")
    if extra_disk:
        lines[-1] += "（" + " · ".join(extra_disk) + "）"
    latest_ts = res.get("latest_rendered_ts")
    avg_ms = res.get("avg_render_ms")
    timing_bits = []
    if latest_ts:
        try:
            timing_bits.append("最新渲染 " + _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(float(latest_ts))))
        except Exception:  # noqa: BLE001
            pass
    if avg_ms:
        timing_bits.append(f"平均耗时 {int(avg_ms)} ms")
    if timing_bits:
        lines.append("· 渲染统计：" + " · ".join(timing_bits))
    if stale or missing:
        lines.append("管理员发 /ba 卡片预生成 可立即触发增量预构建（也可在插件独立监控运维面板操作）；直接查任意角色也会实时生成并入库。")
    return "\n".join(lines)


def card_failed(res: dict) -> str:
    reason = res.get("reason") or "卡片生成失败"
    suggest = res.get("suggest") or []
    msg = f"✗ {reason}"
    if suggest:
        msg += "\n你是不是想找：" + "、".join(suggest)
    return msg


# ------------------------------------------------------------------ 助战分页
def describe_filters(f: dict) -> str:
    if not f:
        return ""
    parts = []
    if f.get("min_star"):
        parts.append(f"{f['min_star']}★以上")
    if f.get("min_level"):
        parts.append(f"Lv{f['min_level']}+")
    if f.get("min_weapon_star"):
        parts.append(f"专武{f['min_weapon_star']}+")
    if f.get("min_ex_level"):
        parts.append(f"EX{f['min_ex_level']}+")
    if f.get("max_friend_count"):
        parts.append(f"好友≤{f['max_friend_count']}")
    return "、".join(parts)


def assist_page(res: dict, default_size: int) -> str:
    if not res.get("ok"):
        return f"查询失败：{res.get('reason', '未知')}"

    cond = describe_filters(res.get("filters") or {})
    page = int(res.get("page") or 1)
    total_pages = int(res.get("total_pages") or 1)
    total = int(res.get("total_players") or 0)
    size = int(res.get("size") or default_size)
    type_label = res.get("assist_type_label") or (res.get("filters") or {}).get("assist_type_label") or ""

    if type_label and type_label != "全部":
        head = f"{res['server']}「{res.get('student_name')}」{type_label}助战"
    elif type_label == "全部":
        head = f"{res['server']}「{res.get('student_name')}」全部助战"
    else:
        head = f"{res['server']}「{res.get('student_name')}」助战"
    if cond:
        head += f"（{cond}）"
    lines = [
        head,
        f"第 {page}/{total_pages} 页 · 共 {total} 人 · 每页 {size}",
    ]

    players = res.get("players") or []
    if not players:
        lines.append("（没有满足条件的玩家，放宽练度要求或加「好友不限」试试）")
    for i, p in enumerate(players, start=1):
        s = p.get("student") or {}
        detail = ""
        if s:
            ech = f" [{s['echelon_label']}]" if s.get("echelon_label") else ""
            detail = f"{ech}  {s.get('star')}★ Lv{s.get('level')}"
            if s.get("weapon_star"):
                detail += f" 专{s['weapon_star']}"
            if s.get("ex_skill"):
                detail += f" EX{s['ex_skill']}"
        fc = p.get("friend_count")
        fc_txt = f"  好友 {fc}/50" if fc is not None else ""
        comment = (p.get("comment") or "").strip()
        if comment:
            comment = " ".join(comment.split())
            if len(comment) > 28:
                comment = comment[:28] + "…"
            fc_txt += f"  「{comment}」"
        lines.append(f"{i}. {p['nickname']} — 好友码 {p['friend_code']}{detail}{fc_txt}")

    if total_pages > 1:
        hint = []
        if page < total_pages:
            hint.append("/ba 下页")
        if page > 1:
            hint.append("/ba 上页")
        if hint:
            lines.append("翻页：" + "  ".join(hint))

    lines.append("")
    lines.append(ATTRIBUTION)
    return "\n".join(lines)


# ------------------------------------------------------------------ 攻略视频
def guide_text(keyword: str, videos: list[dict]) -> str:
    lines = [f"B 站「{keyword}」相关视频："]
    for v in videos:
        lines.append(f"· {v['title']}")
        lines.append(f"  {v['url']}（{v['play']}播放 · {v['date']}）")
    if not videos:
        lines.append("（没搜到，换个说法试试）")
    lines.append("")
    lines.append("作业主观性很大，box、练度、手法都不一样，建议自己看几个再挑。")
    return "\n".join(lines)


# ------------------------------------------------------------------ 测评卡
def review_usage() -> str:
    return "\n".join([
        "用法：/ba 测评 <角色>",
        "",
        "例：/ba 测评 康娜（泳装）   /ba 测评 水局   /ba 测评 星野泳装",
        "",
        "会发一张校委会攻略组做的测评卡（强度评级 / 就业场合 / 抽取建议）。",
        "想直接问也行：「康娜泳装值得抽吗」「若藻强不强」。",
    ])


def review_caption(res: dict) -> str:
    """卡片下面跟的那一行：角色名 + 角评版本 + 来源。"""
    name = res.get("name") or "这个角色"
    ver = res.get("version")
    head = f"{name}的测评卡"
    if isinstance(ver, (int, float)) and ver > 0:
        head += f"（角评 {ver:.1f} 版）"
    lines = [f"{head}：{res.get('attribution') or ''}".rstrip("：")]
    if res.get("remote"):
        lines.append("（本地缓存失败，先用原图链接顶着）")
    return "\n".join(lines)


def review_failed(res: dict) -> str:
    reason = res.get("reason") or "查不到测评卡"
    name = res.get("name")
    lines = [f"✗ {reason}" + (f"：{name}" if name else "")]
    suggest = res.get("suggest") or []
    if suggest:
        lines.append("你是不是想找：" + "、".join(suggest))
    lines.append("")
    lines.append("测评卡按学园分篇发布，新角色要等攻略组补卡；也可以先 /ba 面板 或 /ba 攻略。")
    return "\n".join(lines)


# ------------------------------------------------------------------ 字体
def font_report(res: dict) -> str:
    """把 font.ensure() 的结果转成群里能看懂的一段话。"""
    ok = bool(res.get("ok"))
    files = res.get("files") or {}
    lines = ["字体检查：" + ("✓ 已就绪，文字转图片不会出现方块" if ok else "✗ 未就绪，中文会渲染成方块（□□□）")]
    for name, info in files.items():
        if not info.get("exists"):
            lines.append(f"· {name}: 缺失")
            continue
        miss = info.get("missing_chars") or "无"
        lines.append(f"· {name}: {info.get('size_mb')} MB，缺失字形 {miss}")
    for a in res.get("actions") or []:
        lines.append(f"  {a}")
    for e in res.get("errors") or []:
        lines.append(f"  ✗ {e}")
    if not ok:
        lines.append("")
        lines.append("修复：插件独立设置面板 →「字体管理」→ 点「下载 / 修复字体」；或管理员发 /ba 字体 修复")
    return "\n".join(lines)


def cache_clear_usage() -> str:
    return (
        "用法：/ba 清缓存 [内存|查询|会话|素材|测评图|全部]\n"
        "  默认（无参数）/ 内存：清理全部进程内热缓存（SchaleDB/kivo/目录/Arona/B站/卡片引擎/会话）\n"
        "  查询：仅清理 Arona 与 B 站查询缓存\n"
        "  会话：仅清理活跃翻页与追问会话\n"
        "  素材：清理卡片图标素材磁盘缓存（card_assets/，下次重绘按需重下）\n"
        "  测评图：清理测评卡本地图片缓存（review_cards/，不删索引）\n"
        "  全部：执行上述全部清理（绝不触碰成品卡片库、别名表与任何凭据）"
    )


def cache_clear_report(res: dict) -> str:
    """渲染管理员 /ba 清缓存 的执行结果。"""
    target = str(res.get("target") or "memory")
    label = str(res.get("label") or "缓存")
    cleared = res.get("cleared_caches") or []
    entries = int(res.get("cleared_entries") or 0)
    deleted = int(res.get("deleted_files") or 0)
    freed_mb = float(res.get("freed_mb") or 0.0)
    lines = [f"缓存维护结果（{label}）："]
    if target in ("memory", "query", "sessions", "all"):
        if cleared:
            lines.append("· 已清理内存缓存：" + "、".join(str(x) for x in cleared) + f"（共释放 {entries} 条）")
        else:
            lines.append(f"· 已清理内存缓存（共释放 {entries} 条）")
    if target in ("card_assets", "review_images", "all"):
        lines.append(f"· 已清理磁盘缓存文件：{deleted} 个（释放 {freed_mb} MB）")
    lines.append("· 仅执行缓存清理，未主动请求上游网络。")
    return "\n".join(lines)


def refresh_data_report(res: dict) -> str:
    """渲染管理员 /ba 刷新数据 的执行结果。"""
    cache_only = bool(res.get("cache_only"))
    lines = ["数据与缓存维护结果："]
    cleared = res.get("cleared_caches") or []
    if cleared:
        lines.append("· 已清理内存缓存：" + "、".join(str(x) for x in cleared))
    if cache_only:
        lines.append("· 仅执行缓存清理，未主动请求上游网络。")
        return "\n".join(lines)

    schale = res.get("schaledb") or {}
    if schale.get("ok"):
        status = "检测到上游更新并已同步" if schale.get("changed") else "上游无变化（沿用本地缓存）"
        lines.append(f"· SchaleDB：{status}")
    elif schale.get("error"):
        lines.append(f"· SchaleDB：检查失败（{schale['error']}）")

    kivo = res.get("kivo") or {}
    if kivo.get("started"):
        lines.append("· kivo 译名库：已排入后台同步任务")
    elif kivo.get("note"):
        lines.append(f"· kivo 译名库：{kivo['note']}")

    review = res.get("review") or {}
    if review.get("started"):
        lines.append("· gamekee 测评卡：已排入后台同步任务")
    elif review.get("note"):
        lines.append(f"· gamekee 测评卡：{review['note']}")

    if res.get("card_prebuild_started"):
        lines.append("· 综合卡片库：已触发后台增量预构建")
    return "\n".join(lines)


# ------------------------------------------------------------------ B/C/D 组：多维百科查询
def student_profile(res: dict) -> str:
    combat = res.get("combat") or {}
    bio = res.get("bio") or {}
    rel = res.get("release_dates") or {}
    ml = res.get("memory_lobby") or {}
    wp = res.get("weapon") or {}
    gear = res.get("gear")
    bond = res.get("bond_bonus") or {}
    furns = res.get("furniture") or []

    title = f"「{res.get('name', '?')}」角色档案"
    if res.get("full_name") and res.get("full_name") != res.get("name"):
        title += f"（{res['full_name']}）"
    lines = [title]

    meta1 = [x for x in (
        f"{res.get('star_grade', '?')}★" + (f" · {res['rarity_type']}" if res.get("rarity_type") else ""),
        res.get("school_long") or res.get("school"),
        res.get("school_year"),
        res.get("club"),
    ) if x]
    if meta1:
        lines.append(" | ".join(meta1))

    combat_line = (
        f"战斗：{combat.get('squad', '-')} / {combat.get('role', '-')} / {combat.get('position', '-')} · "
        f"{combat.get('bullet', '-')}攻 · {combat.get('armor', '-')} · {combat.get('weapon_type', '-')}"
    )
    lines.append(combat_line)
    t0 = combat.get("terrain") or {}
    t3 = combat.get("terrain_ue3") or {}
    if t0:
        t_line = f"地形：{_terrain_str(t0)}"
        if t3 and t3 != t0:
            t_line += f"（专3：{_terrain_str(t3)}）"
        lines.append(t_line)
    eq_cn = combat.get("equipment_cn") or combat.get("equipment") or []
    if eq_cn:
        lines.append("装备槽：" + " / ".join(str(x) for x in eq_cn))

    bio_bits = []
    if bio.get("birthday"):
        bio_bits.append(f"生日 {bio['birthday']}")
    if bio.get("age"):
        bio_bits.append(f"年龄 {bio['age']}")
    if bio.get("height"):
        bio_bits.append(f"身高 {bio['height']}")
    if bio_bits:
        lines.append(" · ".join(bio_bits))

    cv_bits = []
    if bio.get("cv_jp"):
        cv_bits.append(f"日配 {bio['cv_jp']}")
    if bio.get("cv_cn"):
        cv_bits.append(f"中配 {bio['cv_cn']}")
    if bio.get("illustrator"):
        cv_bits.append(f"原画 {bio['illustrator']}")
    if bio.get("designer") and bio.get("designer") != bio.get("illustrator"):
        cv_bits.append(f"设计 {bio['designer']}")
    if cv_bits:
        lines.append(" · ".join(cv_bits))

    if bio.get("hobby"):
        lines.append(f"爱好：{bio['hobby']}")
    if bio.get("introduction"):
        lines.append(f"简介：{bio['introduction']}")
    if bio.get("quote"):
        lines.append(f"台词：「{bio['quote']}」")

    rel_bits = [f"{lbl} {rel[k]}" for k, lbl in (("jp", "日服"), ("global", "国际服"), ("cn", "国服")) if rel.get(k)]
    if rel_bits:
        lines.append("实装：" + " / ".join(rel_bits))

    if wp.get("name"):
        lines.append(f"专武：{wp['name']}（{wp.get('type', '-')}）")
    if isinstance(gear, dict) and gear.get("name"):
        lines.append(f"爱用品：{gear['name']}")
    if ml.get("unlock_bond") or ml.get("bgm_name"):
        ml_bits = []
        if ml.get("unlock_bond"):
            ml_bits.append(f"好感 {ml['unlock_bond']} 解锁")
        if ml.get("bgm_name"):
            ml_bits.append(f"BGM《{ml['bgm_name']}》")
        lines.append("纪念大厅：" + " · ".join(ml_bits))
    if bond.get("summary"):
        lines.append(f"羁绊奖励：{bond['summary']}")
    if furns:
        lines.append("互动家具：" + "、".join(str(f.get("name") or f.get("id")) for f in furns))

    nicks = res.get("nicknames") or []
    if nicks:
        lines.append("常见绰号：" + "、".join(str(x) for x in nicks[:8]))

    lines.append("")
    lines.append(res.get("attribution") or ATTRIBUTION_SCHALE)
    return "\n".join(lines)


def student_gifts(res: dict) -> str:
    lines = [f"「{res.get('name', '?')}」喜欢的礼物"]
    tiers = res.get("tiers") or {}
    shown_any = False
    for pts in ("240", "180", "80", "60", "40"):
        items = tiers.get(pts) or []
        if not items:
            continue
        shown_any = True
        names = "、".join(str(it.get("name") or it.get("id")) for it in items)
        kind = items[0].get("kind") or ""
        tag = f"（{kind}）" if kind else ""
        lines.append(f"· +{pts}{tag}：{names}")
    if not shown_any:
        lines.append("（该角色没有特别偏好的专属礼物，通用高好感礼物均有效）")
    uni = res.get("universal_gifts") or []
    if uni:
        uni_txt = "、".join(f"{u.get('name')}(+{u.get('points')})" for u in uni)
        lines.append(f"· 通用高好感礼物：{uni_txt}")
    if res.get("summary"):
        lines.append(f"说明：{res['summary']}")
    lines.append("")
    lines.append(res.get("attribution") or ATTRIBUTION_SCHALE)
    return "\n".join(lines)


def _fmt_mat_list(items: list[dict], limit: int = 12) -> str:
    if not items:
        return "无"
    parts = [f"{m.get('name') or m.get('id')}×{_fmt_int(m.get('amount'))}" for m in items[:limit]]
    if len(items) > limit:
        parts.append(f"…等共 {len(items)} 项")
    return "、".join(parts)


def student_materials(res: dict) -> str:
    lines = [f"「{res.get('name', '?')}」养成材料汇总（拉满）"]
    totals = res.get("totals") or {}
    credits = totals.get("credits") or {}

    if totals.get("school_bd"):
        lines.append("【学院 BD（EX 1→5）】" + _fmt_mat_list(totals["school_bd"], 8))
    if totals.get("school_notes"):
        lines.append("【技能笔记（NS/PS/SUB 1→10×3）】" + _fmt_mat_list(totals["school_notes"], 8))
    if totals.get("artifacts"):
        lines.append("【欧帕兹（全技能+能力解放）】" + _fmt_mat_list(totals["artifacts"], 12))
    if totals.get("special"):
        lines.append("【特殊材料（秘传书/练习册等）】" + _fmt_mat_list(totals["special"], 8))

    fg = res.get("favorite_gear")
    if isinstance(fg, dict) and fg.get("materials"):
        lines.append("【爱用品 T1→T2】" + _fmt_mat_list(fg["materials"], 8))

    eq = res.get("equipment") or {}
    slots = eq.get("slots") or []
    if slots:
        lines.append("【3 槽装备设计图（T1→满档）】")
        for sl in slots:
            cat = sl.get("category_cn") or sl.get("category") or f"槽{sl.get('slot')}"
            bps = sl.get("blueprints") or []
            bp_txt = "、".join(
                f"T{b.get('tier')}×{b.get('amount')}" if b.get("tier") else f"{b.get('name')}×{b.get('amount')}"
                for b in bps
            )
            lines.append(f"  槽{sl.get('slot', '?')} {cat}（T1→T{sl.get('max_tier', '?')}）：{bp_txt or '无'}")

    cr_bits = []
    if credits.get("skills_total"):
        cr_bits.append(f"全技能 {_fmt_int(credits['skills_total'])}")
    if credits.get("potential_3"):
        cr_bits.append(f"能力解放×3 {_fmt_int(credits['potential_3'])}")
    if credits.get("equipment"):
        cr_bits.append(f"装备 {_fmt_int(credits['equipment'])}")
    if credits.get("grand_total"):
        cr_bits.append(f"总计 {_fmt_int(credits['grand_total'])}")
    if cr_bits:
        lines.append("【信用点】" + " · ".join(cr_bits))

    lines.append("")
    lines.append(res.get("attribution") or ATTRIBUTION_SCHALE)
    return "\n".join(lines)


def student_farm_stages(res: dict) -> str:
    lines = [f"「{res.get('name', '?')}」神名文字（碎片）获取与刷取"]
    stages = res.get("stages") or []
    if res.get("farmable") and stages:
        lines.append(f"【困难本可刷取（共 {len(stages)} 关）】")
        for st in stages:
            rel = st.get("released") or {}
            cn_tag = "" if rel.get("cn", True) else "（国服未开）"
            ap = f" · {st['ap_cost']}AP" if st.get("ap_cost") else ""
            lines.append(f"  · {st.get('stage_code', '?')} {st.get('name', '')}{ap}{cn_tag}")
    else:
        lines.append("困难本不可刷取。")

    ways = res.get("obtain_ways") or []
    if ways:
        lines.append("获取途径：" + "、".join(str(w) for w in ways))
    if res.get("note"):
        lines.append(f"说明：{res['note']}")
    lines.append("")
    lines.append(res.get("attribution") or ATTRIBUTION_SCHALE)
    return "\n".join(lines)


def student_summons(res: dict) -> str:
    lines = [f"「{res.get('name', '?')}」召唤物（Lv{res.get('level', 90)} · {res.get('star', 5)}★）"]
    summons = res.get("summons") or []
    if not res.get("has_summons") or not summons:
        lines.append(res.get("note") or "该角色没有独立召唤物。")
        lines.append("")
        lines.append(res.get("attribution") or ATTRIBUTION_SCHALE)
        return "\n".join(lines)

    for sm in summons:
        head = f"【{sm.get('name', '?')}】"
        tags = [x for x in (sm.get("type_cn"), sm.get("source_skill_cn"), sm.get("bullet"), sm.get("armor")) if x]
        if tags:
            head += " " + " / ".join(tags)
        lines.append(head)
        st = sm.get("stats_at_level") or sm.get("stats_lv1") or {}
        if isinstance(st, dict) and st:
            st_bits = [f"{k} {_fmt_int(v)}" for k, v in list(st.items())[:8]]
            lines.append("  面板：" + "  ".join(st_bits))
        if sm.get("inheritance_note"):
            lines.append(f"  继承：{sm['inheritance_note']}")
        for sk in (sm.get("skills") or [])[:4]:
            sk_name = sk.get("name") or sk.get("type_cn") or "技能"
            desc = sk.get("desc_max") or sk.get("desc_lv1") or ""
            lines.append(f"  · {sk.get('type_cn', '')} {sk_name}：{desc}".strip())

    if res.get("note"):
        lines.append(f"说明：{res['note']}")
    lines.append("")
    lines.append(res.get("attribution") or ATTRIBUTION_SCHALE)
    return "\n".join(lines)


def upcoming_birthdays(res: dict) -> str:
    days = res.get("days", 14)
    lines = [f"近期学生生日（今天 {res.get('today', '')} 起 {days} 天内）"]
    bds = res.get("birthdays") or []
    if not bds:
        lines.append(f"未来 {days} 天内没有学生过生日。")
    else:
        for b in bds:
            when = "今天🎂" if b.get("is_today") else f"{b.get('days_until')}天后"
            school = f"（{b['school']}）" if b.get("school") else ""
            lines.append(f"· {b.get('birthday', '')} [{when}] {b.get('name', '?')}{school}")
    lines.append("")
    lines.append(res.get("attribution") or ATTRIBUTION_SCHALE)
    return "\n".join(lines)


def boss_info(res: dict) -> str:
    cat = res.get("category_cn") or res.get("category") or "Boss"
    lines = [f"【{cat}】{res.get('name', '?')}"]
    atk = res.get("bullet_type") or "-"
    atk_ins = res.get("bullet_type_insane")
    atk_str = f"{atk}（INS+：{atk_ins}）" if atk_ins and atk_ins != atk else str(atk)
    lines.append(f"攻击：{atk_str}   装甲：{res.get('armor_type', '-')}")
    terrains = res.get("terrains") or []
    if terrains:
        lines.append("地形：" + " / ".join(str(t) for t in terrains))
    if res.get("battle_duration_text"):
        lines.append(f"战斗时长：{res['battle_duration_text']}")
    md = res.get("max_difficulty") or {}
    if isinstance(md, dict) and any(md.values()):
        md_bits = [f"{lbl} {md[k]}" for k, lbl in (("jp", "日服"), ("global", "国际服"), ("cn", "国服")) if md.get(k)]
        if md_bits:
            lines.append("最高难度：" + " / ".join(md_bits))

    skills_list = res.get("skills") or []
    if skills_list:
        lines.append("【核心技能机制】")
        for sk in skills_list[:10]:
            diff_tag = f"[{sk['min_difficulty']}+] " if sk.get("min_difficulty") else ""
            atg = f"（ATG {sk['atg_cost']}）" if sk.get("atg_cost") else ""
            lines.append(f"· {diff_tag}{sk.get('name', '?')}{atg}：{sk.get('desc', '')}")
        if len(skills_list) > 10:
            lines.append(f"…共 {len(skills_list)} 个技能")

    rules = res.get("rules") or []
    if rules:
        lines.append("【演习规则】")
        for r in rules[:6]:
            st = f"阶段{r['stage']} " if r.get("stage") else ""
            lines.append(f"· {st}{r.get('name', '')}：{r.get('desc', '')}")

    lines.append("")
    lines.append(res.get("attribution") or ATTRIBUTION_SCHALE)
    return "\n".join(lines)


def schedule_text(res: dict) -> str:
    srv = res.get("server") or "国服"
    lines = [f"【{srv} 当前与预告日程】"]
    has_any = False

    gacha = res.get("gacha") or []
    if gacha:
        has_any = True
        lines.append("▸ 卡池：")
        for g in gacha:
            chars = "、".join(c.get("name") or str(c.get("id")) for c in (g.get("characters") or []))
            st = _STATUS_CN.get(str(g.get("status") or ""), str(g.get("status") or ""))
            tag = f"[{st}] " if st else ""
            rng = f"（{g.get('start', '')} ~ {g.get('end', '')}）" if g.get("start") or g.get("end") else ""
            lines.append(f"  · {tag}{chars or '未知卡池'}{rng}")

    events = res.get("events") or []
    if events:
        has_any = True
        lines.append("▸ 活动：")
        for ev in events:
            ev_name = str(ev.get("name") or "?")
            rerun = "（复刻）" if (ev.get("is_rerun") and "复刻" not in ev_name) else ""
            st = _STATUS_CN.get(str(ev.get("status") or ""), str(ev.get("status") or ""))
            tag = f"[{st}] " if st else ""
            rng = f"（{ev.get('start', '')} ~ {ev.get('end', '')}）" if ev.get("start") or ev.get("end") else ""
            lines.append(f"  · {tag}{ev_name}{rerun}{rng}")

    raids = res.get("raids") or []
    if raids:
        has_any = True
        lines.append("▸ 当期/近期玩法：")
        for rd in raids:
            st = _STATUS_CN.get(str(rd.get("status") or ""), str(rd.get("status") or ""))
            tag = f"[{st}] " if st else ""
            kind = rd.get("type_cn") or rd.get("type") or ""
            sea = f" S{rd['season']}" if rd.get("season") else ""
            nm = rd.get("boss") or rd.get("name") or "?"
            extra = " ".join(x for x in (rd.get("armor"), rd.get("terrain")) if x)
            extra_s = f" [{extra}]" if extra else ""
            rng = f"（{rd.get('start', '')} ~ {rd.get('end', '')}）" if rd.get("start") or rd.get("end") else ""
            lines.append(f"  · {tag}{kind}{sea} {nm}{extra_s}{rng}")

    upcoming = res.get("upcoming_raids") or []
    if upcoming:
        has_any = True
        lines.append("▸ 下期预告：")
        for rd in upcoming:
            kind = rd.get("type_cn") or rd.get("type") or ""
            sea = f" S{rd['season']}" if rd.get("season") else ""
            nm = rd.get("boss") or rd.get("name") or "?"
            rng = f"（{rd.get('start', '')} ~ {rd.get('end', '')}）" if rd.get("start") or rd.get("end") else ""
            lines.append(f"  · {kind}{sea} {nm}{rng}")

    if not has_any:
        lines.append("暂无可展示的日程数据。")
    if res.get("note"):
        lines.append(f"注：{res['note']}")
    lines.append("")
    lines.append(res.get("attribution") or ATTRIBUTION_SCHALE)
    return "\n".join(lines)


def filter_students(res: dict) -> str:
    flt = res.get("filters") or {}
    cond_txt = " · ".join(f"{k}={v}" for k, v in flt.items() if v)
    total = int(res.get("total") or 0)
    shown = int(res.get("shown") or 0)
    head = f"学生筛选结果（共 {total} 名" + (f"，展示前 {shown} 名" if res.get("truncated") else "") + "）"
    lines = [head]
    if cond_txt:
        lines.append(f"条件：{cond_txt}")
    items = res.get("students") or []
    if not items:
        lines.append("（没有符合条件的学生，试试放宽筛选条件）")
    else:
        for i, s in enumerate(items, start=1):
            ter = s.get("terrain_ue3") or s.get("terrain") or {}
            t_str = _terrain_str(ter) if isinstance(ter, dict) and ter else ""
            bits = [
                f"{s.get('star', '?')}★",
                f"{s.get('bullet', '-')}/{s.get('armor', '-')}",
                f"{s.get('squad', '-')}/{s.get('role', '-')}",
                s.get("school", ""),
            ]
            if t_str:
                bits.append(t_str)
            lines.append(f"{i}. {s.get('name', '?')}  " + " · ".join(x for x in bits if x))
    lines.append("")
    lines.append(res.get("attribution") or ATTRIBUTION_SCHALE)
    return "\n".join(lines)


def compare_students(res: dict) -> str:
    a = res.get("a") or {}
    b = res.get("b") or {}
    build = res.get("build") or {}
    na = a.get("name", "A")
    nb = b.get("name", "B")
    lines = [f"面板对比：{na} vs {nb}"]
    b_bits = [
        f"Lv{build.get('level', 90)}",
        f"{build.get('star', 5)}★",
        f"专{build.get('ue_tier', 4)}/武器{build.get('weapon_level', 60)}",
        f"技能{build.get('skill_level', 10)}",
    ]
    lines.append("同口径：" + " · ".join(b_bits))

    pa = a.get("profile") or {}
    pb = b.get("profile") or {}
    lines.append(
        f"· {na}：{pa.get('squad', '-')} / {pa.get('role', '-')} / {pa.get('bullet', '-')}攻 / {pa.get('armor', '-')} / {pa.get('school', '-')}"
    )
    lines.append(
        f"· {nb}：{pb.get('squad', '-')} / {pb.get('role', '-')} / {pb.get('bullet', '-')}攻 / {pb.get('armor', '-')} / {pb.get('school', '-')}"
    )

    core_keys = ("生命值", "攻击力", "防御力", "治愈力", "命中值", "闪避值", "暴击值", "暴击伤害", "稳定值", "射程")
    for title, field in (("【局外面板对比】", "lobby_text"), ("【局内面板对比】", "battle_text")):
        ta = a.get(field) or {}
        tb = b.get(field) or {}
        if not ta and not tb:
            continue
        lines.append(title)
        for label in core_keys:
            va = ta.get(label)
            vb = tb.get(label)
            if va is None and vb is None:
                continue
            lines.append(f"  {label:<6}  {na}: {va or '-'}   |   {nb}: {vb or '-'}")

    adv = res.get("advantages") or {}
    if adv.get("a"):
        lines.append(f"▸ {na} 优势项：" + "、".join(str(x) for x in adv["a"][:6]))
    if adv.get("b"):
        lines.append(f"▸ {nb} 优势项：" + "、".join(str(x) for x in adv["b"][:6]))

    lines.append("")
    lines.append(res.get("attribution") or ATTRIBUTION_SCHALE)
    return "\n".join(lines)


def profile_usage() -> str:
    return "用法：/ba 档案 <角色>，例：/ba 档案 若藻"


def gifts_usage() -> str:
    return "用法：/ba 礼物 <角色>，例：/ba 礼物 若藻"


def materials_usage() -> str:
    return "用法：/ba 材料 <角色>，例：/ba 材料 爱丽丝（临战）"


def farm_usage() -> str:
    return "用法：/ba 碎片 <角色>，例：/ba 碎片 星野"


def summons_usage() -> str:
    return "用法：/ba 召唤物 <角色> [Lv90] [5星]，例：/ba 召唤物 伊吕波"


def boss_usage() -> str:
    return "用法：/ba boss <名称>，例：/ba boss 大蛇   /ba boss 鸡斯拉   /ba boss 赛特"


def filter_usage() -> str:
    return (
        "用法：/ba 筛选 <条件...>\n"
        "例：/ba 筛选 神秘 室内 SS 输出\n"
        "    /ba 筛选 三一 治疗\n"
        "    /ba 筛选 爆炸 轻甲 限定\n"
        "支持条件：攻击类型 / 护甲 / 职业 / 前锋后援 / 学院 / 地形+适性(S/SS) / 武器 / 限定"
    )


def compare_usage() -> str:
    return "用法：/ba 对比 <角色A> <角色B> [Lv90] [5星] [专3]，例：/ba 对比 若藻 未花"
