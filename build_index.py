# -*- coding: utf-8 -*-
"""构建/刷新 XENON wiki 的本地全文索引（SQLite FTS5）。

用法:
    python3 build_index.py [--workers 8] [--limit N]

索引文件: 本目录下 wiki_index.db
进度/状态: 本目录下 index_state.json （MCP 服务器用它汇报进度）
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from wiki_client import (  # noqa: E402
    crawl_page_tree_parallel, extract_title, thread_client)

DB_PATH = os.path.join(HERE, "wiki_index.db")
STATE_PATH = os.path.join(HERE, "index_state.json")

# 资源约束（登录节点）：索引总量上限 1.8 GB，单页内容上限 1 MB
MAX_PAGE_CHARS = 1000000
DB_SIZE_WARN_BYTES = 1800 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    id UNINDEXED, title, namespace, content);
"""


def write_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.rename(tmp, STATE_PATH)


def init_db(conn):
    conn.executescript(SCHEMA)
    conn.execute("PRAGMA journal_mode=WAL")


def rebuild(workers=8, limit=None):
    started = time.time()
    state = {"status": "crawling", "started_at": started, "pages_found": 0,
             "fetched": 0, "errors": 0}
    write_state(state)

    crawl_workers = min(workers, 4)
    pages = crawl_page_tree_parallel(
        workers=crawl_workers,
        progress=lambda ns, pg: write_state(dict(
            state, namespaces=ns, pages_found=pg)))
    if limit:
        pages = pages[:limit]
    state.update(status="fetching", pages_found=len(pages))
    write_state(state)
    print("共发现 %d 个页面，开始抓取…" % len(pages))

    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    conn.execute("BEGIN")
    conn.execute("DELETE FROM pages_fts")

    errors = []

    def fetch_one(pid):
        try:
            text = thread_client().fetch_raw(pid)
            # 存储约束：单页 wikitext 超过 1 MB 截断（登录节点磁盘限额 1 GB，
            # 正常页面都在几百 KB 以内，截断只影响极个别的巨型日志页）
            if len(text) > MAX_PAGE_CHARS:
                text = text[:MAX_PAGE_CHARS] + "\n\n[... 内容过长，已截断 ...]"
            return pid, text, None
        except Exception as e:  # noqa
            return pid, None, str(e)

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for pid, text, err in ex.map(fetch_one, pages):
            done += 1
            if err is not None:
                errors.append((pid, err))
            else:
                namespace = pid.rsplit(":", 1)[0] if ":" in pid else ""
                conn.execute(
                    "INSERT INTO pages_fts (id, title, namespace, content)"
                    " VALUES (?,?,?,?)",
                    (pid, extract_title(pid, text), namespace, text))
            if done % 50 == 0 or done == len(pages):
                conn.commit()
                conn.execute("BEGIN")
                state.update(fetched=done, errors=len(errors))
                write_state(state)
                if done % 500 == 0:
                    print("已抓取 %d/%d" % (done, len(pages)))
    conn.commit()

    conn.execute("INSERT OR REPLACE INTO meta VALUES ('built_at', ?)",
                 (str(time.time()),))
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('page_count', ?)",
                 (str(len(pages) - len(errors)),))
    conn.commit()
    conn.execute("PRAGMA optimize")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    db_size = os.path.getsize(DB_PATH)
    if db_size > DB_SIZE_WARN_BYTES:
        print("警告: 索引大小 %.0f MB 超过 800 MB 上限！" % (db_size / 1e6))

    state.update(status="done", fetched=len(pages), errors=len(errors),
                 finished_at=time.time(),
                 db_size_bytes=os.path.getsize(DB_PATH),
                 elapsed_s=round(time.time() - started, 1))
    write_state(state)
    print("完成: %d 页面, %d 失败, 用时 %.0f 秒"
          % (len(pages) - len(errors), len(errors), time.time() - started))
    if errors:
        print("失败页面示例:", [p for p, _ in errors[:10]])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=None,
                    help="只索引前 N 个页面（调试用）")
    args = ap.parse_args()
    rebuild(workers=args.workers, limit=args.limit)


if __name__ == "__main__":
    main()
