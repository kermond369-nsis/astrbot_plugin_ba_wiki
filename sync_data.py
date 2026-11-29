#!/usr/bin/env python3
"""手动全量同步：SchaleDB 学生数据 + kivo 名字缓存。

一般不需要手动跑（插件加载后会自动预热），遇到这两种情况用它：
  - 新环境部署，不想等后台预热完成
  - 上游刚更新，想立刻拿到新角色/新名字

    docker exec astrbot python /AstrBot/data/plugins/astrbot_plugin_ba_wiki/sync_data.py

环境变量 BA_DATA_DIR 可指定数据目录（默认容器内的路径）。
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sources import kivo, schaledb  # noqa: E402

DATA_DIR = os.environ.get("BA_DATA_DIR", "/AstrBot/data/plugin_data/astrbot_plugin_ba_wiki")


def main() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    schaledb.configure(DATA_DIR)
    kivo.configure(DATA_DIR)

    students_file = os.path.join(DATA_DIR, schaledb.STUDENTS_FILE)

    # SchaleDB：删掉旧数据强制重新下载 students.min.json（七语言名称表会复用 zh 并重建）
    if os.path.exists(students_file):
        os.remove(students_file)
        print(f"已删除旧缓存: {students_file}")

    t0 = time.time()
    raw = schaledb.students(DATA_DIR)
    print(f"SchaleDB 就绪，角色数: {len(raw)}（耗时 {time.time() - t0:.1f}s）")
    print(f"七语言名称表: {os.path.join(DATA_DIR, schaledb.NAMES_FILE)}")

    try:
        eq = schaledb.equipment(DATA_DIR, force=True)
        print(f"SchaleDB 装备表就绪，条目数: {len(eq)}")
    except Exception as exc:  # noqa: BLE001
        print(f"SchaleDB 装备表同步失败（忽略）: {exc}")

    # kivo：无视 24h 缓存，强制重抓（page_size=100 + 温和并发）
    print("开始抓取 kivo 名字缓存（page_size=100 + 并发详情）...", flush=True)
    t1 = time.time()
    records = kivo.records(DATA_DIR, force=True)
    print(f"kivo 就绪，记录数: {len(records)}（耗时 {time.time() - t1:.1f}s）")
    print(f"kivo 缓存: {kivo.cache_path(DATA_DIR)}")


if __name__ == "__main__":
    main()
