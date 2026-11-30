# 架构与数据模型

## 分层

| 模块 | 职责 |
|---|---|
| `main.py` | AstrBot 胶水：生命周期（`initialize` / `terminate`）、`AstrBotConfig` 原对象保留、工具 `__module__` 对齐、规范化 `@filter.command_group("ba")` 29 条单层子指令（23 公开 + 6 管理员）、低优先级（`priority=-10`）`/ba` 简写兜底与 `fuzzy_listener` 接线、`panel_api.register_panel_apis(self)` 挂载 |
| `panel_api.py` | 独立运行监视与管理员运维控制台后端 API（18 条 `/astrbot_plugin_ba_wiki/*` 路由，含首屏聚合遥测 `panel/monitor`、安全白名单缓存清理 `panel/cache/clear`、配置分组深合并持久化、卡片库管理与明细、6 条数据流健康与脱敏自检、别名表实时增删改、环形运维日志与向下兼容旧 `/font/*` 路由） |
| `pages/settings/` | 独立监控运维面板前端单入口（`index.html` / `style.css` / `app.js`，配合 `.astrbot-plugin/i18n/` 中英文侧边栏页签，显式先载 `bridge-sdk.js` + `defer app.js` 动态获取 Bridge，浅/深色首帧无闪烁主题、5 个功能标签页、零外部 CDN 与严格防 XSS） |
| `fuzzy.py` | 免斜杠泛指令解析与意图路由（纯逻辑，防误触，把自然短语翻译为 `/ba` 子命令） |
| `tools.py` | 15 个高内聚 LLM 工具定义与 payload 组装（docstring 即模型路由契约） |
| `commands.py` | `/ba` 全部分支分发（技能 / 卡片 / 双面板 / 测评 / 总力战 / 大决战 / 助战 / 翻页 / 玩家查询与刷新 / 档案 / 礼物 / 材料 / 碎片 / 召唤物 / 生日 / Boss / 日程 / 筛选 / 对比 / 攻略 / 管理员维护指令与 `is_event_admin` 守卫） |
| `directory.py` | 名字解析：七语言 + kivo + 别名索引、基名缓存、判定链与显示策略 |
| `skills.py` | 技能槽位映射与逐级数值展开（纯函数） |
| `render.py` | 全部面向用户的文本格式化与来源行 |
| `sources/schaledb.py` | 全量 10 表按需读取（`.min.json` + ETag / 7 天缓存 + `(path, mtime_ns, size)` 进程内热缓存） |
| `sources/kivo.py` | 补充中文名、官方绰号与 13 项档案字段（`page_size=100` + 并发抓取 + 24h 磁盘缓存 + mtime 热缓存） |
| `sources/stats.py` | SchaleDB 面板引擎：严格区分局外（`lobby`）与局内（`battle`）双面板、`compute_split()`、后援支援属性（`SquadType == "Support"`） |
| `sources/wiki_queries.py` | B/C/D 组 10 项百科查询（档案/礼物/材料/碎片/召唤物/生日/Boss/日程/筛选/对比） |
| `sources/card.py` | 纯 Pillow 高清综合卡片长图渲染 + SQLite 索引库（`cards_index.db`）+ 后台按角色哈希增量预构建 |
| `sources/reviewcard.py` | 角色测评卡：gamekee 8.x 角评页索引、卡片图下载与本地缓存 |
| `sources/font.py` | T2I / 制卡 CJK 字体检查、位图字形自检与支持 `mirror_prefix` 的镜像下载 |
| `clients/arona.py` | 什亭之匣客户端：总力战综合、大决战档线与配队、助战分页、好友码详情/排名/刷新/总力及大决战历史（`/api/friends/find` 主调与官网对齐的国服/B服 `2->1` 归一化、响应体 `data.server` 真实区服反标、4003 45s 短熔断防雪崩、256 条 LRU 缓存） |
| `clients/bilibili.py` | B 站攻略视频搜索（带过期与 256 条容量淘汰） |

## 数据源与关联键

| 源 | 提供 | 规模（动态增长，勿硬编码） |
|---|---|---|
| SchaleDB `*.min.json` | 技能、面板、七语言名、装备、道具/礼物、家具、关卡、Boss、召唤物、词条与日程配置 | 约 283 名学生 |
| kivo.wiki | 通用中文 / 国服译名 / 国际服繁体 / 官方绰号 + CV/原画/生日/身高/实装日期/礼物家具 | 约 518 条 |
| arona.icu | 总力战档线/人数/配队、大决战档线/配队、助战位、好友码详情/排名/刷新 | 按赛期实时 |
| gamekee「角色评分」 | 角色测评卡（校委会攻略组 8.x 系列，按学园分篇） | 约 280 张 |

**关联主键统一为 SchaleDB Id**（kivo 的 `character_datas[].character_id`）。不以角色名或 DevName 作为主键。

## 规范化指令组与免斜杠泛指令路由（`main.py` / `fuzzy.py`）

1. **指令组与权限分级**：`main.py` 使用 `@filter.command_group("ba")` 挂载 29 条单层 `@ba_group.command(...)` 子指令（23 条所有人可用查询指令 + 6 条维护指令：`字体`、`卡片状态`、`卡片预生成`、`卡片重绘`、`刷新数据`、`清缓存`）。管理员指令严格遵循 `@filter.permission_type(filter.PermissionType.ADMIN)` 在外层、`@ba_group.command(...)` 在内层的装饰器顺序，确保在 AstrBot WebUI「管理行为 → 指令」正确归属 `ba` 指令组并标注管理员权限，同时 `commands.py` 对维护分支与兼容旧写法（`/ba 卡片 状态`、`/ba 卡片 预生成`、`/ba 卡片 <角色> 重绘`）做 `event.is_admin()` 二次守卫；
2. **`/ba <角色>` 低优先级兜底**：因 AstrBot 不会执行 `CommandGroupFilter` 函数体，`fuzzy_listener` 挂在 `@filter.event_message_type(filter.EventMessageType.ALL, priority=-10)`（低于所有 `priority=0` 子指令）。当 `/ba <角色> [槽位] [等级]` 未命中任何子指令时，先核验首词**不属于任何已注册子指令名或别名**（杜绝绕过管理员权限或复活 WebUI 已禁用指令），再仅走纯技能查询路径 `commands.handle_ba_skill_default()` 并截断 LLM；
3. **免斜杠泛指令**：命中后调用 `commands.handle_ba(self, event, text_override=cmd_text)` 并执行 `event.stop_event()` 截断 LLM（0 Token 秒回）；未命中静默放行给聊天 / LLM；
4. 群聊默认要求 `@机器人` 或唤醒词（`fuzzy.group_require_wake=true`），私聊免 `@` 直出；
5. 忽略以 `/`、`!`、`！` 开头的消息（`/ba` 简写兜底除外），并与子指令共享事件处理标记 `_ba_wiki_handled`，保证与 `/ba` 子指令零重复响应；
6. 非 `ba ` 显式前缀短语限制长度 ≤ 40 字符、拦截多角色开放对比问法（「未花和若藻哪个强」等放行给 LLM）、且角色名必须经 `directory.resolve()` 严格命中；翻页词仅在当前会话存在翻页状态时生效；
7. 开启 `fuzzy.bare_student`（默认开）时，直接发纯学生名自动路由到 `卡片 <角色>` 输出高清综合卡片图。

## 独立运行监视与管理员运维控制台（`panel_api.py` + `pages/settings/` + `.astrbot-plugin/i18n/`）

- 统一单入口 `pages/settings/`（严禁与 `views/` 共存），通过 `.astrbot-plugin/i18n/{zh-CN,en-US}.json` 同时提供 `metadata`、`views.settings`、`pages.settings` 译名，确保 AstrBot 4.29.4 侧边栏平铺模式、按插件分组模式与组件详情页 100% 呈现中文标题；
- `index.html` 在 `./app.js` 前显式声明 `<script src="/api/plugin/page/bridge-sdk.js"></script>` 且 `./app.js` 挂 `defer`，`app.js` 经动态 `getBridge()` 接入宿主 Bridge 并通过 `<head>` 首帧同步脚本防浅/深色闪烁；
- `main.py` 保留 AstrBot 传入的 `AstrBotConfig` 原对象（不转普通 `dict`），在 `__init__` 通过 `panel_api.register_panel_apis(self)` 挂载全部 18 条 `/astrbot_plugin_ba_wiki/*` 路由（含首屏 `panel/monitor`、`panel/cache/clear` 与向下兼容的 `/font/status`、`/font/download`），全部响应无顶层 `"data"` 键；
- 配置保存按分组深合并后调用 `save_config_async` / `save_config` 持久化；所有监控与自检接口严禁回传 token / proxy key / 私密代理主机明文；缓存清理严格走白名单，绝不触碰凭据与 `aliases.json`；别名表编辑后即时调用 `directory.invalidate(data_dir)` 生效。

## 高清综合卡片与 SQLite 预构建（`sources/card.py`）

- 索引库：`<data_dir>/cards_index.db`（标准库 `sqlite3`，表 `student_cards` 主键 `(student_id, include_review)`），记录 `card_code`、`source_hash`（覆盖该角色 SchaleDB 技能/面板/材料/装备/礼物/家具 + kivo 档案 + 测评卡 URL/版本 + 卡片 Schema 版本）、`image_path`、`has_review`、`review_version`、`file_size`、`render_ms`、`updated_at`；
- 成品图落盘：`<data_dir>/cards_prebuilt/`，保留全量学生不淘汰；图标缓存于 `<data_dir>/card_assets/`；
- 查询命中 `cards_index.db` 且 `source_hash` 一致时直接返回本地 PNG 路径给 `Image.fromFileSystem(path)`（零计算秒发图）；
- `main.py` 在启动预热、`schaledb.refresh` ETag 变更、`kivo` 与 `reviewcard` 同步完成后自动触发后台温和并发增量预构建（`prebuild_all(..., concurrency=2, stop_event=...)`），仅重绘 `source_hash` 发生变化的学生，并在 `terminate()` 时优雅停止。

## 名称与显示策略

| 来源 | 内容 | 例（Aru） |
|---|---|---|
| SchaleDB `zh` | 通用中文（**不是**国服译名） | 阿露 |
| SchaleDB `tw` | 国际服繁体 | 亞瑠 |
| SchaleDB `en`/`jp`/`kr`/`th`/`vi` | 其他语言 | Aru / アル / 아루 |
| kivo `given_name_cn` | 国服译名（**显示用**） | 爱露 |
| kivo `nick_name` | 官方绰号 | 社长 |
| `aliases.json` | 用户自定义 | 藻哥 → 若藻 |

显示规则：

```
国服已上线（IsReleased[1] 为真） → kivo 国服译名，缺失回落 SchaleDB zh   例：爱露
国服未上线                        → kivo 中文全名 +（日文）                例：椎名纺（ツムギ）
形态（皮肤）                      → SchaleDB 名称里的括号标签             例：星野（泳装）
```

判定链：精确命中（七语言 / kivo / 绰号 / 别名 / DevName / ID / 显示名）→ 形态词 + 基名跨语言组合 → 基名命中形态词未知返回候选 → `suggest` 拼写提示。刻意不做任意子串命中。

## 槽位映射

| 玩家说法 | SchaleDB 字段 | 备注 |
|---|---|---|
| EX / 大招 | `Ex` | 有 cost，5 级 |
| 普通技能（NS） | `Public` | **不是 `Normal`** |
| 普通技能（专武强化 / NS+） | `GearPublic` | 开爱用品后 |
| 被动（PS） | `Passive` | —— |
| 辅助（Sub） | `ExtraPassive` | —— |
| 武器被动（WP / 专武技能） | `WeaponPassive` | 专 2 解锁 |
| 普通攻击 / 平 A | `Normal` | 只有帧数据，无数值 |

## 局外 / 局内双面板模型（`sources/stats.py`）

严格对照 SchaleDB 官方 `CharacterStats` / `TI()` / `pc()` 算法，默认单一口径（满配：Lv90、5★、专4/武器60、T10/T10/T10、爱用品有即计入、好感吃满含全部延伸皮肤、能力解放 25/25/25、技能 10），并彻底分离两套面板：

- **局外面板（`lobby`，`in_battle=False`）**：等级插值 + 星级系数 + 装备 + 爱用品（`Gear`）+ 专武武器基础（`Weapon`）+ 好感（含 `FavorAlts`）+ 能力解放；**不含**入场触发的 `Passive`/`WeaponPassive`/`ExtraPassive` 自 Buff、专 3 地形升阶与专 4 属性克制率。
- **局内面板（`battle`，`in_battle=True`）**：在局外基础上叠加被动 / 专2武器被动 / 辅助技能常驻自 Buff、专 3 最优地形升阶（如 S→SS）、以及前锋（`Main`）专 4 主属性克制率 +10%（后援不加克制率）。
- **后援支援属性（`support_bonus`）**：**严格按 `SquadType == "Support"` 判定**（仅后援 Special 角色输出，不按 `TacticRole` 误判），并严格按**局外面板**折算给前排（HP/攻 10%、防/治 5%，向下取整）。
- **无专武 vs 无爱用品**：`无专武`/`不带专武` 设为 `weapon_level=0, ue_tier=0`；`无爱用品`/`不带爱用品` 设为 `favorite_item=False`，二者互不干扰。

## 缓存与异步规范

| 数据 | 机制 |
|---|---|
| SchaleDB 10 表 | 条件请求（`If-None-Match`，1h 冷却 / 7d 兜底）+ 线程安全 `(path, mtime_ns, size)` 进程内热缓存 |
| kivo | 磁盘缓存 24h（后台刷新）+ `(path, mtime_ns, size)` 进程内热缓存 |
| 综合卡片 | SQLite `cards_index.db` 单角色内容哈希索引 + 磁盘全量成品图 |
| arona 查询结果 | 滑动 TTL 5 分钟 + 256 条 LRU 上限；请求节流 `MIN_INTERVAL = 0.25s` |
| bilibili 搜索 | 带过期与 256 条容量淘汰 |
| 异步执行 | 所有磁盘 I/O、网络请求与 Pillow 渲染统一放进 `asyncio.to_thread`；`terminate()` 取消全部后台任务与预构建信号 |

## 测试

```bash
python -m compileall -q .
python tests/selfcheck.py
```
