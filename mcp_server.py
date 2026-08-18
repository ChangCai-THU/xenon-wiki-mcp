# -*- coding: utf-8 -*-
"""XENON wiki MCP 服务器（stdio, 纯标准库, 兼容 python3.6）。

通过 newline-delimited JSON-RPC 2.0 实现 MCP 协议的最小子集：
initialize / notifications / ping / tools/list / tools/call。

提供的工具:
  wiki_search         在本地 FTS5 全文索引中搜索（比 wiki 自带搜索强：
                      BM25 排序、标题加权、摘要片段、短语查询）
  wiki_get_page       从本地索引读取某个页面的完整 wikitext
  wiki_list_pages     按 namespace 前缀浏览页面列表
  wiki_live_fetch     绕过本地索引，实时从 wiki 抓取页面最新 wikitext
  wiki_refresh_index  后台重建本地索引（全站抓取，需几分钟）
  wiki_index_status   查看索引状态（页面数、构建时间、索引大小、刷新进度）
  wiki_save_page      整页保存（仅限白名单页面）。保存前强制实时抓取线上
                      最新版做冲突检测（base_md5）+ 备份，保存后读回校验并
                      同步本地索引，防止覆盖网页上的手动修改
  wiki_patch_page     小改动专用：先实时抓取线上最新版，再在最新文本上做
                      精确字符串替换后保存（同样的备份/校验/索引同步流程）
"""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

DB_PATH = os.path.join(HERE, "wiki_index.db")
STATE_PATH = os.path.join(HERE, "index_state.json")
BUILD_SCRIPT = os.path.join(HERE, "build_index.py")
BUILD_LOG = os.path.join(HERE, "build_index.log")

# 可写页面白名单（硬性，与 AGENTS.md 一致；其余页面一律拒绝写入）
# rn220_ac 为用户 2026-07-27 明确要求修复渲染问题而加入
EDIT_WHITELIST = {
    "xenon:xenonnt:analysis:wimp_sr2:ac_summary",
    "xenon:xenonnt:analysis:wimp_sr2:high_s1_aft_events",
    "xenon:xenonnt:analysis:sr2:rn220_ac",
    "xenon:xenonnt:analysis:wimp:ac_model_sr2",
    "xenon:xenonnt:analysis:wimp_sr2:ac_sideband_unblinding",
    "changcai",
}
# 可写命名空间前缀（user-approved 2026-07-28：整个 xenon:xenonnt:changcai:*** 子树）
EDIT_WHITELIST_PREFIX = (
    "xenon:xenonnt:changcai:",
)
# 写入前的线上版本备份目录
BACKUP_DIR = os.path.join(HERE, "backups")
# 冲突/失败时返回给调用方的线上文本最大长度
MAX_RETURN_CHARS = 40000

SERVER_NAME = "xenon-wiki"
SERVER_VERSION = "0.1.0"

TOOLS = [
    {
        "name": "wiki_search",
        "description": (
            "在 XENON wiki 的本地全文索引中搜索页面。支持多关键词（默认 AND，"
            "无结果时自动降级为 OR）和英文双引号短语。返回按相关度排序的页面 "
            "id、标题、URL 和匹配片段。"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词或短语"},
                "limit": {"type": "integer", "default": 10,
                          "description": "返回结果条数上限 (1-50)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "wiki_get_page",
        "description": "读取 wiki 页面的完整 wikitext（来自本地索引缓存）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page_id": {"type": "string",
                            "description": "页面 id，如 xenon:xenon1t 或 sr2_wimp"}
            },
            "required": ["page_id"],
        },
    },
    {
        "name": "wiki_list_pages",
        "description": "按 namespace 前缀浏览 wiki 页面列表（来自本地索引）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prefix": {"type": "string", "default": "",
                           "description": "namespace 前缀，如 'xenon:' 或 'sr2'"},
                "limit": {"type": "integer", "default": 50},
            },
        },
    },
    {
        "name": "wiki_live_fetch",
        "description": (
            "实时从 wiki 抓取页面的最新 wikitext（不走本地索引，"
            "适合索引未更新或确认页面现状时使用）。"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "page_id": {"type": "string"}
            },
            "required": ["page_id"],
        },
    },
    {
        "name": "wiki_refresh_index",
        "description": (
            "后台重建本地全文索引（全站抓取，需要几分钟到十几分钟）。"
            "立即返回；用 wiki_index_status 查看进度。"),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "wiki_index_status",
        "description": "查看本地索引状态：页面数、构建时间、索引大小、刷新进度。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "wiki_save_page",
        "description": (
            "整页保存 wiki 页面（仅限白名单: xenon:xenonnt:analysis:wimp_sr2:"
            "ac_summary、xenon:xenonnt:analysis:wimp_sr2:high_s1_aft_events、"
            "changcai）。保存前强制实时抓取线上最新版本（不走本地缓存）："
            "若其 md5 与 base_md5 不一致，说明页面在你准备修改期间被人从网页"
            "改过，拒绝保存并返回线上最新内容，请在其基础上重新修改。一致则"
            "先备份线上版本再保存，保存后读回逐字校验并同步本地索引。"
            "正确流程：先 wiki_live_fetch 拿到最新内容和它的 md5，在此基础上"
            "改好全文，再用该 md5 作为 base_md5 调用本工具。"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "page_id": {"type": "string"},
                "text": {"type": "string",
                         "description": "完整的新页面 wikitext"},
                "summary": {"type": "string",
                            "description": "编辑摘要（写入 wiki 修订历史）"},
                "base_md5": {"type": "string",
                             "description": "你修改所依据版本的 md5"
                             "（取自 wiki_live_fetch 的输出）"},
                "allow_footnote": {"type": "boolean", "default": False,
                                   "description": "文本含裸 (( 时强制放行"
                                   "（默认拒绝，防止 DokuWiki 脚注吞文）"},
            },
            "required": ["page_id", "text", "summary", "base_md5"],
        },
    },
    {
        "name": "wiki_patch_page",
        "description": (
            "在 wiki 页面上做一次精确字符串替换（仅限白名单页面，适合小改动）。"
            "强制先实时抓取线上最新版本，在最新文本上把 old_string 替换为 "
            "new_string（要求恰好出现 expected_count 次，否则拒绝并返回线上"
            "内容现状），然后走与 wiki_save_page 相同的备份/保存/读回校验/"
            "索引同步流程。网页上的手动修改不会被缓存覆盖。"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "page_id": {"type": "string"},
                "old_string": {"type": "string",
                               "description": "要被替换的原文（需在最新文本中"
                               "恰好出现 expected_count 次）"},
                "new_string": {"type": "string",
                               "description": "替换后的文本"},
                "summary": {"type": "string",
                            "description": "编辑摘要（写入 wiki 修订历史）"},
                "expected_count": {"type": "integer", "default": 1,
                                   "description": "old_string 期望出现次数"},
                "allow_footnote": {"type": "boolean", "default": False,
                                   "description": "new_string 含裸 (( 时强制"
                                   "放行（默认拒绝）"},
            },
            "required": ["page_id", "old_string", "new_string", "summary"],
        },
    },
]


# ---------------------------------------------------------------- 索引查询

def _db():
    if not os.path.exists(DB_PATH):
        raise RuntimeError(
            "本地索引不存在，请先运行 wiki_refresh_index 构建索引")
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA query_only=ON")
    return conn


def _fts_query(query):
    """把用户输入转成 FTS5 MATCH 表达式。返回 (and_expr, or_expr)。"""
    phrases = re.findall(r'"([^"]+)"', query)
    rest = re.sub(r'"[^"]+"', ' ', query)
    terms = re.findall(r"[\w.-]+", rest, re.UNICODE)
    parts = ['"%s"' % p.replace('"', '') for p in phrases]
    parts += ['"%s"' % t for t in terms]
    if not parts:
        raise ValueError("空的搜索词")
    return " AND ".join(parts), " OR ".join(parts)


def tool_search(args):
    query = (args.get("query") or "").strip()
    limit = max(1, min(int(args.get("limit") or 10), 50))
    if not query:
        raise ValueError("query 不能为空")
    and_expr, or_expr = _fts_query(query)
    conn = _db()
    try:
        sql = (
            "SELECT id, title,"
            " snippet(pages_fts, 3, '>>>', '<<<', ' … ', 24) AS snip,"
            " bm25(pages_fts, 0.0, 10.0, 3.0, 1.0) AS rank"
            " FROM pages_fts WHERE pages_fts MATCH ?"
            " ORDER BY rank LIMIT ?")
        rows = conn.execute(sql, (and_expr, limit)).fetchall()
        mode = "AND"
        if not rows and and_expr != or_expr:
            rows = conn.execute(sql, (or_expr, limit)).fetchall()
            mode = "OR（无 AND 结果，已放宽）"
    finally:
        conn.close()
    if not rows:
        return "没有找到匹配页面（查询: %s）" % query
    out = ["查询: %s   模式: %s   命中: %d 条\n" % (query, mode, len(rows))]
    from wiki_client import page_url
    for pid, title, snip, rank in rows:
        out.append("• %s\n  标题: %s\n  链接: %s\n  片段: %s\n"
                   % (pid, title, page_url(pid),
                      re.sub(r"\s+", " ", snip).strip()))
    return "\n".join(out)


def tool_get_page(args):
    pid = (args.get("page_id") or "").strip()
    if not pid:
        raise ValueError("page_id 不能为空")
    conn = _db()
    try:
        row = conn.execute(
            "SELECT id, title, content FROM pages_fts WHERE id = ?",
            (pid,)).fetchone()
        if row is None:
            like = conn.execute(
                "SELECT id FROM pages_fts WHERE id LIKE ? LIMIT 10",
                ("%" + pid + "%",)).fetchall()
            hint = ("\n你是不是想找: " + ", ".join(r[0] for r in like)) if like else ""
            return "本地索引中没有页面 '%s'。%s" % (pid, hint)
    finally:
        conn.close()
    from wiki_client import page_url
    return ("# %s\n页面 id: %s\n链接: %s\nmd5（缓存版本）: %s\n"
            "注意: 这是本地索引缓存，可能落后于线上；准备修改页面前请用 "
            "wiki_live_fetch 获取最新内容和 base_md5。\n\n%s") % (
        row[1], row[0], page_url(row[0]), _md5(row[2]), row[2])


def tool_list_pages(args):
    prefix = (args.get("prefix") or "").strip()
    limit = max(1, min(int(args.get("limit") or 50), 500))
    conn = _db()
    try:
        if prefix:
            rows = conn.execute(
                "SELECT id, title FROM pages_fts WHERE id LIKE ?"
                " ORDER BY id LIMIT ?",
                (prefix.replace("*", "%") + "%", limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, title FROM pages_fts ORDER BY id LIMIT ?",
                (limit,)).fetchall()
        total = conn.execute("SELECT count(*) FROM pages_fts").fetchone()[0]
    finally:
        conn.close()
    out = ["索引共 %d 页，显示 %d 条（前缀: '%s'）:\n" % (total, len(rows), prefix)]
    out += ["%s  —  %s" % (pid, title) for pid, title in rows]
    return "\n".join(out)


def tool_live_fetch(args):
    pid = (args.get("page_id") or "").strip()
    if not pid:
        raise ValueError("page_id 不能为空")
    from wiki_client import WikiClient, page_url
    text = WikiClient().fetch_raw(pid)
    md5 = _md5(text)
    if len(text) > 60000:
        text = text[:60000] + "\n\n[... 过长，已截断，完整内容请访问 wiki ...]"
    return "# %s\n链接: %s\nmd5: %s\n\n%s" % (pid, page_url(pid), md5, text)


def tool_refresh_index(args):
    state = _read_state()
    if state.get("status") in ("crawling", "fetching"):
        return "索引正在构建中（状态: %s），请稍后用 wiki_index_status 查看进度。" % \
            state.get("status")
    log = open(BUILD_LOG, "ab")
    subprocess.Popen(
        [sys.executable, BUILD_SCRIPT],
        stdout=log, stderr=subprocess.STDOUT,
        cwd=HERE, start_new_session=True)
    return ("已在后台开始重建索引（日志: %s）。全站抓取需要几分钟到十几分钟，"
            "用 wiki_index_status 查看进度。" % BUILD_LOG)


def _read_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def tool_index_status(args):
    state = _read_state()
    lines = []
    if state:
        def ts(t):
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "-"
        lines.append("索引构建状态: %s" % state.get("status", "未知"))
        lines.append("  开始: %s  完成: %s" % (ts(state.get("started_at")),
                                              ts(state.get("finished_at"))))
        if state.get("status") in ("crawling", "fetching"):
            lines.append("  进度: 已发现 %s 页, 已抓取 %s, 失败 %s"
                         % (state.get("pages_found", "?"),
                            state.get("fetched", "?"), state.get("errors", "?")))
        if state.get("db_size_bytes"):
            lines.append("  索引大小: %.1f MB" % (state["db_size_bytes"] / 1e6))
    else:
        lines.append("尚未构建过索引（没有状态文件）。")
    if os.path.exists(DB_PATH):
        conn = _db()
        try:
            n = conn.execute("SELECT count(*) FROM pages_fts").fetchone()[0]
            built = conn.execute(
                "SELECT value FROM meta WHERE key='built_at'").fetchone()
        finally:
            conn.close()
        lines.append("当前索引: %d 个页面, 构建于 %s, 文件 %.1f MB"
                     % (n, time.strftime("%Y-%m-%d %H:%M:%S",
                                         time.localtime(float(built[0])))
                        if built else "?", os.path.getsize(DB_PATH) / 1e6))
    else:
        lines.append("当前没有可用索引，请先运行 wiki_refresh_index。")
    return "\n".join(lines)


# ---------------------------------------------------------------- 写入流程

def _md5(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _check_writable(pid):
    if pid in EDIT_WHITELIST:
        return
    if any(pid.startswith(p) for p in EDIT_WHITELIST_PREFIX):
        return
    raise ValueError(
        "拒绝写入白名单之外的页面: %s（允许: %s, 前缀: %s）"
        % (pid, ", ".join(sorted(EDIT_WHITELIST)),
           ", ".join(EDIT_WHITELIST_PREFIX)))


def _check_footnote(text, allow):
    """裸 (( 是 DokuWiki 脚注起始符，会吞掉直到下一个 )) 的全部内容
    （2026-07 事故：note 的 §1-§4 整段从渲染页消失）。默认拒绝。"""
    if allow:
        return
    if re.search(r"\(\(", text):
        raise ValueError(
            "文本包含裸 ((（DokuWiki 脚注起始符，会吞掉直到下一个 )) 的"
            "全部内容）。请改用单括号或 [...]；确认无误可传 "
            "allow_footnote=true 强制放行。")


def _backup_page(pid, live_text):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    fn = os.path.join(BACKUP_DIR, "%s_%s.txt" % (pid.replace(":", "_"), ts))
    with open(fn, "w") as f:
        f.write(live_text)
    return fn


def _truncate(text):
    if len(text) > MAX_RETURN_CHARS:
        return text[:MAX_RETURN_CHARS] + \
            "\n\n[... 过长，已截断，完整内容请用 wiki_live_fetch 获取 ...]"
    return text


def _save_verified(client, pid, new_text, summary, backup_path, extra_lines):
    """备份已做好的前提下执行保存 + 读回校验，返回报告文本。"""
    from wiki_client import page_url
    ok, back = client.save_page(pid, new_text, summary)
    if not ok:
        return (
            "保存后读回校验失败！wiki 上的内容可能与预期不符。\n"
            "- 页面: %s\n"
            "- 保存前的线上版本已备份: %s\n"
            "- 读回 %d 字符，预期 %d 字符\n"
            "请立即用 wiki_live_fetch 检查页面现状，必要时用备份恢复。"
            % (pid, backup_path, len(back), len(new_text)))
    lines = ["保存成功: %s" % pid,
             "- 链接: %s" % page_url(pid),
             "- 保存前线上版本备份: %s" % backup_path,
             "- 读回校验: 逐字一致",
             "- 新内容 md5: %s" % _md5(new_text)]
    lines += extra_lines
    lines.append("请再肉眼确认渲染页面（尤其是脚注/表格/图片），"
                 "raw 一致不代表渲染正常。")
    return "\n".join(lines)


def tool_save_page(args):
    pid = (args.get("page_id") or "").strip()
    text = args.get("text")
    summary = (args.get("summary") or "").strip()
    base_md5 = (args.get("base_md5") or "").strip().lower()
    _check_writable(pid)
    if not text:
        raise ValueError("text 不能为空（本工具不允许清空页面）")
    if not summary:
        raise ValueError("summary 不能为空（wiki 修订历史需要）")
    if not base_md5:
        raise ValueError(
            "必须提供 base_md5：先 wiki_live_fetch 获取线上最新内容及其 md5，"
            "在该版本基础上修改后再保存。这是防止覆盖网页手动修改的强制检查。")
    _check_footnote(text, args.get("allow_footnote"))

    from wiki_client import WikiClient
    client = WikiClient()
    # 强制实时抓取（不走本地缓存），保存前最后一次确认线上现状
    live = client.fetch_raw(pid)
    live_md5 = _md5(live)
    backup_path = _backup_page(pid, live)
    if live_md5 != base_md5:
        return (
            "拒绝保存：线上版本与你的修改底版不一致（base_md5 不匹配），"
            "页面在你准备修改期间被人从网页改动过。\n"
            "- 你的底版 md5: %s\n"
            "- 线上最新 md5: %s（%d 字符）\n"
            "- 线上版本已备份: %s\n"
            "请在以下线上最新内容的基础上重新修改，然后用新的 md5 作为 "
            "base_md5 再调用本工具：\n\n%s"
            % (base_md5, live_md5, len(live), backup_path, _truncate(live)))
    return _save_verified(
        client, pid, text, summary, backup_path,
        ["- 冲突检测: 通过（base_md5 与线上一致，%d 字符）" % len(live)])


def tool_patch_page(args):
    pid = (args.get("page_id") or "").strip()
    old = args.get("old_string")
    new = args.get("new_string")
    summary = (args.get("summary") or "").strip()
    expected = max(1, int(args.get("expected_count") or 1))
    _check_writable(pid)
    if not old:
        raise ValueError("old_string 不能为空")
    if new is None:
        raise ValueError("new_string 不能缺省（可以是空字符串表示删除）")
    if not summary:
        raise ValueError("summary 不能为空（wiki 修订历史需要）")
    _check_footnote(new, args.get("allow_footnote"))

    from wiki_client import WikiClient
    client = WikiClient()
    # 强制实时抓取（不走本地缓存），替换始终作用于线上最新版本
    live = client.fetch_raw(pid)
    count = live.count(old)
    if count != expected:
        pos = live.find(old)
        ctx = ""
        if pos >= 0:
            ctx = ("\n- old_string 首次出现处的上下文:\n...%s..."
                   % live[max(0, pos - 120):pos + len(old) + 120])
        return (
            "拒绝保存：old_string 在线上最新版本中出现 %d 次（期望 %d 次），"
            "网页上的内容可能已被手动修改，与你的认知不一致。\n"
            "- 线上最新版本: md5 %s，%d 字符%s\n"
            "请用 wiki_live_fetch 查看线上最新内容后重新构造替换。"
            % (count, expected, _md5(live), len(live), ctx))
    new_text = live.replace(old, new)
    backup_path = _backup_page(pid, live)
    return _save_verified(
        client, pid, new_text, summary, backup_path,
        ["- 替换: old_string 出现 %d 次，已全部替换（%d -> %d 字符）"
         % (count, len(live), len(new_text))])


TOOL_FUNCS = {
    "wiki_search": tool_search,
    "wiki_get_page": tool_get_page,
    "wiki_list_pages": tool_list_pages,
    "wiki_live_fetch": tool_live_fetch,
    "wiki_refresh_index": tool_refresh_index,
    "wiki_index_status": tool_index_status,
    "wiki_save_page": tool_save_page,
    "wiki_patch_page": tool_patch_page,
}


# ---------------------------------------------------------------- MCP 协议

def _result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, code, message):
    return {"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": code, "message": message}}


def handle(msg):
    method = msg.get("method")
    msg_id = msg.get("id")

    if msg_id is None:  # notification, 无需回复
        return None

    if method == "initialize":
        return _result(msg_id, {
            "protocolVersion": msg.get("params", {}).get(
                "protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": TOOLS})
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        func = TOOL_FUNCS.get(name)
        if func is None:
            return _error(msg_id, -32602, "未知工具: %s" % name)
        try:
            text = func(args)
            return _result(msg_id, {
                "content": [{"type": "text", "text": text}]})
        except Exception as e:  # noqa
            traceback.print_exc(file=sys.stderr)
            return _result(msg_id, {
                "content": [{"type": "text", "text": "工具执行出错: %s" % e}],
                "isError": True})
    return _error(msg_id, -32601, "不支持的方法: %s" % method)


def main():
    # stdout 只用于协议消息，日志走 stderr
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        resp = handle(msg)
        if resp is not None:
            out.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
