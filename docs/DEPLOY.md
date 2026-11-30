# 部署

## 环境要求

| 项 | 要求 |
|---|---|
| AstrBot | 4.x |
| Python | ≥ 3.10 |
| 出网 | `schaledb.com:443`、`api.kivo.wiki:443`、`api.arona.icu:443`（或中转）、`api.bilibili.com:443`、`ba.gamekee.com:443` |
| 磁盘 | 基础数据约 5 MB（`.min.json`）；若开启综合卡片全量预生成，约需额外 80~150 MB 存放全角色高清 PNG 与图标缓存 |

插件只用 AstrBot 自带的 `Pillow` 与 Python 标准库（`sqlite3` / `urllib`），无需额外安装依赖。

## 安装

**方式一：插件市场** —— AstrBot 面板 → 插件 → 插件市场，搜索 `ba_wiki`。

**方式二：手动**

```bash
cd <AstrBot>/data/plugins
git clone https://github.com/kermond369-nsis/astrbot_plugin_ba_wiki.git
# 目录名必须是 astrbot_plugin_ba_wiki
sudo systemctl restart astrbot     # 或在面板里重载插件
```

**方式三：发布包** —— 从 Releases 下载 zip，解压到 `<AstrBot>/data/plugins/`，
确认存在 `<AstrBot>/data/plugins/astrbot_plugin_ba_wiki/main.py`（不要多套一层目录）。

## 两个目录

| 目录 | 内容 | 是否随插件替换 |
|---|---|---|
| `<AstrBot>/data/plugins/astrbot_plugin_ba_wiki/` | 代码 | 是（升级时整体替换） |
| `<AstrBot>/data/plugin_data/astrbot_plugin_ba_wiki/` | 数据、缓存、卡片库、鉴权配置 | **否**（升级时保留） |

数据目录里的文件：

| 文件 / 目录 | 作用 | 可删 |
|---|---|---|
| `students_zh.json` | SchaleDB 技能与属性（`.min.json`，约 1.7 MB） | 可（下次启动重下） |
| `names.json` | 七语言名称表 | 可（随 SchaleDB 重建） |
| `meta.json` | ETag 与上次检查时间 | 可（等于强制重新校验） |
| `equipment_zh.json` / `items_zh.json` / `furniture_zh.json` / `stages_zh.json` / `raids_zh.json` / `summons_zh.json` / `localization_zh.json` / `config.json` | SchaleDB 按需缓存表（7 天） | 可（按需自动重下） |
| `kivo_students.json` | kivo 补充名与档案缓存（24h） | 可（下次启动后台并发重抓） |
| `review_cards.json` / `review_cards/` | gamekee 角评索引与原图缓存（7 天） | 可（自动重抓） |
| `cards_index.db` / `cards_prebuilt/` / `card_assets/` | 高清综合卡片 SQLite 索引库、全量成品 PNG 与图标缓存 | 可（按需重绘或 `/ba 卡片 预生成` 重建） |
| `aliases.json` | 用户别名/绰号 | 可（会重建模板，自定义内容丢失） |
| `arona_token.txt` / `arona_proxy.json` | arona 鉴权 | 见 [ARONA-AUTH.md](ARONA-AUTH.md) |

## arona 鉴权

两种模式（直连 / 中转）、优先级、错误码与自检方式见 [ARONA-AUTH.md](ARONA-AUTH.md)。
注意：上游已要求好友码接口（`friends/findRank`、`friends/refresh`、`friends/find` 等）必带 `server` 参数，本插件已全部适配。

## 启动与预热

插件 `initialize()` 只排后台任务，不阻塞 AstrBot 启动；卸载或重载时 `terminate()` 会优雅取消所有后台任务并停止卡片预构建线程。加载后日志应出现：

```
[ba_wiki] 已排入启动预热任务：SchaleDB 检查 + kivo 名字缓存同步
[ba_wiki] 已排入字体检查任务（缺失才下载）
[ba_wiki] kivo 名字缓存就绪：<N> 条 -> <data>/kivo_students.json
[ba_wiki] 综合卡片预构建完成：总计 <N>，新生成 <M>，跳过 <K>，失败 0，耗时 <T>s
```

| 时机 | 动作 | 预期 |
|---|---|---|
| 插件加载 | SchaleDB 条件检查（`If-None-Match`） | 上游未变则一次 304，零下载 |
| 插件加载后（后台） | kivo 并发抓取（`page_size=100` + 4 线程） | 十余秒完成；不阻塞查询 |
| 数据就绪 / 变更后（后台） | 综合卡片增量预构建（`concurrency=2`） | 仅重绘新增或哈希变化的角色，未变角色毫秒跳过 |

也可手动全量同步（SchaleDB + kivo）：

```bash
cd <AstrBot>/data/plugins/astrbot_plugin_ba_wiki
<python> sync_data.py
```

## 验收

| # | 操作 | 期望 |
|---|---|---|
| 1 | 面板插件页与独立设置面板 | 插件已启用无报错；侧边栏打开「蔚蓝档案数值查询」独立设置面板（`pages/settings/`），5 个标签页均正常加载且 arona 状态严格脱敏 |
| 2 | 「管理行为 → 指令」与工具列表 | `ba` 指令组可展开 29 条子指令（23 查询 + 6 管理员维护），每条含中文说明与正确权限徽章；15 个 LLM 工具全部注册并绑定 |
| 3 | `@机器人 若藻` 或 `/ba 卡片 若藻` | 秒发高清综合卡片长图（无方块乱码）；管理员发 `/ba 卡片状态` 显示已就绪数，非管理员调用维护指令被拒绝 |
| 4 | `/ba 若藻 ns` / `/ba 技能 若藻 ns` / `若藻ns` | 普通技能逐级数值；`/ba` 简写兜底与免斜杠均不重复触发、不消耗 LLM Token |
| 5 | `/ba 面板 爱丽丝（临战）` | 清晰分块输出 **【局外面板】** 与 **【局内面板】** 及变化项 |
| 6 | `/ba 总力战` / `/ba 大决战 B服` | 档线 + 通关人数/配队 + 来源行 |
| 7 | `/ba 借 若藻 5星` → `下页` | 分页抬头 + 好友码，翻页成功且条件/区服不变 |
| 8 | `/ba 查玩家 <好友码> [区服]` | 玩家档案与助战位（字母数字好友码 + 必带 `server`） |
| 9 | `/ba 档案 若藻` / `/ba 礼物 若藻` / `/ba boss 大蛇` / `/ba 日程 日服` | B/C/D 组返回准确中文数据 |
| 10 | `/ba 攻略 国服 大决战 大蛇` | B 站标题 + 链接 |
| 11 | 独立面板改配置 / 别名表 | 保存配置写入 `astrbot_plugin_ba_wiki_config.json`；新增别名立即实时解析命中免重载 |

## 配置项

`<AstrBot>/data/config/astrbot_plugin_ba_wiki_config.json`，或面板插件页修改：

| 项 | 默认 | 说明 |
|---|---|---|
| `fuzzy.enable` | 开 | 免斜杠泛指令查询（命中截断 LLM） |
| `fuzzy.group_require_wake` | 开 | 群聊需 `@机器人` 或唤醒词触发（私聊免 `@`） |
| `fuzzy.bare_student` | 开 | 纯角色名直出高清综合卡片 |
| `card.include_review_card` | 开 | 综合卡片顶部拼接测评卡 |
| `card.prebuild` | 开 | 后台自动按角色哈希增量预构建全部角色卡片 |
| `assist.default_max_friends` | 45 | 助战查询默认好友数上限（≤ N，填 0 不限） |
| `assist.ask_type_if_missing` | 开 | 借学生未指明玩法类型时主动追问 5 种玩法（关闭则默认总力战） |
| `review.enable` | 开 | 角色测评卡（`/ba 测评` + 发图工具） |
| `font.auto_download` | 开 | 启动时检查 CJK 字体，缺失自动补 |
| `font.mirror_prefix` | 空 | 字体下载自定义反代前缀（如 `https://ghfast.top`，留空走内置镜像） |

## 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| 插件列表里没有它 | 目录多套了一层 / `metadata.yaml` 丢失 | 确认 `plugins/astrbot_plugin_ba_wiki/main.py` 存在，看日志里的 ImportError |
| 群里不 `@` 机器人没反应 | `fuzzy.group_require_wake` 默认开启防刷屏 | `@机器人` 提问，或在插件设置关闭该开关 |
| 报 `code 4002` / `4003` / `4005` / `4007` | arona 侧 | 见 [ARONA-AUTH.md](ARONA-AUTH.md) |
| 查玩家提示好友码错误 | 传了昵称或区服不对 | 好友码为字母数字串（如 `abcd123`），且需核对区服 |
| `/ba 下页` 提示没有可翻页查询 | 会话超时（10 分钟） | 重新发 `/ba 借 ...` |
| 中文变方块（▯▯▯），数字英文正常 | 宿主机无 CJK 字体 | 见下节 |

## 文本转图片时的中文字体

AstrBot 的本地 T2I 与本插件的综合卡片渲染都依赖完整 CJK 字体：

```
<AstrBot data>/font.ttf          # 数据目录根，优先级最高
<AstrBot data>/font-bold.ttf     # 粗体面
/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc
```

插件自带自愈：启动时检查 `<data>/font.ttf` 与 `<data>/font-bold.ttf` 并做位图字形自检，缺失或残缺才补装；配置 `font.mirror_prefix` 会优先走自定义反代再回退内置镜像。也可在独立设置面板「字体管理」标签或由管理员发 `/ba 字体 修复` 手动触发。

> 不要用 `DroidSansFallbackFull.ttf` 这类只有 CJK、没有拉丁的 fallback 字体：数字与英文会变方块。

## 升级与回滚

```bash
# 升级：替换代码目录，保留数据目录
cd <AstrBot>/data/plugins
mv astrbot_plugin_ba_wiki astrbot_plugin_ba_wiki.old
unzip -q astrbot_plugin_ba_wiki-<版本>.zip -d .
sudo systemctl restart astrbot

# 回滚
rm -rf astrbot_plugin_ba_wiki && mv astrbot_plugin_ba_wiki.old astrbot_plugin_ba_wiki
sudo systemctl restart astrbot
```

`plugin_data/` 不受影响，回滚无需处理。

## 版本

版本号以仓库根目录的 `metadata.yaml` 为准，与 Releases 的 tag 对应。
