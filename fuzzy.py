"""免斜杠泛指令解析与意图路由（纯逻辑，无副作用）。

把群聊 / 私聊里的自然中文短语（如「若藻」「若藻面板」「若藻局外面板」「借水星野 国际服」
「这期总力战」「若藻礼物」「近期生日」「日服日程」）翻译成等价的 `/ba` 子命令文本，
直接交给 commands.handle_ba 分发，零重复逻辑。

设计铁律：
  1. 以 `/`、`!`、`！` 开头的消息一律返回 None，避免与 @filter.command_group("ba") 重复响应；
  2. 非显式 `ba ` 前缀的短语必须短小（≤40 字符）、不含多角色对比词，且学生名必须经
     directory.resolve() 精确命中（ok=True），绝不宽泛子串误触；
  3. 翻页词（「下页」「上一页」等）仅在 has_page_state=True 时命中；
  4. 裸学生名仅在 allow_bare=True 时命中，默认路由到高清综合卡片（`卡片 <角色>`）。
"""

from __future__ import annotations

import re

from . import commands, directory
from .clients import arona

# ------------------------------------------------------------------ 常量与正则
_CMD_PREFIXES = ("/", "!", "！")
_MAX_NATURAL_LEN = 40

# 尾部语气标点（解析自然短语前清理，不动名字里的括号）
_TRAILING_PUNCT_RE = re.compile(r"[？?！!。．.~～、,，…\s]+$")

# 显式免斜杠前缀
_EXPLICIT_BA_RE = re.compile(r"^[Bb][Aa]\s+(.+)$")
_EXPLICIT_WL_RE = re.compile(r"^蔚蓝档案\s+(.+)$")
_EXPLICIT_DA_RE = re.compile(r"^档案\s+(.+)$")

# /ba 已知子命令头（用于识别带显式前缀的子命令）
_KNOWN_SUBCOMMANDS = {
    "技能", "skill", "skills",
    "卡片", "图鉴", "card",
    "面板", "局外面板", "局内面板", "属性", "数值", "stats", "stat",
    "借", "助战", "assist",
    "测评", "评测", "评价", "角评", "强度", "review",
    "大决战", "榜单", "raid",
    "总力战", "总力", "total", "ta",
    "查玩家", "玩家", "player",
    "刷新好友码", "刷新玩家", "refresh",
    "档案", "资料", "profile",
    "礼物", "好感礼物", "送礼", "gift", "gifts",
    "材料", "养成", "素材", "material", "materials",
    "碎片", "神名文字", "困难本", "farm",
    "召唤物", "summon", "summons",
    "生日", "birthday", "birthdays",
    "boss", "首领",
    "日程", "活动", "卡池", "schedule",
    "筛选", "筛", "找学生", "filter",
    "对比", "compare",
    "攻略", "作业", "guide",
    "下页", "下一页", "next", "上页", "上一页", "prev",
    "字体", "font", "字体修复",
    "卡片状态", "card_status", "图鉴状态",
    "卡片预生成", "card_prebuild", "预生成卡片",
    "卡片重绘", "重绘卡片", "card_rebuild",
    "刷新数据", "reload_data", "同步数据",
    "清缓存", "清理缓存", "clear_cache",
    "帮助", "help", "?",
}

# 多角色对比 / 开放讨论关键词（命中直接放行给 LLM；刻意不含单字「和」以免误杀「和纱」「日和」「和香」）
_COMPARE_KEYWORDS = (
    "还是", "对比", "比较", "哪个", "哪一个", "哪位", "选谁", "挑谁", "推荐谁",
    "谁更", "谁强", "谁好", "谁厉害", "相比", "区别", "差别", "差距",
    "怎么打", "怎么配队", "怎么配", "为什么", "排行", "节奏榜", "或者",
)
_VS_RE = re.compile(r"(?<![A-Za-z])vs(?![A-Za-z])", re.IGNORECASE)

# 翻页短语（仅 has_page_state=True 命中）
_NEXT_PAGE_WORDS = {"下页", "下一页", "下1页", "翻下页", "往后翻"}
_PREV_PAGE_WORDS = {"上页", "上一页", "上1页", "翻上页", "往前翻"}

# 玩家查询 / 好友码刷新
_FRIEND_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{4,20}$")
_STRICT_MIXED_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?=[A-Za-z0-9]*[A-Za-z])(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{5,12}(?![A-Za-z0-9])"
)
_PLAYER_CMD_RE = re.compile(
    r"^(?P<pre>.*?)(?P<verb>查玩家|查询玩家|玩家查询|查好友码|好友码查询|刷新好友码|刷新玩家|更新好友码)\s*(?P<arg>.+)$"
)
_PLAYER_INTENT_WORDS = (
    "查一下", "帮我查一下", "帮我查下", "帮我查", "查下", "查询", "查", "看看", "看下", "看",
    "刷新一下", "刷新下", "刷新", "更新一下", "更新",
    "好友码", "练度", "助战", "玩家", "档案", "资料", "信息", "面板",
    "这个", "这位", "他的", "她的", "的", "吗", "呢", "呀", "啊", "吧", "请问", "可以", "能", "一下", "帮我", "帮忙",
)
_PLAYER_CORE_INTENT = ("练度", "助战", "档案", "资料", "玩家", "好友码", "信息", "面板", "刷新", "更新")
_SERVER_LOWER_WORDS = {k.lower() for k in arona.SERVER_KEYWORDS}
# 用于把精确解析出的 server_id 回写成无歧义区服词（id=5 回写为「全球服」而非歧义词「国际服」）
_EXACT_SERVER_TOKEN = {**arona.SERVER_NAME, 5: "全球服"}

# 总力战 / 大决战
_RAID_TIER_RE = re.compile(r"([一二三123])档")
_RAID_SEASON_RE = re.compile(r"(?:[sS](\d{1,3})\b|第?(\d{1,3})期)")
_RAID_BARE_NUM_RE = re.compile(r"\b(\d{1,6})\b")
_RAID_FILLER_TOKENS = (
    "查一下", "查下", "查询", "看看", "看下", "请问", "帮我",
    "这一期", "这期", "本期", "当前", "当期", "现在", "最新",
    "通关人数", "分数线", "档线", "配队", "人数", "榜单", "排名", "榜首", "阵容", "信息", "情况", "数据",
    "一下", "查", "看", "的", "吗", "呢", "呀", "啊",
)

# 攻略 / 作业
_GUIDE_PREFIX_RE = re.compile(r"^(?:(?:搜|查|找)(?:攻略|作业)\s*|攻略\s+|作业\s+)(.+)$")
_GUIDE_SUFFIX_RE = re.compile(r"^(.+?)(?:的)?(?:攻略|作业)$")
_GUIDE_NON_BA_WORDS = (
    "我", "你", "他", "她", "今天", "明天", "昨天", "今晚", "去", "在", "正在",
    "写", "做", "交", "赶", "没", "还有", "不想", "终于", "抄", "补", "改",
    "数学", "语文", "英语", "物理", "化学", "生物", "历史", "政治", "地理",
    "高数", "线代", "大物", "实验", "寒假", "暑假", "周末", "回家", "家庭",
    "课后", "学校", "老师", "课堂", "期末",
)

# 综合卡片
_CARD_PATTERNS = (
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看|生成|画)?(?:综合卡片|角色卡片|学生卡片|卡片|图鉴)\s*(.+)$"),
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?(?:综合卡片|角色卡片|学生卡片|卡片|图鉴)$"),
)

# 助战
_ASSIST_PATTERNS = (
    re.compile(r"^(?:想|求|帮我|帮忙)?借(?:个|一个|一下|下|只|一只)?\s*(.+?)(?:助战|吗|呀|呢)?$"),
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|搜)?助战\s+(.+)$"),
    re.compile(r"^(?:谁|有谁|有没有人|有人)挂(?:了|着|过)?(?:个|一个)?\s*(.+?)(?:助战|可以借|能借|借一下|吗|呀|呢)?$"),
    re.compile(r"^(.+?)(?:的)?助战$"),
)

# 局外 / 局内 / 综合面板
_STATS_MODE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("局外面板", re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(?:局外面板|大厅面板|站街面板)\s*(.+)$")),
    ("局外面板", re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?(?:局外面板|大厅面板|站街面板)\s+(.+)$")),
    ("局外面板", re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?(?:局外面板|大厅面板|站街面板)$")),
    ("局内面板", re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(?:局内面板|战斗面板|进图面板)\s*(.+)$")),
    ("局内面板", re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?(?:局内面板|战斗面板|进图面板)\s+(.+)$")),
    ("局内面板", re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?(?:局内面板|战斗面板|进图面板)$")),
    ("面板", re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(?:面板|属性|数值|白值)\s*(.+)$")),
    ("面板", re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?(?:面板|属性|数值|白值)\s+(.+)$")),
    ("面板", re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?(?:面板|属性|数值|白值)$")),
)

# 测评卡
_REVIEW_PREFIX_RE = re.compile(
    r"^(?:查一下|查下|查询|查|看看|看下|看)?(?:测评卡|角评卡|测评|评测|角评|评价|强度)\s+(.+)$"
)
_REVIEW_PREFIX_TIGHT_RE = re.compile(
    r"^(?:查一下|查下|查询|查|看看|看下|看)?(?:测评卡|角评卡|测评|评测|角评)\s*(.+)$"
)
_REVIEW_SUFFIX_RE = re.compile(
    r"^(?:查一下|查下|查询|查|看看|看下|看|问一下|问下)?(.+?)(?:的)?"
    r"(?:测评卡|角评卡|测评|评测|角评|评价|强度(?:怎么样|如何|咋样)?|"
    r"就业(?:环境|情况|怎么样|如何|咋样)?|抽取建议|培养建议|"
    r"值不值得抽|值得抽吗|值得抽不|值不值抽|值得抽|抽不抽|要抽吗|要不要抽|该不该抽|"
    r"强不强|厉不厉害|厉害吗|好用吗|好不好用|泛用吗|泛不泛用|怎么样|咋样|如何)$"
)

# B 组：档案 / 礼物 / 材料 / 碎片 / 召唤物 / 生日
_PROFILE_PATTERNS = (
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(?:角色档案|学生档案|个人资料|资料)\s*(.+)$"),
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?(?:角色档案|学生档案|个人资料|档案|资料|简介|cv|CV|声优|生日|身高|纪念大厅|互动家具|家具)$"),
)
_GIFT_PATTERNS = (
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(?:礼物|送礼|好感礼物)\s*(.+)$"),
    re.compile(r"^(?:给|送)(.+?)(?:送什么|送啥)?(?:礼物|好)$"),
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?(?:喜欢什么礼物|喜欢啥礼物|送什么礼物|送啥礼物|好感礼物|喜欢礼物|礼物|送礼)$"),
)
_MATERIAL_PATTERNS = (
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(?:养成材料|升级材料|技能材料|突破材料|材料|素材)\s*(.+)$"),
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?(?:养成材料|升级材料|技能材料|突破材料|材料|素材|设计图)$"),
)
_FARM_PATTERNS = (
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(?:碎片|神名文字|困难本)\s*(.+)$"),
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?(?:神名文字|碎片|困难本)(?:在哪刷|哪里刷|怎么刷|掉落|获取)?$"),
    re.compile(r"^(.+?)(?:碎片|神名文字)?(?:在哪刷|哪里刷|怎么刷|能刷吗|可以刷吗)$"),
)
_SUMMON_PATTERNS = (
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?召唤物\s*(.+)$"),
    re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?召唤物(?:面板|属性|技能)?$"),
)
_BIRTHDAY_RE = re.compile(
    r"^(?:(?:查一下|查下|查询|查|看看|看下|看)\s*(?:最近|近期|本周|这周|接下来)?(?:(\d{1,2})天内?)?(?:谁过生日|谁生日|学生生日|生日列表|过生日|生日)"
    r"|(?:最近|近期|本周|这周|接下来)(?:(\d{1,2})天内?)?(?:谁过生日|谁生日|学生生日|生日列表|过生日|生日)"
    r"|(\d{1,2})天内?(?:谁过生日|谁生日|学生生日|生日列表|过生日|生日)"
    r"|(?:谁过生日|谁生日|学生生日|生日列表))(?:吗|呢|呀)?$"
)

# C 组：Boss / 日程
_BOSS_PREFIX_RE = re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(?:[Bb][Oo][Ss][Ss]|首领)\s+(.+)$")
_BOSS_SUFFIX_RE = re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)?(.+?)(?:的)?(?:[Bb][Oo][Ss][Ss]机制|首领机制)$")
_SCHEDULE_RE = re.compile(
    r"^(?P<pre>.*?)(?P<head>查一下|查下|查询|查|看看|看下|看|当前|当期|这期|本期|现在|最新)?(?P<srv>.*?)"
    r"(?P<kw>活动日程|卡池日程|当前活动|这期活动|当前卡池|这期卡池|日程|卡池)(?P<tail>.*)$"
)

# D 组：图鉴筛选
_FILTER_PREFIX_RE = re.compile(r"^(?:筛选|筛学生|找学生|查学生)\s+(.+)$")

# 技能槽位（按长度倒序排列，保证 ns+ 先于 ns、专武技能 先于 技能）
_SKILL_LEAD_RE = re.compile(r"^(?:查一下|查下|查询|查|看看|看下|看)\s*")
_SKILL_GENERIC_SUFFIX_RE = re.compile(r"^(.+?)(?:的)?(?:全部)?技能$")
_SKILL_GENERIC_PREFIX_RE = re.compile(r"^技能\s+(.+)$")

_SLOT_SPECS: tuple[tuple[str, str, bool], ...] = (
    ("专武普通技能", "ns+", False),
    ("普通技能+", "ns+", False),
    ("ex技能", "ex", True),
    ("ns技能", "ns", True),
    ("ps技能", "ps", True),
    ("sub技能", "sub", True),
    ("wp技能", "wp", True),
    ("普通技能", "ns", False),
    ("被动技能", "ps", False),
    ("辅助技能", "sub", False),
    ("武器被动", "wp", False),
    ("专武技能", "wp", False),
    ("普通攻击", "普通攻击", False),
    ("1技能", "ns", False),
    ("技能1", "ns", False),
    ("ns+", "ns+", True),
    ("大招", "ex", False),
    ("被动", "ps", False),
    ("辅助", "sub", False),
    ("专武", "wp", False),
    ("平a", "普通攻击", False),
    ("普攻", "普通攻击", False),
    ("sub", "sub", True),
    ("ex", "ex", True),
    ("ns", "ns", True),
    ("ps", "ps", True),
    ("wp", "wp", True),
)

_SLOT_LEVEL_TAIL_RE = re.compile(r"^(?:\s*(?:[Ll][Vv]\.?\s*)?(\d{1,2})\s*级?)?$")

# 显式「查 <学生>」
_LOOKUP_PREFIX_RE = re.compile(r"^(?:查一下|查下|查询|查)\s*(.+)$")


# ------------------------------------------------------------------ 辅助判定
def _is_strict_student(data_dir: str, keyword: str) -> bool:
    kw = (keyword or "").strip()
    if not kw or not data_dir:
        return False
    try:
        res = directory.resolve(data_dir, kw)
    except Exception:  # noqa: BLE001
        return False
    return bool(res.get("ok"))


def _has_compare_intent(text: str) -> bool:
    if any(w in text for w in _COMPARE_KEYWORDS):
        return True
    if _VS_RE.search(text):
        return True
    return False


def _clean_tail(text: str) -> str:
    return _TRAILING_PUNCT_RE.sub("", (text or "").strip()).strip()


_PLAYER_EXPLICIT_WORDS = ("好友码", "玩家", "练度", "刷新", "更新")


# ------------------------------------------------------------------ 分类解析器
def _parse_player(text: str, data_dir: str = "") -> str | None:
    m = _PLAYER_CMD_RE.match(text)
    if m:
        pre = m.group("pre").strip()
        verb = m.group("verb")
        arg = m.group("arg").strip()

        # 逐词拆好友码与区服，避免把好友码里包含的 "tw"/"kr"/"na" 误删成区服
        tokens = arg.split()
        code = ""
        rest_tokens: list[str] = []
        for tok in tokens:
            if not code and tok.lower() not in _SERVER_LOWER_WORDS and _FRIEND_CODE_RE.match(tok):
                code = tok
            else:
                rest_tokens.append(tok)
        if not code:
            return None

        srv_raw = " ".join(x for x in (pre, *rest_tokens) if x).strip()
        srv_name = ""
        if srv_raw:
            intent = arona.parse_server_intent(srv_raw)
            left = intent["rest"]
            for w in ("练度", "助战", "资料", "档案", "信息", "面板", "的"):
                left = left.replace(w, " ")
            if left.strip():
                return None
            if intent["server_id"] is not None:
                srv_name = _EXACT_SERVER_TOKEN.get(int(intent["server_id"]), "")
            elif intent["ambiguous"]:
                srv_name = "国际服"

        cmd_head = "刷新好友码" if verb.startswith(("刷新", "更新")) else "查玩家"
        return f"{cmd_head} {code} {srv_name}".strip()

    # 自然中文好友码查询（如「查一下 p6xq9v2 练度」「p6xq9v2 查练度」「B服 p6xq9v2 练度」「刷新 p6xq9v2」）
    # 严格要求同时含字母与数字的 5~12 位码 + 明确玩家/练度/刷新意图词，绝不误触英文角色名或闲聊
    codes = _STRICT_MIXED_CODE_RE.findall(text)
    if len(codes) != 1:
        return None
    code = codes[0]
    if code.lower() in _SERVER_LOWER_WORDS:
        return None
    work = text.replace(code, " ", 1)
    if not any(w in work for w in _PLAYER_CORE_INTENT):
        return None
    # 防误劫持角色 DevName（如 CH0252面板 / CH0252档案 / CH0252助战）：若命中已知学生且无显式玩家词则放行
    if data_dir and _is_strict_student(data_dir, code) and not any(w in work for w in _PLAYER_EXPLICIT_WORDS):
        return None
    is_refresh = ("刷新" in work) or ("更新" in work)
    intent = arona.parse_server_intent(work)
    work = intent["rest"]
    for w in sorted(_PLAYER_INTENT_WORDS, key=len, reverse=True):
        work = work.replace(w, " ")
    if work.strip():
        return None
    cmd_head = "刷新好友码" if is_refresh else "查玩家"
    if intent["server_id"] is not None:
        srv_name = _EXACT_SERVER_TOKEN.get(int(intent["server_id"]), "")
    elif intent["ambiguous"]:
        srv_name = "国际服"
    else:
        srv_name = ""
    return f"{cmd_head} {code} {srv_name}".strip()


def _parse_raid_or_total(text: str) -> str | None:
    if "大决战" in text:
        cmd_head = "大决战"
        work = text.replace("大决战", " ", 1)
    elif "总力战" in text:
        cmd_head = "总力战"
        work = text.replace("总力战", " ", 1)
    elif "总力" in text:
        cmd_head = "总力战"
        work = text.replace("总力", " ", 1)
    else:
        return None

    if "攻略" in work or "作业" in work:
        return None

    work, srv_id = arona.extract_server(work)
    srv_name = arona.SERVER_NAME.get(srv_id, "") if srv_id else ""

    tier_tok = ""
    m_tier = _RAID_TIER_RE.search(work)
    if m_tier:
        tier_tok = m_tier.group(0)
        work = work[:m_tier.start()] + " " + work[m_tier.end():]

    season_tok = ""
    m_season = _RAID_SEASON_RE.search(work)
    if m_season:
        season_tok = m_season.group(1) or m_season.group(2) or ""
        work = work[:m_season.start()] + " " + work[m_season.end():]
    else:
        m_num = _RAID_BARE_NUM_RE.search(work)
        if m_num:
            season_tok = m_num.group(1)
            work = work[:m_num.start()] + " " + work[m_num.end():]

    for w in _RAID_FILLER_TOKENS:
        work = work.replace(w, " ")
    if work.strip():
        return None

    out = [cmd_head]
    if srv_name:
        out.append(srv_name)
    if season_tok:
        out.append(season_tok)
    if tier_tok:
        out.append(tier_tok)
    return " ".join(out)


def _parse_guide(text: str) -> str | None:
    m = _GUIDE_PREFIX_RE.match(text)
    if m:
        kw = m.group(1).strip()
        if kw and not any(w in kw for w in _GUIDE_NON_BA_WORDS):
            return f"攻略 {kw}"
        return None

    m = _GUIDE_SUFFIX_RE.match(text)
    if m:
        topic = m.group(1).strip()
        if len(topic) < 2 or len(topic) > 20:
            return None
        if any(ch in topic for ch in "，,。；;！？?!"):
            return None
        if any(w in topic for w in _GUIDE_NON_BA_WORDS):
            return None
        return f"攻略 {topic}"
    return None


def _parse_card(text: str, data_dir: str) -> str | None:
    if text in ("卡片状态", "图鉴状态", "卡片进度", "预生成状态"):
        return "卡片状态"
    if text in ("卡片预生成", "预生成卡片", "卡片预构建"):
        return "卡片预生成"
    for pat in _CARD_PATTERNS:
        m = pat.match(text)
        if not m:
            continue
        student_kw = m.group(1).strip()
        if student_kw in ("状态", "进度"):
            return "卡片状态"
        if student_kw in ("预生成", "预构建"):
            return "卡片预生成"
        if student_kw and _is_strict_student(data_dir, student_kw):
            return f"卡片 {student_kw}"
    return None


def _parse_assist(text: str, data_dir: str) -> str | None:
    for pat in _ASSIST_PATTERNS:
        m = pat.match(text)
        if not m:
            continue
        candidate = m.group(1).strip()
        if not candidate:
            continue
        no_srv = arona.parse_server_intent(candidate)["rest"]
        no_type, _atype = arona.extract_assist_type(no_srv)
        student_kw, _filt = commands.parse_assist_query(no_type)
        if student_kw and _is_strict_student(data_dir, student_kw):
            return f"借 {candidate}"
    return None


def _parse_stats(text: str, data_dir: str) -> str | None:
    for cmd_head, pat in _STATS_MODE_PATTERNS:
        m = pat.match(text)
        if not m:
            continue
        if pat.groups == 2:
            candidate = f"{m.group(1).strip()} {m.group(2).strip()}".strip()
        else:
            candidate = m.group(1).strip()
        if not candidate:
            continue
        student_kw, _opts = commands.parse_stats_query(candidate)
        if student_kw and _is_strict_student(data_dir, student_kw):
            return f"{cmd_head} {candidate}"
    return None


def _parse_review(text: str, data_dir: str) -> str | None:
    for pat in (_REVIEW_PREFIX_RE, _REVIEW_PREFIX_TIGHT_RE, _REVIEW_SUFFIX_RE):
        m = pat.match(text)
        if not m:
            continue
        student_kw = m.group(1).strip()
        if student_kw and _is_strict_student(data_dir, student_kw):
            return f"测评 {student_kw}"
    return None


def _parse_student_section(text: str, data_dir: str) -> str | None:
    groups = (
        ("礼物", _GIFT_PATTERNS),
        ("材料", _MATERIAL_PATTERNS),
        ("碎片", _FARM_PATTERNS),
        ("召唤物", _SUMMON_PATTERNS),
        ("档案", _PROFILE_PATTERNS),
    )
    for cmd_head, patterns in groups:
        for pat in patterns:
            m = pat.match(text)
            if not m:
                continue
            student_kw = m.group(1).strip()
            if student_kw and _is_strict_student(data_dir, student_kw):
                return f"{cmd_head} {student_kw}"
    return None


def _parse_birthday(text: str) -> str | None:
    m = _BIRTHDAY_RE.match(text)
    if not m:
        return None
    days = next((g for g in m.groups() if g), None)
    return f"生日 {days}" if days else "生日"


def _parse_boss_or_schedule(text: str) -> str | None:
    m = _BOSS_PREFIX_RE.match(text) or _BOSS_SUFFIX_RE.match(text)
    if m:
        kw = m.group(1).strip()
        if kw and 1 <= len(kw) <= 20 and not any(ch in kw for ch in "，,。；;！？?!"):
            return f"boss {kw}"

    m = _SCHEDULE_RE.match(text)
    if m:
        leftover = f"{m.group('pre')} {m.group('srv')} {m.group('tail')}".strip()
        leftover, srv_id = arona.extract_server(leftover)
        has_context = bool(srv_id or m.group("head") or m.group("kw") in (
            "活动日程", "卡池日程", "当前活动", "这期活动", "当前卡池", "这期卡池"
        ))
        if not has_context:
            return None
        for w in ("查一下", "查下", "查询", "看看", "看下", "当前", "当期", "这期", "本期",
                  "现在", "最新", "的", "吗", "呢", "呀", "啊", "有什么", "有啥", "是什么", "是啥"):
            leftover = leftover.replace(w, " ")
        if not leftover.strip():
            srv_name = arona.SERVER_NAME.get(srv_id, "") if srv_id else ""
            return f"日程 {srv_name}".strip()
    return None


def _parse_filter(text: str) -> str | None:
    m = _FILTER_PREFIX_RE.match(text)
    if m:
        cond = m.group(1).strip()
        if cond:
            return f"筛选 {cond}"
    return None


def _parse_skill(text: str, data_dir: str) -> str | None:
    body = _SKILL_LEAD_RE.sub("", text).strip()
    if not body:
        return None
    low = body.lower()

    # 1) 特定槽位 + 可选等级（优先于泛「技能」，保证「若藻专武技能」命中 wp 而非概览）
    for token, canonical, is_ascii in _SLOT_SPECS:
        tlen = len(token)
        search_from = 0
        while True:
            idx = low.find(token, search_from)
            if idx < 0:
                break
            search_from = idx + 1
            if idx == 0:
                continue
            if is_ascii and body[idx - 1].isascii() and body[idx - 1].isalpha():
                continue
            tail = body[idx + tlen:]
            if tail and is_ascii and tail[0].isascii() and tail[0].isalpha():
                if not re.match(r"^[Ll][Vv]\.?\s*\d{1,2}\s*级?$", tail):
                    continue
            m_lv = _SLOT_LEVEL_TAIL_RE.match(tail)
            if not m_lv:
                continue
            lv_str = m_lv.group(1)
            if lv_str is not None:
                lv_num = int(lv_str)
                if not (1 <= lv_num <= 10):
                    continue
            student_kw = body[:idx].strip()
            if student_kw.endswith("的"):
                student_kw = student_kw[:-1].strip()
            if student_kw and _is_strict_student(data_dir, student_kw):
                if lv_str is not None:
                    return f"{student_kw} {canonical} {int(lv_str)}"
                return f"{student_kw} {canonical}"

    # 2) 泛技能概览（「若藻技能」「若藻的技能」「技能 若藻」）
    for pat in (_SKILL_GENERIC_SUFFIX_RE, _SKILL_GENERIC_PREFIX_RE):
        m = pat.match(body)
        if not m:
            continue
        student_kw = m.group(1).strip()
        if student_kw and _is_strict_student(data_dir, student_kw):
            return student_kw
    return None


def _parse_natural(text: str, data_dir: str, *, has_page_state: bool, allow_bare: bool) -> str | None:
    clean = _clean_tail(text)
    if not clean or len(clean) > _MAX_NATURAL_LEN:
        return None
    if _has_compare_intent(clean):
        return None

    # 翻页：仅在当前会话有翻页状态时命中
    if clean in _NEXT_PAGE_WORDS:
        return "下页" if has_page_state else None
    if clean in _PREV_PAGE_WORDS:
        return "上页" if has_page_state else None

    # 玩家查询 / 好友码刷新
    hit = _parse_player(clean, data_dir)
    if hit:
        return hit

    # 总力战 / 大决战
    hit = _parse_raid_or_total(clean)
    if hit:
        return hit

    # 攻略 / 作业
    hit = _parse_guide(clean)
    if hit:
        return hit

    # 综合卡片
    hit = _parse_card(clean, data_dir)
    if hit:
        return hit

    # 助战
    hit = _parse_assist(clean, data_dir)
    if hit:
        return hit

    # 面板（局外 / 局内 / 综合）
    hit = _parse_stats(clean, data_dir)
    if hit:
        return hit

    # 测评卡
    hit = _parse_review(clean, data_dir)
    if hit:
        return hit

    # 角色养成 / 羁绊分区（礼物 / 材料 / 碎片 / 召唤物 / 档案）
    hit = _parse_student_section(clean, data_dir)
    if hit:
        return hit

    # 生日 / Boss / 日程 / 筛选
    hit = _parse_birthday(clean)
    if hit:
        return hit
    hit = _parse_boss_or_schedule(clean)
    if hit:
        return hit
    hit = _parse_filter(clean)
    if hit:
        return hit

    # 技能
    hit = _parse_skill(clean, data_dir)
    if hit:
        return hit

    # 显式「查 <学生>」-> 技能概览
    m_lookup = _LOOKUP_PREFIX_RE.match(clean)
    if m_lookup:
        cand = m_lookup.group(1).strip()
        if cand and _is_strict_student(data_dir, cand):
            return cand

    # 裸学生名 -> 高清综合卡片
    if allow_bare and len(clean) <= 24 and _is_strict_student(data_dir, clean):
        return f"卡片 {clean}"

    return None


# ------------------------------------------------------------------ 主入口
def parse_fuzzy(
    text: str,
    data_dir: str,
    *,
    has_page_state: bool = False,
    allow_bare: bool = False,
) -> str | None:
    """将免斜杠消息翻译成等价的 `/ba` 子命令文本；未命中返回 None 静默放行。"""
    raw = (text or "").strip()
    if not raw or "\n" in raw or "\r" in raw:
        return None
    if raw[0] in _CMD_PREFIXES:
        return None

    # 1) 显式免斜杠 `ba ...` / `BA ...`：直接等价于 `/ba ...`
    m_ba = _EXPLICIT_BA_RE.match(raw)
    if m_ba:
        rest = m_ba.group(1).strip()
        if not rest:
            return None
        head = rest.split()[0].lower()
        if head in _KNOWN_SUBCOMMANDS:
            return rest
        nat = _parse_natural(rest, data_dir, has_page_state=True, allow_bare=False)
        return nat or rest

    # 2) 显式前缀 `蔚蓝档案 ...`
    m_wl = _EXPLICIT_WL_RE.match(raw)
    if m_wl:
        rest = m_wl.group(1).strip()
        if not rest:
            return None
        head = rest.split()[0].lower()
        if head in _KNOWN_SUBCOMMANDS:
            return rest
        nat = _parse_natural(rest, data_dir, has_page_state=True, allow_bare=False)
        if nat:
            return nat
        kw, _sk, _lv = commands.parse_skill_query(rest.split())
        if kw and _is_strict_student(data_dir, kw):
            return rest
        return None

    # 3) `档案 ...`：后接已知子命令时视作免斜杠前缀，直接接角色名时视作角色档案查询
    m_da = _EXPLICIT_DA_RE.match(raw)
    if m_da:
        rest = m_da.group(1).strip()
        if not rest:
            return None
        head = rest.split()[0].lower()
        if head in _KNOWN_SUBCOMMANDS:
            return rest
        nat = _parse_natural(rest, data_dir, has_page_state=True, allow_bare=False)
        if nat:
            return nat
        if _is_strict_student(data_dir, rest):
            return f"档案 {rest}"
        kw, _sk, _lv = commands.parse_skill_query(rest.split())
        if kw and _is_strict_student(data_dir, kw):
            return rest
        return None

    # 4) 无前缀自然短语
    return _parse_natural(raw, data_dir, has_page_state=has_page_state, allow_bare=allow_bare)
