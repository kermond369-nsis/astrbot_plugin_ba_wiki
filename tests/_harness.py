# -*- coding: utf-8 -*-
"""测试用的 AstrBot 4.x 桩 + 插件加载器。

不用真的 AstrBot，精准复刻它影响本插件的核心行为（对齐实装 AstrBot 4.29.4）：

  1. 插件布局是 data/plugins/<目录名>/main.py，导入方式是
     __import__("data.plugins.<目录名>.main", fromlist=["main"])

  2. LLM 工具与指令 handler 只绑定 __module__ 等于插件主模块的方法
     （astrbot/core/star/star_manager.py: ft.handler.__module__ == metadata.module_path）

  3. 指令组与权限装饰器注册严格复刻 astrbot/core/star/register/star_handler.py 的
     get_handler_or_create() early-return 语义：
     - @ba_group.command(...) 必须在内层先创建 handler（写入 extras_configs["sub_command"]=True），
       @filter.permission_type(ADMIN) 必须在外层后附加权限过滤；
     - 若装饰器顺序写反，extras_configs["sub_command"] 会真实丢失！

  4. 独立设置面板：提供 Context.register_web_api、FakeAstrBotConfig（复刻顶层浅更新的
     save_config / save_config_async）以及 astrbot.api.web.json_response 桩。

数据目录放在 tests/.data/，首次运行会下载一次 SchaleDB，之后走缓存。
"""

import functools
import importlib
import inspect
import os
import shutil
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
WS = os.path.dirname(HERE)
PLUGIN_NAME = "astrbot_plugin_ba_wiki"
# 仓库根目录本身就是插件包（AstrBot 要求 metadata.yaml / main.py 在包根），
# 复制时把只服务于开发的东西剔除，还原成 AstrBot 实际安装后的目录内容。
PLUGIN_SRC = WS
PLUGIN_IGNORE_DIRS = {
    "tests", "deploy", "docs", "tools", "data",
    ".git", ".github", ".t1_backup", "__pycache__",
}
PLUGIN_IGNORE_PATTERNS = (*PLUGIN_IGNORE_DIRS, "*.zip", "*.pyc")
RUN_ROOT = os.path.join(HERE, ".run")
DATA_ROOT = os.path.join(HERE, ".data")
BASELINE_ZIP = os.path.join(WS, "backup-pre-t1.zip")
BASELINE_DIR = os.path.join(HERE, ".baseline", PLUGIN_NAME)

LOG = []                # [(level, message)]
LLM_TOOLS = []          # 假 llm_tools.func_list
COMMANDS = []           # 注册过的顶层 @filter.command 指令名
COMMAND_GROUPS = {}     # group_name -> FakeCommandGroup
STAR_HANDLERS = {}      # handler_full_name -> FakeStarHandlerMetadata
EVENT_LISTENERS = []    # 注册过的事件监听 [(event_type, fn_name, priority)]
WEB_APIS = []           # 最近通过 Context.register_web_api 注册的路由


class FakeTool:
    """只保留 star_manager 用到的那几个字段。"""

    def __init__(self, name, handler):
        self.name = name
        self.handler = handler
        self.handler_module_path = handler.__module__
        self.active = True


class FakeStarHandlerMetadata:
    """复刻 AstrBot 4.29.4 StarHandlerMetadata 核心字段。"""

    def __init__(self, fn, *, extras_configs=None, priority=0):
        self.handler = fn
        self.handler_name = fn.__name__
        self.handler_module_path = getattr(fn, "__module__", "")
        self.handler_full_name = f"{self.handler_module_path}_{self.handler_name}"
        self.desc = (fn.__doc__ or "").strip()
        self.priority = int(priority or 0)
        self.extras_configs = dict(extras_configs or {})
        self.event_filters = []
        self.command_name = None
        self.aliases = set()
        self.group_name = None
        self.is_group = False
        self.permission = "member"
        self.event_type = None


def _get_handler_or_create(fn, *, extras_configs=None, priority=None):
    """严格复刻 AstrBot 4.29.4 star_handler.py 的 early-return 语义。

    若 handler_full_name 已存在，直接返回原对象且**不合并** extras_configs！
    这样能真实捕获 `@filter.permission_type` 与 `@ba_group.command` 顺序写反的 bug。
    """
    full_name = f"{getattr(fn, '__module__', '')}_{fn.__name__}"
    existing = STAR_HANDLERS.get(full_name)
    if existing is not None:
        if priority is not None:
            existing.priority = int(priority)
        return existing
    meta = FakeStarHandlerMetadata(
        fn,
        extras_configs=extras_configs,
        priority=0 if priority is None else priority,
    )
    STAR_HANDLERS[full_name] = meta
    return meta


class FakeCommandGroup:
    """复刻 @filter.command_group 返回的组代理，支持 @group.command(...) 单层注册。"""

    def __init__(self, name, fn, alias=None):
        self.name = name
        self.fn = fn
        self.aliases = set(alias or ())
        self.sub_commands = []
        self.sub_groups = []
        self.desc = (fn.__doc__ or "").strip()

    def __call__(self, *args, **kwargs):
        return self.fn(*args, **kwargs)

    def command(self, name, alias=None, priority=0, **kwargs):
        sub_aliases = set(alias or ())

        def deco(fn):
            meta = _get_handler_or_create(
                fn,
                extras_configs={
                    "sub_command": True,
                    "group_name": self.name,
                    "parent_group": self.name,
                },
                priority=priority,
            )
            meta.command_name = name
            meta.aliases = set(sub_aliases)
            meta.group_name = self.name
            meta.event_filters.append(("command", name, set(sub_aliases)))
            fn.__command_name__ = name
            fn.__command_group__ = self.name
            fn.__command_aliases__ = set(sub_aliases)
            self.sub_commands.append(meta)
            return fn

        return deco

    def group(self, name, alias=None, **kwargs):
        def deco(fn):
            sub = FakeCommandGroup(name, fn, alias=alias)
            self.sub_groups.append(sub)
            return sub

        return deco


class FakeAstrBotConfig(dict):
    """复刻 AstrBot 4.29.4 AstrBotConfig（dict 子类 + 顶层浅 update 的 save_config / save_config_async）。"""

    def __init__(self, initial=None, *, async_save=True):
        super().__init__(initial or {})
        self.save_calls = []
        self.persisted_snapshot = {}
        self._sync_persisted()
        if not async_save:
            # 模拟只提供同步 save_config 的旧版/降级对象
            self.save_config_async = None

    def _sync_persisted(self):
        self.persisted_snapshot = {
            k: (dict(v) if isinstance(v, dict) else v) for k, v in self.items()
        }

    def save_config(self, replace_config=None):
        """复刻 AstrBotConfig.save_config：顶层浅 update 后落盘。"""
        if replace_config is not None:
            self.update(replace_config)
        self.save_calls.append(("sync", dict(replace_config) if replace_config is not None else None))
        self._sync_persisted()

    async def save_config_async(self, replace_config=None):
        """复刻 AstrBotConfig.save_config_async：顶层浅 update 后异步落盘。"""
        if replace_config is not None:
            self.update(replace_config)
        self.save_calls.append(("async", dict(replace_config) if replace_config is not None else None))
        self._sync_persisted()


class FakeContext:
    """复刻 AstrBot Context，支持 register_web_api。"""

    def __init__(self, *, support_web_api=True):
        self.web_apis = []
        if not support_web_api:
            self.register_web_api = None

    def register_web_api(self, path, view_handler, methods, desc=""):
        entry = {
            "path": str(path),
            "handler": view_handler,
            "methods": [str(m).upper() for m in (methods or ["GET"])],
            "desc": str(desc or ""),
        }
        self.web_apis.append(entry)
        WEB_APIS.append(entry)


def _install_stubs():
    if "astrbot" in sys.modules:
        return

    def _mk(name):
        m = types.ModuleType(name)
        sys.modules[name] = m
        return m

    def _log(level):
        def f(msg, *a, **k):
            LOG.append((level, str(msg)))
        return f

    root_pkg = _mk("astrbot")
    api = _mk("astrbot.api")
    root_pkg.api = api
    api.logger = types.SimpleNamespace(
        info=_log("info"), warning=_log("warning"), error=_log("error"), debug=_log("debug"))

    def llm_tool(name=None, **kwargs):
        def deco(fn):
            LLM_TOOLS.append(FakeTool(name or fn.__name__, fn))
            return fn
        return deco

    api.llm_tool = llm_tool

    web = _mk("astrbot.api.web")
    web.json_response = lambda data, status=200: data
    web.request = None

    star = _mk("astrbot.api.star")

    class Star:
        def __init__(self, context=None):
            self.context = context

    class StarTools:
        @staticmethod
        def get_data_dir(name):
            return os.path.join(DATA_ROOT, name)

    def register(*args, **kwargs):
        def deco(cls):
            cls.__star_meta__ = args
            return cls
        return deco

    star.Star = Star
    star.Context = FakeContext
    star.StarTools = StarTools
    star.register = register

    event = _mk("astrbot.api.event")

    class AstrMessageEvent:
        pass

    class _Filter:
        EventMessageType = types.SimpleNamespace(
            ALL="ALL",
            GROUP_MESSAGE="GROUP_MESSAGE",
            PRIVATE_MESSAGE="PRIVATE_MESSAGE",
        )
        PermissionType = types.SimpleNamespace(
            ADMIN="admin",
            MEMBER="member",
        )

        def command(self, name=None, alias=None, priority=0, **kwargs):
            def deco(fn):
                meta = _get_handler_or_create(fn, extras_configs={}, priority=priority)
                meta.command_name = name
                meta.aliases = set(alias or ())
                meta.event_filters.append(("command", name, set(alias or ())))
                fn.__command_name__ = name
                COMMANDS.append(name)
                return fn
            return deco

        def command_group(self, name, alias=None, **kwargs):
            def deco(fn):
                meta = _get_handler_or_create(
                    fn,
                    extras_configs={"is_command_group": True},
                    priority=0,
                )
                meta.command_name = name
                meta.aliases = set(alias or ())
                meta.is_group = True
                meta.event_filters.append(("command_group", name, set(alias or ())))
                grp = FakeCommandGroup(name, fn, alias=alias)
                COMMAND_GROUPS[name] = grp
                return grp
            return deco

        def permission_type(self, perm):
            def deco(fn):
                # 关键：不传 sub_command，复刻 AstrBot 4.29.4 真实顺序敏感性！
                meta = _get_handler_or_create(fn, extras_configs={})
                meta.permission = str(perm)
                meta.event_filters.append(("permission", str(perm)))
                fn.__permission_type__ = str(perm)
                return fn
            return deco

        def event_message_type(self, event_type=None, priority=0, **kwargs):
            def deco(fn):
                meta = _get_handler_or_create(fn, extras_configs={}, priority=priority)
                meta.event_type = event_type
                meta.event_filters.append(("event_message_type", event_type))
                fn.__event_message_type__ = event_type
                fn.__handler_priority__ = int(priority or 0)
                EVENT_LISTENERS.append((event_type, fn.__name__, int(priority or 0)))
                return fn
            return deco

        def __getattr__(self, item):
            def any_filter(*a, **k):
                def deco(fn):
                    return fn
                return deco
            return any_filter

    event.AstrMessageEvent = AstrMessageEvent
    event.filter = _Filter()

    # ---- 消息链 / 组件：测评卡要走图片，工具里用 event.send(MessageChain([Image...])) ----
    class BaseMessageComponent:
        type = "base"

    class Plain(BaseMessageComponent):
        type = "plain"

        def __init__(self, text=""):
            self.text = text

    class Image(BaseMessageComponent):
        type = "image"

        def __init__(self, url=None, file=None):
            self.url = url
            self.file = file

        @staticmethod
        def fromURL(url, **_):
            return Image(url=url)

        @staticmethod
        def fromFileSystem(path, **_):
            return Image(file=path)

    class MessageChain:
        def __init__(self, chain=None, **kwargs):
            self.chain = list(chain or [])

    comp_mod = _mk("astrbot.api.message_components")
    comp_mod.BaseMessageComponent = BaseMessageComponent
    comp_mod.Plain = Plain
    comp_mod.Image = Image

    event.MessageChain = MessageChain
    event.MessageEventResult = MessageChain

    api.web = web
    api.star = star
    api.event = event
    api.message_components = comp_mod
    root_pkg.core = _mk("astrbot.core")


def plugin_import_path():
    return "data.plugins.%s.main" % PLUGIN_NAME


def load_plugin():
    """把插件复制成 AstrBot 的目录布局再导入，返回主模块。"""
    _install_stubs()
    target = os.path.join(RUN_ROOT, "data", "plugins", PLUGIN_NAME)
    shutil.rmtree(target, ignore_errors=True)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.copytree(PLUGIN_SRC, target, ignore=shutil.ignore_patterns(*PLUGIN_IGNORE_PATTERNS))
    for d in (os.path.join(RUN_ROOT, "data"), os.path.join(RUN_ROOT, "data", "plugins")):
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "__init__.py"), "w").close()
    if RUN_ROOT not in sys.path:
        sys.path.insert(0, RUN_ROOT)
    return importlib.import_module(plugin_import_path())


def plugin_module(suffix):
    """取插件内的子模块，例如 plugin_module("directory")。"""
    return importlib.import_module("data.plugins.%s.%s" % (PLUGIN_NAME, suffix))


def load_baseline(dir_path):
    """把重构前的插件目录当成独立包导入，用于新旧对比。"""
    _install_stubs()
    if "baseline_plugin" in sys.modules:
        return sys.modules["baseline_plugin.main"]
    pkg = types.ModuleType("baseline_plugin")
    pkg.__path__ = [dir_path]
    sys.modules["baseline_plugin"] = pkg
    return importlib.import_module("baseline_plugin.main")


def bind_tools(plugin, module_path=None):
    """复刻 star_manager 的工具绑定规则，返回属于该插件且已绑定的工具。"""
    module_path = module_path or plugin_import_path()
    for tool in LLM_TOOLS:
        handler = tool.handler
        matched = getattr(handler, "__module__", None) == module_path or (
            isinstance(handler, functools.partial) and tool.handler_module_path == module_path)
        if matched:
            raw = handler.func if isinstance(handler, functools.partial) else handler
            tool.handler_module_path = module_path
            tool.handler = functools.partial(raw, plugin)
    bound = []
    for tool in LLM_TOOLS:
        owned = (tool.handler_module_path == module_path
                 or tool.handler_module_path.startswith(module_path + "."))
        tool.active = tool.active and owned
        if tool.active:
            bound.append(tool)
    return bound


def data_paths(name):
    d = os.path.join(DATA_ROOT, name)
    os.makedirs(d, exist_ok=True)
    return d, os.path.join(d, "students_zh.json")


def baseline_dir():
    """重构前的插件目录：先看 .t1_backup，没有再从不联网的硬存档里解一份缓存。"""
    direct = os.path.join(WS, ".t1_backup", PLUGIN_NAME)
    if os.path.isdir(direct):
        return direct
    if os.path.isdir(BASELINE_DIR):
        return BASELINE_DIR
    if not os.path.exists(BASELINE_ZIP):
        return None
    import zipfile
    prefix = "pre-t1/%s/" % PLUGIN_NAME
    with zipfile.ZipFile(BASELINE_ZIP) as zf:
        for info in zf.infolist():
            if info.is_dir() or not info.filename.startswith(prefix):
                continue
            target = os.path.join(BASELINE_DIR, info.filename[len(prefix):])
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
    return BASELINE_DIR if os.path.isdir(BASELINE_DIR) else None


def new_instance(main_module, data_dir, students_path=None, config=None, context=None):
    """建一个插件实例。students_path 只有旧实现（按文件路径工作）才需要传。"""
    ctx = context
    if config is not None:
        plugin = main_module.BAWikiPlugin(ctx, config=config)
    else:
        plugin = main_module.BAWikiPlugin(ctx)
    plugin.data_dir = str(data_dir)
    if students_path is not None:
        plugin.data_path = str(students_path)
    return plugin


def ensure_ready(instance):
    """同步一次 SchaleDB 数据（首次下载；之后由 schaledb 自己判断是否探测）。"""
    importlib.import_module("data.plugins.%s.sources.schaledb" % PLUGIN_NAME).students(
        instance.data_dir)


class FakeEvent:
    def __init__(
        self,
        message,
        umo="umo-test",
        *,
        is_group=False,
        is_at_or_wake_command=False,
        is_admin=False,
        raw_message_str=None,
    ):
        self.message_str = message
        self.unified_msg_origin = umo
        self._is_group = bool(is_group)
        self._is_admin = bool(is_admin)
        self.is_at_or_wake_command = bool(is_at_or_wake_command)
        self.message_obj = types.SimpleNamespace(
            message_str=message if raw_message_str is None else raw_message_str
        )
        self._stopped = False
        self.results = []
        self.images = []       # image_result() 产出的图片（URL 或本地路径）
        self.sent = []         # event.send(MessageChain) 直接发出的组件

    def is_private_chat(self):
        return not self._is_group

    def get_group_id(self):
        return "group-test" if self._is_group else ""

    def is_admin(self):
        return self._is_admin

    def stop_event(self):
        self._stopped = True

    def is_stopped(self):
        return self._stopped

    def plain_result(self, text):
        self.results.append(text)
        return text

    def image_result(self, url_or_path):
        self.images.append(url_or_path)
        return url_or_path

    def make_result(self):
        return _FakeResult()

    async def send(self, chain):
        items = getattr(chain, "chain", None) or list(chain or [])
        self.sent.extend(items)


class _FakeResult:
    """够用的 MessageEventResult：收集组件，最后交给 FakeEvent.send。"""

    def __init__(self):
        self.chain = []

    def message(self, text):
        self.chain.append(("plain", text))
        return self

    def url_image(self, url):
        self.chain.append(("image_url", url))
        return self

    def file_image(self, path):
        self.chain.append(("image_file", path))
        return self


async def run_ba_event(plugin, message, umo="umo-test", *, is_admin=False):
    ev = FakeEvent(message, umo, is_admin=is_admin)
    async for _ in plugin.ba_cmd(ev):
        pass
    return ev


async def run_ba(plugin, message, umo="umo-test", *, is_admin=False):
    ev = await run_ba_event(plugin, message, umo, is_admin=is_admin)
    return ev.results


async def run_fuzzy(
    plugin,
    message,
    umo="umo-test",
    *,
    is_group=False,
    wake=False,
    is_admin=False,
    raw_message_str=None,
):
    ev = FakeEvent(
        message,
        umo,
        is_group=is_group,
        is_at_or_wake_command=wake,
        is_admin=is_admin,
        raw_message_str=raw_message_str,
    )
    async for _ in plugin.fuzzy_listener(ev):
        pass
    return ev


async def dispatch_astrbot_event(
    plugin,
    raw_input,
    umo="umo-test",
    *,
    is_group=False,
    is_admin=False,
    wake=None,
    disabled_subcommands=None,
):
    """复刻 AstrBot 4.29.4 WakingCheckStage + CommandGroupFilter + Priority 调度链路。

    - 若消息以 `/` 开头，剥离 `/` 写入 event.message_str，保留 raw_input 到 message_obj.message_str，
      并置 is_at_or_wake_command=True；
    - CommandGroupFilter("ba")：
      * 仅发 `/ba`（无参）-> 模拟 AstrBot 自动回指令树并 stop_event；
      * 命中未禁用的 @ba_group.command 子指令（priority=0）：先验 permission_type（非管理员拒绝并 stop_event），
        通过则执行子指令；
      * 被管理员在 WebUI 禁用的子指令跳过不执行；
    - 未被截断（not event.is_stopped()）时，按优先级（priority=-10）进入 fuzzy_listener。
    """
    disabled = {s.lower() for s in (disabled_subcommands or ())}
    raw = (raw_input or "").strip()
    has_slash = raw.startswith("/")
    stripped = raw[1:].strip() if has_slash else raw
    is_wake = bool(has_slash or (not is_group) if wake is None else wake)

    ev = FakeEvent(
        stripped,
        umo,
        is_group=is_group,
        is_at_or_wake_command=is_wake,
        is_admin=is_admin,
        raw_message_str=raw,
    )

    # 1) priority=0: CommandGroupFilter("ba") + 单层子指令匹配
    grp = COMMAND_GROUPS.get("ba")
    if grp is not None and is_wake:
        toks = stripped.split()
        if toks and toks[0].lower() == "ba":
            if len(toks) == 1:
                tree = "\n".join(
                    f"  ba {m.command_name}: {m.desc}"
                    for m in grp.sub_commands
                    if m.extras_configs.get("sub_command")
                )
                ev.plain_result("参数不足。ba 指令组下有如下指令，请参考：\n" + tree)
                ev.stop_event()
                return ev
            sub_tok = toks[1].lower()
            matched = None
            for meta in grp.sub_commands:
                if not meta.extras_configs.get("sub_command"):
                    continue
                if meta.command_name.lower() in disabled:
                    continue
                keys = {meta.command_name.lower()} | {a.lower() for a in meta.aliases}
                if sub_tok in keys:
                    matched = meta
                    break
            if matched is not None:
                if matched.permission == "admin" and not ev.is_admin():
                    ev.plain_result("您没有权限执行该指令（仅限管理员）。")
                    ev.stop_event()
                    return ev
                bound_fn = getattr(plugin, matched.handler_name)
                async for _ in bound_fn(ev):
                    pass
                if ev.is_stopped():
                    return ev

    # 2) priority=-10: 事件监听（fuzzy_listener）
    if not ev.is_stopped():
        async for _ in plugin.fuzzy_listener(ev):
            pass
    return ev


async def call_web_api(context, method, path_suffix, *, body=None, query=None):
    """按路径后缀（如 'panel/overview' 或 '/astrbot_plugin_ba_wiki/panel/overview'）调用已注册 Web API。"""
    panel_api = plugin_module("panel_api")
    m = method.upper()
    full_path = (
        path_suffix
        if path_suffix.startswith("/")
        else f"/{PLUGIN_NAME}/{path_suffix.lstrip('/')}"
    )
    hit = next(
        (r for r in context.web_apis if r["path"] == full_path and m in r["methods"]),
        None,
    )
    if hit is None:
        raise KeyError(f"Web API route not registered: {m} {full_path}")
    with panel_api.request_context(body=body, query=query):
        res = hit["handler"]()
        if inspect.isawaitable(res):
            res = await res
    return res


async def call_tool(tool, message, **kwargs):
    return await tool.handler(event=FakeEvent(message), **kwargs)
