<div align="center">

# astrbot_plugin_ba_wiki

**蔚蓝档案（Blue Archive）查询插件 · 给 AstrBot 的可信数据源**

数值不靠模型编，配队不靠猜，高清图鉴卡秒出

[![AstrBot](https://img.shields.io/badge/AstrBot-4.x-4A90D9?style=flat-square)](https://github.com/AstrBotDevs/AstrBot)
[![Version](https://img.shields.io/badge/version-0.9.0-16a34a?style=flat-square)](https://github.com/kermond369-nsis/astrbot_plugin_ba_wiki/releases)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-AGPL--3.0-orange?style=flat-square)](LICENSE)

高清综合卡片 · 局外/局内双面板 · 技能数值 · 总力战/大决战 · 助战好友码 · 养成图鉴 · B 站攻略

<img src="docs/preview.png" alt="输出预览" width="860" />

</div>

---

## 它解决什么问题

BA 群里最常问的几件事，靠模型记忆全是编的，靠联网搜索又拿不到表格：

| 群友问 | 别的 bot | 这个插件 |
|---|---|---|
| `@机器人 若藻` / 私聊发 `满（礼服）` | 糊一段过时简介 | 高清综合卡片长图（测评卡 + 材料 + 设计图 + 全技能 + 档案 + 礼物 + 家具），SQLite 预生成秒发 |
| 「若藻 NS 各等级倍率」 | 甩一段模糊概括 | SchaleDB 逐级取值，1~10 级全列 |
| 「若藻局外和局内面板差多少」 | 局外局内混着算 | 严格按 SchaleDB 算法拆分 **【局外面板】** 与 **【局内面板】** 及变化项 |
| 「这期总力战档线和 TM 通关人数」 | 查不到 | 什亭之匣实时 Boss、一二三档线、各难度人数、榜首配队与下期预告 |
| 「大蛇大决战蓝甲怎么配」 | 编一队出来 | 什亭之匣真实档线 + 榜首三甲配队 + 上限难度 |
| 「谁挂了泳装星野能借」 | 不知道 | 逐个区服助战位 + **好友码** + 练度筛选 + 翻页 |
| 「有没有作业可以抄」 | 空口建议 | B 站实际视频标题与链接 |

## 功能与 LLM 工具（15 个）

| 工具 | 能力 | 数据源 |
|---|---|---|
| `query_ba_student_card` | 生成并直接发送角色高清综合卡片长图（顶部可选拼接测评卡，SQLite 索引预生成秒发） | SchaleDB + kivo + gamekee |
| `query_ba_skill` | 技能描述 + 各等级数值（EX / NS / NS+ / PS / SUB / WP） | SchaleDB |
| `query_ba_stats` | 完整 35 项双面板（`mode="both"\|"lobby"\|"battle"`），严格分离局外与局内，含专武阶位、爱用品、好感（`bond_level`）、能力解放与后援支援属性 | SchaleDB |
| `query_ba_review_card` | 角色测评卡：强度评级 + 就业场合 + 抽取建议，**直接发图** | gamekee 角评 |
| `query_ba_student_info` | 角色多维百科（`section`: `profile` 档案 / `gifts` 喜欢礼物 / `materials` 拉满养成材料与设计图 / `farm` 困难本碎片 / `summons` 召唤物） | SchaleDB + kivo |
| `query_ba_birthdays` | 今天及未来 N 天内过生日的学生列表 | SchaleDB + kivo |
| `query_ba_boss` | 总力战 / 制约解除 / 演习 Boss 机制、攻防属性（含 INS+ 变化）、地形与技能 | SchaleDB |
| `query_ba_schedule` | 日服 / 国际服卡池活动日程，以及国服 / B服总力战与大决战当期/预告日程 | SchaleDB + 什亭之匣 |
| `filter_ba_students` | 多条件图鉴筛选（攻击/护甲/职业/部队/学院/地形适性含专3 SS/武器/限定） | SchaleDB |
| `compare_ba_students` | 同练度并排对比两名学生的局外与局内面板差异及优势项 | SchaleDB |
| `query_ba_total_assault` | 总力战当期/指定期 Boss、时间、一二三档线、各难度通关人数、榜首配队与下期预告 | 什亭之匣 |
| `query_ba_raid_team` | 大决战档线 + 各期榜首三甲真实配队 | 什亭之匣 |
| `query_ba_assist` | 谁把某学生挂助战 → 好友码，可按星级/等级/专武/EX 下限筛 | 什亭之匣 |
| `query_ba_player` | 按好友码（字母数字串，如 `abcd123`）和区服查玩家档案/助战/排名，支持 `refresh=True` 强制刷新 | 什亭之匣 |
| `search_ba_guide` | B 站攻略视频标题 + 链接 | Bilibili |

## 安装

**方式一：插件市场** —— 面板「插件 → 插件市场」搜索 `ba_wiki`。

**方式二：手动**

```bash
cd <AstrBot>/data/plugins
git clone https://github.com/kermond369-nsis/astrbot_plugin_ba_wiki.git
# 目录名必须是 astrbot_plugin_ba_wiki
sudo systemctl restart astrbot     # 或面板里重载插件
```

**方式三：发布包** —— 从 [Releases](https://github.com/kermond369-nsis/astrbot_plugin_ba_wiki/releases) 下载 zip，
解压到 `<AstrBot>/data/plugins/`。

无需额外依赖（只用 AstrBot 自带的 Pillow 与 Python 标准库 `sqlite3` / `urllib`）。

## 使用

### 免斜杠泛指令（不用记 `/ba`，0 Token 秒回）

命中即直接回复并截断 LLM（零 Token 消耗）；普通闲聊与多角色开放对比（如「未花和若藻哪个强」）静默放行给正常聊天 / LLM。

- **群聊**：默认需 `@机器人` 或唤醒词触发（防刷屏，可在配置 `fuzzy.group_require_wake` 关闭改为直出）
- **私聊**：始终免 `@` 直出

```
若藻                        直接发高清综合卡片长图（含测评卡）
满（礼服）                   同上，支持任意语言 / 绰号 / 形态
ba 若藻 ns                  免斜杠等价前缀（也支持 BA / 档案 / 蔚蓝档案）
若藻技能 / 若藻ns / 若藻 ex 3 / 爱丽丝大招 / 若藻专武技能
若藻面板 / 若藻局外面板 / 若藻局内面板 / 爱丽丝（临战） 专3 面板
康娜泳装值得抽吗 / 水星野强不强 / 未花怎么样 / 若藻测评
借若藻 无限制决战 好友<=40 / 借水星野 全球服 总力战 / 借若藻 全部 好友不限 / 谁挂了若藻
下页 / 上页                 助战查询后直接翻页（无翻页会话时自动放行）
这期总力战 / B服总力战档线 / 总力战人数 / 这期大决战 / 大决战配队
查玩家 abcd123 B服 / 刷新好友码 abcd123
若藻档案 / 若藻礼物 / 若藻材料 / 星野碎片 / 伊吕波召唤物 / 近期生日
boss 大蛇 / 日服日程 / 筛选 神秘 室内 SS 输出
大蛇攻略 / 大蛇作业 / 搜攻略 大蛇
```

### 手动指令（`/ba`）

```
/ba 若藻                        全部技能概览
/ba 若藻 ns                     普通技能逐级数值
/ba Swimsuit Hoshino ex 5       支持带空格英文名 + 槽位 + 等级
/ba 卡片 若藻                   高清综合卡片图（加「重绘」强制重绘）
/ba 卡片 状态 / /ba 卡片 预生成  查看 SQLite 卡片预生成进度 / 手动触发增量预构建
/ba 面板 爱丽丝（临战）          局外 + 局内完整双面板（默认满配）
/ba 局外面板 若藻               仅看局外大厅面板
/ba 局内面板 若藻               仅看局内战斗面板
/ba 面板 爱丽丝（临战） 技能1 装备10/9/9 武器50 好感50 能力解放0/25/0
/ba 面板 若藻 无专武            无专武（武器 0 / 专 0，不影响爱用品）
/ba 总力战 [区服] [期数] [档位]  总力战当期/指定期 Boss、档线、各难度人数与榜首配队
/ba 大决战 [区服] [期数] [档位]  大决战档线与各甲榜单配队（如 /ba 大决战 B服 22 二档）
/ba 借 若藻 总力战 5星 Lv90 专2 EX5 好友<=40  谁挂助战 + 好友码（5 种玩法，8 个区服，默认好友≤45；缺玩法会追问 1~5；可翻页）
/ba 查玩家 <好友码> [区服]       好友码查玩家档案、助战位与排名（如 abcd123）
/ba 刷新好友码 <好友码> [区服]   强制向什亭之匣刷新好友码最新数据
/ba 测评 星野（泳装）            发测评卡（强度/就业/抽取建议）
/ba 档案|礼物|材料|碎片|召唤物 <角色>   角色档案 / 喜欢礼物 / 养成材料 / 困难本 / 召唤物
/ba 生日 [天数]                 近期过生日学生（默认 14 天）
/ba boss <名称>                 总力战 / 制约解除 / 演习 Boss 机制与属性
/ba 日程 [区服]                 日服/国际服活动卡池与国服/B服赛期日程
/ba 筛选 神秘 室内 SS 输出      多条件筛选学生
/ba 对比 若藻 未花 [专3]        同口径双角色局外/局内面板对比
/ba 攻略 国服 大决战 大蛇        B 站攻略视频
/ba 字体 [修复]                 检查/修复文本转图片所需 CJK 字体
```

面板参数（都可省略，默认满配）：

| 参数 | 写法 | 默认 |
|---|---|---|
| 等级 | `Lv90` / `90级` / `满级` | 90 |
| 星级 | `5星` | 5★ |
| 专武阶位 | `专4` / `无专武` | 专4（决定武器等级上限 30/40/50/60；`无专武` 设为武器 0 / 专 0） |
| 武器等级 | `武器60` | 60（超上限自动夹取） |
| 装备档 | `T10` / `装备10/9/9` | 数据最高档 T10/T10/T10 |
| 爱用品 | `无爱用品` / `不带爱用品` | 有数据即计入（与 `无专武` 独立） |
| 好感 | `好感50` | 每份 50（含全部皮肤，合计生效） |
| 能力解放 | `能力解放0/25/0`（生命/攻击/治疗） | 25/25/25 |
| 技能 | `技能10` | 10（被动/辅助/武器被动按此等级取值） |

### 输出示例：局外 / 局内双面板

`/ba 面板 爱丽丝（临战）` 会清晰分块输出 **【局外面板（大厅/纯养成）】**（不含被动/专2/辅助自 Buff 与专4克制）与 **【局内面板（战斗/含被动&专2&辅助自Buff、专3地形、专4克制）】**，并在局内块前列出全部变化项（含地形升阶）。后援（Special，`SquadType == "Support"`）角色会额外给出按局外面板折算的前排支援属性加成。

### 输出示例：技能

```
椎名纺（ツムギ）
（通用中文:䌷 / 繁中:紬 / 英文:Tsumugi / 日服:ツムギ / 韩文:츠무기 / 泰文:ツムギ / 国服:纺）
【普通技能(NS)】灵感
Lv1: 每40秒：
对自身造成以下效果：
- 回复自身治愈力99%的生命值.
…
Lv10: 每40秒：
对自身造成以下效果：
- 回复自身治愈力158%的生命值.
```

### 输出示例：助战

```
国服「若藻」助战（5★以上、Lv90+、专武2+、EX5+）
第 1/17 页 · 共 168 人 · 每页 10
1. 玩家甲 — 好友码 abcd123  5★ Lv90 专2 EX5
2. 玩家乙 — 好友码 efgh456  5★ Lv90 专3 EX5
翻页：/ba 下页

数据来源：什亭之匣 https://arona.icu
```

## 多区服名称

同一学生三套中文译名互不相同，插件全部认：

| 输入 | 命中 |
|---|---|
| `阿露` / `爱露` / `亞瑠` | 同一人（通用中文 / 国服 / 国际服） |
| `Aru` / `アル` / `아루` | 同一人 |
| `泳装星野` / `星野泳装` / `水着星野` / `Swimsuit Hoshino` | 星野（泳装） |
| `水星野` / `大叔` / `社长` / `藻子姐` | 官方绰号表（精确命中） |
| `星野水` | 形态词不认识 → 列出候选让你选 |

国服未上线角色（如椎名纺）显示为 **椎名纺（ツムギ）**，不显示 SchaleDB 的占位字。
解析规则与显示策略见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 配置

`<AstrBot>/data/config/astrbot_plugin_ba_wiki_config.json`，或面板插件页修改：

| 项 | 默认 | 说明 |
|---|---|---|
| `fuzzy.enable` | 开 | 启用免斜杠泛指令查询（命中截断 LLM，0 Token 秒回） |
| `fuzzy.group_require_wake` | 开 | 群聊是否需要 `@机器人` 或唤醒词才触发（私聊始终直出） |
| `fuzzy.bare_student` | 开 | 直接发送学生名时自动输出高清综合卡片长图 |
| `card.include_review_card` | 开 | 综合卡片顶部自动等宽拼接 gamekee 测评卡（无卡角色自动跳过） |
| `card.prebuild` | 开 | 启动与上游数据变更后在后台按角色哈希增量预构建成品卡片（写入 `cards_index.db`） |
| `assist.default_max_friends` | 45 | 助战查询默认只显示好友数 ≤ 该值的玩家（填 0 表示不限） |
| `assist.ask_type_if_missing` | 开 | 借学生未指明玩法类型时主动追问（1.总力战 / 2.战术考试 / 3.无限制决战 / 4.占领战 / 5.全部）；关闭则默认总力战 |
| `review.enable` | 开 | 角色测评卡（`/ba 测评` + 发图工具）；索引一周刷新一次 |
| `font.auto_download` | 开 | 启动时检查文本转图片与制卡所需 CJK 字体，缺了自动补 |
| `font.mirror_prefix` | 空 | 自定义字体下载加速反代前缀（优先尝试，失败回退内置镜像） |

### 别名表

编辑插件数据目录的 `aliases.json`（首次启动自动生成模板）：

```json
{
  "_说明": "键是群里的叫法，值是官方名（任意语言）/ 角色 ID / 显示名",
  "藻哥": "若藻",
  "石头": "10007"
}
```

改完在插件页点「重载插件」生效；以 `_` 开头的键会被忽略，可用来写注释。

## 字体（文本转图片或制卡出现方块时）

中文变 □□□ 是宿主机缺 CJK 字体，插件自带修复：插件页「字体」标签 → **下载 / 修复字体**，
或发 `/ba 字体 修复`，或手动把任意 CJK 字体放到 `<AstrBot data>/font.ttf`。

> ⚠️ 不要用 `DroidSansFallbackFull.ttf` 这类 fallback 字体：只有 CJK 没有拉丁，数字和英文会变方块。

细节见 [docs/DEPLOY.md](docs/DEPLOY.md) 的「文本转图片时的中文字体」。

## 数据来源与合规

| 来源 | 用途 | 说明 |
|---|---|---|
| [SchaleDB](https://schaledb.com) | 技能数值、局外/局内面板、七语言名称、装备/道具/家具/关卡/Boss/召唤物/日程 | 权威数值源，`.min.json` + ETag 增量刷新 |
| [kivo.wiki](https://kivo.wiki) | 通用中文 / 国服 / 国际服译名、官方绰号、CV/原画/生日/实装日期等档案补充 | 并发抓取 + 24h 磁盘缓存 |
| [什亭之匣 arona.icu](https://arona.icu) | 总力战/大决战档线与配队、助战位、好友码查询与刷新 | 需自己的 token（`<QQ号>:<密钥>`，与首次请求 IP 绑定），配置见 [docs/ARONA-AUTH.md](docs/ARONA-AUTH.md) |
| [Bilibili](https://www.bilibili.com) | 攻略视频 | 仅标题与链接，不转载内容 |
| [gamekee 碧蓝档案 wiki](https://ba.gamekee.com) | 角色测评卡 | 校委会攻略组制作的「角色评分」系列；按需下载原图发群，不镜像不转载 |

**数据版权归各来源站所有**，本插件只做聚合查询与格式化展示，输出均附带来源行。
使用 arona 接口前请在 [arona.icu](https://arona.icu) 完成「数据来源备注」声明。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/DEPLOY.md](docs/DEPLOY.md) | 部署、目录、预热、验收、排障、字体 |
| [docs/ARONA-AUTH.md](docs/ARONA-AUTH.md) | arona 鉴权：直连 / 中转、优先级、错误码、自检 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 分层、数据源、双面板模型、综合卡片预构建、泛指令路由 |
| [docs/INTERNALS.md](docs/INTERNALS.md) | 数据追新机制、内存缓存、SQLite 卡片索引与内部实现 |
| [deploy/docker/README.md](deploy/docker/README.md) | arona 中转镜像（协议、部署、反代） |
| [tools/arona-api.md](tools/arona-api.md) | arona 接口参考（对齐 Apipost 43 项接口与 `server` 必传规则） |

## 常见问题

<details>
<summary>「群里为什么不 @ 机器人就不回？」</summary>

0.9.0 起 `fuzzy.group_require_wake` 默认开启（防大群刷屏），群聊需 `@机器人 若藻` 或带唤醒词触发，私聊始终免 `@` 直出。若小群希望直接说话触发，可在插件设置页把 `fuzzy.group_require_wake` 关掉。
</details>

<details>
<summary>「查玩家为什么报好友码不对？」</summary>

什亭之匣的好友码是**字母数字串**（如 7 位 `abcd123`），不是纯数字 QQ 号，也不支持昵称查询；且上游已强制要求携带区服 `server`（如 `/ba 查玩家 abcd123 B服`）。
</details>

<details>
<summary>「XX 的测评卡没有吗？」</summary>

测评卡来自 gamekee 碧蓝档案 wiki 的「角色评分」系列，攻略组按学园分篇发布，
目前覆盖约 280 个角色（含换装）。**新角色上卡有滞后**，联动和个别低星角色可能还没卡。
索引一周自动刷一次；综合卡片在无测评卡时会自动跳过顶部拼接，照常输出完整数据卡片。
</details>

<details>
<summary>报 <code>code 4002 / 4003 / 4005 / 4007</code></summary>

- `4002`：缺少有效 token 或未在 arona.icu 完成「数据来源备注」声明。
- `4003`：限流或额度用尽（公共测试 token `uuz:uuz` 全局共享 5 req/s，换个人 token 即可）。
- `4005`：同一 token 从非绑定 IP 反复请求触发封禁；立即停手勿重试并核对出口 IP。
- `4007`：token 无效或已绑定到其他 IP，见 [docs/ARONA-AUTH.md](docs/ARONA-AUTH.md)。
</details>

## 开发

```bash
python -m compileall -q .     # 仓库根目录就是插件包
python tests/selfcheck.py     # 全量回归自检
```

`tests/golden.md` 是人工对照表，`tests/selfcheck.py` 覆盖其中可自动化部分。

## 许可证

[AGPL-3.0](LICENSE) —— 与 AstrBot 生态一致。二次开发或分发请保留来源与许可证。
