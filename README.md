# xenon-wiki-mcp

让 Kimi Code（以及任何 MCP 客户端）能够搜索和阅读 XENON 合作组 wiki
（https://xe1t-wiki.lngs.infn.it）的本地工具。

## 为什么不用 wiki 自带搜索

DokuWiki 自带搜索只按页面名/简单关键词匹配，没有相关度排序，
对分析类查询（如 "SR2 WIMP ROI cut"）效果很差。本工具把**全站
24,778 个页面**的 wikitext 抓取到本地，用 SQLite FTS5 建全文索引：

- BM25 相关度排序，标题/namespace 加权
- 多关键词 AND（无结果自动放宽为 OR）、英文双引号短语
- 返回匹配片段（snippet）和页面链接

## 组成

| 文件 | 作用 |
| --- | --- |
| `wiki_client.py` | DokuWiki 登录会话、页面树遍历（并行）、raw wikitext 抓取 |
| `build_index.py` | 全站抓取并构建 FTS5 索引（`wiki_index.db`） |
| `mcp_server.py` | MCP stdio 服务器（纯标准库，系统 python3.6 即可运行） |
| `~/.config/xenon-wiki/credentials` | wiki 用户名密码（chmod 600，勿入 git） |
| `~/.kimi-code/mcp.json` | 已注册 `xenon-wiki` 服务器，对所有仓库生效 |

## MCP 工具（在 Kimi Code 里直接用自然语言触发即可）

- `wiki_search` — 全文搜索（首选入口）
- `wiki_get_page` — 读某页完整 wikitext（本地缓存）
- `wiki_list_pages` — 按 namespace 前缀浏览
- `wiki_live_fetch` — 实时抓最新版（绕过缓存，输出含该版本 md5）
- `wiki_refresh_index` — 后台重建索引
- `wiki_index_status` — 索引状态 / 重建进度
- `wiki_save_page` — 整页保存（仅白名单）。保存前**强制实时抓取该页线上最新版**：
  md5 与 `base_md5` 不符（说明网页上被人改过）则拒绝并返回最新内容；符合则备份
  线上版到 `~/xenon-wiki-mcp/backups/` 再保存，保存后 export_raw 读回逐字校验。
  流程：先 `wiki_live_fetch` 拿最新内容和 md5 → 在其基础上改 → 带 `base_md5` 保存。
- `wiki_patch_page` — 小改动专用：强制实时抓取线上最新版，在最新文本上做精确
  字符串替换（次数不符即拒绝），再走同一套备份/保存/读回校验。
- 写操作只拉取/修改目标页面本身，不碰全局索引；本地索引缓存不会自动同步，
  需要时用 `wiki_refresh_index` 重建。

## 手动维护

```bash
# 重建/刷新索引（约 25-30 分钟，后台跑）
cd ~/xenon-wiki-mcp
nohup python3 build_index.py > build_index.log 2>&1 &

# 查看进度
cat index_state.json
```

## 在新服务器上部署

无任何第三方依赖（纯 Python 标准库，python3.6+ 即可），部署只需四步：

```bash
# 1. 克隆代码
git clone <repo-url> ~/xenon-wiki-mcp

# 2. 配置 wiki 凭据（每个服务器各自维护，不入 git）
mkdir -p ~/.config/xenon-wiki
cat > ~/.config/xenon-wiki/credentials <<'EOF'
[wiki]
user = <wiki用户名>
password = <wiki密码>
EOF
chmod 600 ~/.config/xenon-wiki/credentials

# 3. 首次构建全文索引（约 30-40 分钟，瓶颈是 wiki 服务器网络）
cd ~/xenon-wiki-mcp
nohup python3 build_index.py > build_index.log 2>&1 &

# 4. 在 Kimi Code 注册 MCP 服务器
cat > ~/.kimi-code/mcp.json <<EOF
{
  "mcpServers": {
    "xenon-wiki": {
      "command": "/usr/bin/python3",
      "args": ["$HOME/xenon-wiki-mcp/mcp_server.py"],
      "cwd": "$HOME/xenon-wiki-mcp"
    }
  }
}
EOF
```

然后在 `~/.kimi-code/config.toml` 中加一条免确认权限规则（可选）：

```toml
[[permission.rules]]
decision = "allow"
scope = "user"
pattern = "mcp__xenon-wiki__*"
```

重启 Kimi Code 后 `wiki_search` 等工具即可用。注意：

- `wiki_index.db`（约 2.3 GB）**不入库**，每台服务器本地构建；索引是快照，
  定期用 `weekly_refresh.sh`（可挂 crontab）或 `wiki_refresh_index` 工具刷新。
- 新服务器必须能访问 `xe1t-wiki.lngs.infn.it`，且凭据对该服务器有效。
- 仓库请设为 **private**：代码虽不含 wiki 内容和凭据，但属合作组内部工具。

## 资源约束（登录节点）

- 磁盘：当前索引 1.19 GB（24,778 页），上限 2 GB（告警阈值 1.8 GB）；
  只存 wikitext，不存图片/PDF
- 单页超过 1 MB 截断（只影响极个别巨型日志页）
- 抓取并发 8，遍历并发 4，内存远低于 4 GB
- 全量构建实测约 34 分钟（瓶颈是 wiki 服务器网络延迟，不是本机资源）

## 已知问题

- 5 个页面因 wiki 服务端返回 HTTP 500 无法索引（如 `xenon:xenon1t:static_runs_list`），
  属页面本身损坏，无法从客户端修复。
- 本机 CA bundle 缺 INFN 证书，客户端关闭了 SSL 校验（仅限访问该 wiki）。
- 索引是快照，wiki 更新后需 `wiki_refresh_index` 重新构建（全量重建）。
- 凭据改动后无需重启 MCP 服务器（每次连接重新读文件）。


## 写入 wiki 的硬性规则（2026-07 事故教训）

1. **只写白名单页面**：`xenon:xenonnt:analysis:wimp_sr2:ac_summary`、
   `xenon:xenonnt:analysis:wimp_sr2:high_s1_aft_events`、
   `xenon:xenonnt:analysis:sr2:rn220_ac`（2026-07-28 用户批准）、`changcai`，
   以及 namespace 前缀 `xenon:xenonnt:changcai:`；
   不删除/覆盖其他任何页面或媒体文件；媒体上传只用新文件名到 `changcai:`。
   （`wiki_save_page` / `wiki_patch_page` 在代码里强制该白名单，
   见 `EDIT_WHITELIST` + `EDIT_WHITELIST_PREFIX`。）
2. **wiki 文本里禁止裸 `((`**：DokuWiki 的脚注起始符，会吞掉直到下一个 `))` 的
   全部内容（曾导致 note 的 §1–§4 整段从渲染页消失）。用单括号或 […]。
   （两个写入工具默认拒绝含裸 `((` 的文本，可 `allow_footnote=true` 强制放行。）
   同理注意 **`//`**：它是斜体标记，即使写在 `''` 等宽体里也会被解析，会让其后的
   全部语法（表格、标题、figure 标签）失效（2026-07-28 rn220_ac §6 事故）。
   含 `//` 的字串（如 `run_mode://plugin.run_id`）用 `%%...%%` 包裹。
3. 推送流程：用 MCP 写入工具即可，它们**强制先拉取该页线上最新版**做冲突检测
   （防止覆盖网页上的手动修改），自动备份线上版到 `~/xenon-wiki-mcp/backups/`，
   保存后读回逐字校验。保存后仍需**人工确认渲染页面**（仅 readback 一致不够）。
4. 推送失败/截断恢复：用 backup 先恢复，再重试；revisions 里保留 restore 记录。
