# astrbot_plugin_ba_wiki —— 内部机制与实现说明

给 AstrBot 的 Agent 和群友一个**可信、极速的 BA 数据源**，替代"让模型凭记忆编数字"。

## 数据源与热缓存

- **SchaleDB（`.min.json`）**：全部 10 张表（`students`、`names`、`equipment`、`items`、`furniture`、`stages`、`raids`、`summons`、`localization`、`config`）优先拉 `.min.json`（学生表从 5.2 MB 降至 1.7 MB，本地文件名仍保留 `students_zh.json` 兼容），并附线程安全 `(path, mtime_ns, size)` 进程内热缓存（热查询 < 0.02 ms，免重复 `json.load`）。
- **kivo.wiki**：列表分页 `page_size=100`（52 页降至 6 页）+ 温和并发抓取详情（`max_workers=4` + 限流与重试），保留全部译名/绰号及 13 项扩展档案字段，24h 磁盘缓存 + `(path, mtime_ns, size)` 热缓存。
- **arona.icu（什亭之匣）**：总力战综合、大决战档线与配队、助战分页、好友码详情/排名/刷新/历史；全部 `friends/*` 强制携带 `server`；滑动 5 分钟 + 256 条 LRU 缓存；`MIN_INTERVAL = 0.25s` 节流。
- **gamekee 8.x 角评**：按学园抓取校委会攻略组角色评分卡，每周增量刷新，本地落盘发图。
- **缓存目录**：`data/plugin_data/astrbot_plugin_ba_wiki/`
  - `students_zh.json`、`names.json`、`meta.json`、`equipment_zh.json` 及按需表
  - `kivo_students.json`
  - `review_cards.json`、`review_cards/`
  - `cards_index.db`、`cards_prebuilt/`、`card_assets/`
  - `aliases.json`（用户别名表，兼容读取旧 `nicknames.json`）

## 追新机制（ETag 条件请求）

| 情况 | 行为 | 成本 |
|---|---|---|
| 距上次检查 < 1 小时 | 什么都不做（热缓存直接返回，不写 `meta.json`） | 0 |
| 距上次检查 ≥ 1 小时 | 带 `If-None-Match` 条件请求 | 一次 304，**零下载** |
| 上游 ETag 变了（有新角色/改数值） | 下载 `.min.json` + 重建七语言名称表（`zh` 直接复用已落盘文件）+ 触发综合卡片增量重构建 | 约 1.7 MB |
| 距文件修改 > 7 天（兜底） | 无条件全量下载 | 约 1.7 MB |

## 启动预热与优雅退出

- `initialize()` 排入后台预热任务（SchaleDB 检查 → kivo 后台同步 → 测评卡同步 → 综合卡片增量预构建）及字体检查任务，立刻返回不阻塞 AstrBot 启动。
- `terminate()` 在卸载/重载时设置 `threading.Event` 停止信号并取消所有后台 `asyncio.Task`，避免僵尸线程或卡死退出。
- 手动全量同步：`python sync_data.py`（同时同步 SchaleDB 与 kivo）。

## 综合卡片 SQLite 索引与增量预构建

- `sources/card.py` 使用纯 Pillow 渲染高清 PNG 长图，在 `<data_dir>/cards_index.db` 中按 `(student_id, include_review)` 记录每个角色的 `card_code`、`source_hash`（综合角色数据 + 测评卡 URL/版本 + 渲染 Schema 版本）与成品图路径。
- 收到查询时先查 `cards_index.db`：命中且哈希一致则零计算秒发图（`< 5ms`）；未命中或强制重绘时实时渲染并原子替换写入索引。
- 后台 `prebuild_all(..., concurrency=2, stop_event=...)` 在启动及上游数据变更后自动扫描全部学生，未变角色直接跳过，仅重拼接数据变动或新上测评卡的角色。

## 局外 / 局内双面板

`sources/stats.py` 提供 `compute_split(...)` 与 `compute(..., in_battle=...)`：
- **局外（`lobby`）**：等级 + 星级 + 装备 + 爱用品 + 武器基础 + 好感（含 `FavorAlts`）+ 能力解放。
- **局内（`battle`）**：局外基础上叠加 `Passive` / `ExtraPassive` / 专2 `WeaponPassive` 自 Buff、专3 最优地形升阶与前锋专4主属性克制 +10%。
- **支援属性**：严格按 `is_support_student(record)`（`SquadType == "Support"`）判定，且仅由**局外面板**折算给前排。

## 规范化指令组与泛指令路由

- `main.py` 注册 `@filter.command_group("ba")` + 29 条单层 `@ba_group.command(...)`（23 条公开查询 + 6 条管理员维护：`字体` / `卡片状态` / `卡片预生成` / `卡片重绘` / `刷新数据` / `清缓存`），管理员指令严格将 `@filter.permission_type(filter.PermissionType.ADMIN)` 置于 `@ba_group.command(...)` 外层，保证 AstrBot 4.x `get_handler_or_create()` 保留 `extras_configs["sub_command"]=True` 且正确呈现树形权限分级。
- `fuzzy_listener` 设为 `priority=-10`，在全部 `priority=0` 子指令之后执行：一方面承接 `/ba <角色> [槽位] [等级]` 技能简写兜底（屏蔽全部已注册子指令名与别名，绝不绕过鉴权或复活 WebUI 禁用子指令），另一方面提供免斜杠自然短语解析与助战 1~5 追问续查。
- `directory.py` 在 `load_all()` 中同时缓存 `bases` 基名表并将学生 ID 直接索引入 `index`，`_resolve_alias_target` 同时支持官方名、显示名、DevName 与 kivo 译名/绰号。
- `fuzzy.py` 提供无副作用的 `parse_fuzzy(text, data_dir, has_page_state=..., allow_bare=...)`，把免斜杠自然短语翻译为 `/ba` 子命令交给 `commands.handle_ba` 分发，命中后 `event.stop_event()` 截断 LLM（0 Token）；裸学生名（`allow_bare=True`）默认路由至 `卡片 <角色>`；翻页词仅在 `has_page_state=True` 时命中；多角色开放对比与长句闲聊静默放行。

## 独立设置面板架构

- `main.py` 保留 `AstrBotConfig` 原对象（不转 `dict`），通过 `panel_api.register_panel_apis(self)` 挂载 18 条 `/astrbot_plugin_ba_wiki/*` Web API（含首屏 `panel/monitor`、`panel/cache/clear` 与向下兼容 `/font/status`、`/font/download`）。
- 后端返回扁平 JSON（顶层不含 `"data"` 键，避免被 AstrBot `PluginViewPage` bridge 解包丢字段）；配置更新按分组深合并后持久化；arona 连通自检严格脱敏；别名表保存后立即调用 `directory.invalidate(data_dir)`。
- 前端统一收口至 `pages/settings/`，不与 `views/` 或旧 `pages/font/` 并存。

## 目录结构

```
main.py               AstrBot 胶水（生命周期 / terminate / 工具绑定 / 29 条 /ba 子指令组 / priority=-10 兜底与 fuzzy / panel_api 挂载）
panel_api.py          独立运行监视与运维面板后端 HTTP API（18 条路由，含脱敏遥测、白名单清缓存与分组配置持久化）
pages/settings/       独立设置面板前端单入口（index.html / style.css / app.js）
fuzzy.py              免斜杠泛指令解析与意图路由
tools.py              15 个 LLM 工具定义与 payload 组装
commands.py           /ba 全分支分发、参数解析与管理员守卫
directory.py          多语言 + kivo + 别名解析与显示策略
skills.py             技能槽位映射与逐级数值展开
render.py             全部文本渲染
sources/
  schaledb.py         SchaleDB 10 表按需缓存 + mtime 内存缓存
  kivo.py             kivo 并发抓取 + 扩展档案字段 + mtime 内存缓存
  stats.py            局外/局内双面板与支援属性引擎
  wiki_queries.py     B/C/D 组 10 项百科查询
  card.py             Pillow 高清综合卡片 + SQLite 索引与增量预构建
  reviewcard.py       gamekee 角评卡索引与图片缓存
  font.py             CJK 字体自检与 mirror_prefix 镜像下载
clients/
  arona.py            什亭之匣全接口（总力战/大决战/助战/好友码）
  bilibili.py         B 站攻略搜索
```

## 自检 / 回归

```bash
python -m compileall -q .
python tests/selfcheck.py
```
