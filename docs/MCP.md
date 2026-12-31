---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: 5c462fda08d022c3bf06f0c7c13f492d_1f2b2e9c045611f292fc5254008d8a86
    ReservedCode1: 9Ybn/murr/oEGYUrlYMlzYvC9aX/iTLTqBkbVmIgTKm0Lwq6/7QdIxSk/9x/W484NhT0b7uLjNtSIP+G1l3kG+xjKiUaRKKn7ng0z+3KG+oL+RF6FRLMqCgaiQvO7pmZi0pPWjZQ44zqHl2OAwo1kQGV4xfgTQVJtDq7dyb5H5WMgDCIREfFNys4BZo=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: 5c462fda08d022c3bf06f0c7c13f492d_1f2b2e9c045611f292fc5254008d8a86
    ReservedCode2: 9Ybn/murr/oEGYUrlYMlzYvC9aX/iTLTqBkbVmIgTKm0Lwq6/7QdIxSk/9x/W484NhT0b7uLjNtSIP+G1l3kG+xjKiUaRKKn7ng0z+3KG+oL+RF6FRLMqCgaiQvO7pmZi0pPWjZQ44zqHl2OAwo1kQGV4xfgTQVJtDq7dyb5H5WMgDCIREfFNys4BZo=
---

# MCP 接入说明（0.8.0 合并版）

一句话：**一个 URL、一把 Key**。两个端点共用同一套凭据、同一份协议实现，只是暴露的工具组不同。

- 购物记录工具组 → `/api/mcp`
- 水电费账单工具组 → `/utility/api/mcp`
- 两边的 Key 是**同一把**（`shoppinglog.mcp_apikeys`），任一 Tab 新增/吊销即时对两边生效。

协议实现只有一份：`shared/mcp_core.py`（0.8.0 把原来 707 行 + 157 行两份 JSON-RPC 骨架合并）。
两个服务的 `mcp_server.py` / `mcp_tools.py` 现在只保留**工具注册表**。

---

## 1. 端点

| 端点（单入口 8088） | 直连端口 | 工具组 | 鉴权 |
|---|---|---|---|
| `POST /api/mcp` | `http://127.0.0.1:8787/api/mcp` | 购物组（11 个） | `Authorization: Bearer <apikey>`，**只认长期 apikey**（登录 token 会 401） |
| `POST /utility/api/mcp` | `http://127.0.0.1:8099/api/mcp` | 账单组（10 个） | 同上；此外浏览器同域 Cookie 也放行（水电费网关的常规登录态） |

对外只暴露一个端口时，客户端只需要配一个基址：

```
https://<你的域名>/api/mcp            # 购物记录
https://<你的域名>/utility/api/mcp    # 水电费
```

> **不要给 MCP 另开端口。** nginx 必须把 `Authorization` 透传给后端
> （`proxy_set_header Authorization $http_authorization`），否则 Bearer 到不了后端，
> 客户端只会拿到 401 JSON。

---

## 2. 获取 Key（一把就够）

网页端：登录 → 顶栏「设置」→ API Key → 新建，**本人可见完整明文**（可复制）。
脚本端：

```bash
# 需要已登录会话（Cookie）
curl -s -b cookie.txt -H 'Content-Type: application/json' \
     -d '{"name":"marvis-mcp"}' http://127.0.0.1:8787/api/apikeys
```

- 格式：UUID4 带连字符，例如 `5f0c3a0e-1d2b-4c8a-9f77-2b1c9e5a4d10`。
- 存储：`shoppinglog.mcp_apikeys`（`user_id` / `name` / `api_key` / `is_active` / `created_at` / `last_used`）；
  老库没有该表时回落 `users.apikey`。
- 吊销：`POST /api/apikeys/delete`。主站吊销后会回环 `POST /api/internal/purge-apikey-cache`
  通知水电费侧清掉 60s 正向缓存 —— 这是唯一的一致性链路，**不要删**。
- 水电费侧本地 `mcp_apikeys` / `api_tokens(scope='api')` 只留档，**不参与鉴权**。

---

## 3. 客户端配置

stdio 与 HTTP 两种接法都支持。HTTP 只需换 base URL，其余一致。

### HTTP（推荐，一个客户端可挂两个端点）

```json
{
  "mcpServers": {
    "dailylog-shop": {
      "type": "http",
      "url": "https://<你的域名>/api/mcp",
      "headers": { "Authorization": "Bearer <apikey>" }
    },
    "dailylog-util": {
      "type": "http",
      "url": "https://<你的域名>/utility/api/mcp",
      "headers": { "Authorization": "Bearer <apikey>" }
    }
  }
}
```

> 两个条目的 `Authorization` 填**同一个值**。这正是 0.8.0 的目标：
> 一套凭据来源，不必再为水电费单独申请一把 Key。

### stdio（本地进程直连数据库，不经过 HTTP）

```json
{
  "mcpServers": {
    "utilitylog-stdio": {
      "command": "<PYTHON>",
      "args": ["<REPO>/utility/scripts/mcp_server.py"],
      "env": { "UL_APP_DIR": "<UTILITY_RUN_DIR>", "UL_BACKEND": "mysql" }
    }
  }
}
```

---

## 4. 工具清单

### 4.1 购物组 —— `/api/mcp`（11 个）

| 工具 | 说明 |
|---|---|
| `whoami` | 当前 Key 对应的用户 |
| `list_items` | 列表/检索（含 `grade` 健康等级过滤） |
| `get_item` | 单条详情 |
| `add_item` | 新增记录（自动算健康分、重建站点数据） |
| `update_item` | 修改记录 |
| `delete_item` | 删除记录（回收站语义，与网页一致） |
| `delete_purchase` | 删除某次购买记录 |
| `upload_images` | 传图归档 |
| `public_feed` | 公开广场数据 |
| `sync_site` | 手动重建 `site/data.js`（补救用） |
| `stats` | 统计 |

### 4.2 账单组 —— `/utility/api/mcp`（10 个）

| 工具 | 说明 |
|---|---|
| `add_bill` | 新增账单 |
| `list_bills` | 账单列表 |
| `update_bill` | 修改账单 |
| `delete_bill` | 删除账单 |
| `list_families` | 家庭列表 |
| `add_family` | 新建家庭 |
| `share_family` / `unshare_family` | 共享/取消共享家庭 |
| `list_members` | 家庭成员 |
| `get_summary` | 汇总统计 |

两组工具名不重叠（`scripts/test_mcp_protocol.py` 有断言），因此同一个客户端同时挂两个端点也不会歧义。

---

## 5. 协议细节

- JSON-RPC 2.0；`initialize` 缺省协议版本 `2024-11-05`。
- 方法：`initialize` / `ping` / `tools/list` / `tools/call`。
- 通知（无 `id`）：
  - 购物侧：只有 `notifications/initialized` 不回包；其它无 `id` 请求照常回包。
  - 账单侧：任何没有 `id` 的消息都视为通知，不回包。
- 批量：请求体为数组时逐条处理、按序返回（两侧一致）。
- `tools/list` 结果里 `inputSchema` 即各工具参数定义。
- **SSE 默认关闭**：0.7.2 及以前一律 `application/json`，为不改变既有客户端行为，
  只有显式设置 `MCP_SSE=1` 且客户端 `Accept` 含 `text/event-stream` 时才走 SSE
  （`Cache-Control: no-store`）。

### 错误码

| 场景 | 购物侧 | 账单侧 |
|---|---|---|
| 请求体非 JSON | `-32700 请求体不是合法 JSON` | `-32700 解析失败: …` |
| 未知方法 | `-32601` + `不支持的方法: <method>` | `-32601` + `未知方法: <method>` |
| 未知工具 | `-32602` + `未知工具: <name>` | `-32601` + `未知工具: <name>` |
| 工具内部异常 | `text_result("<ExcType>: <msg>", isError=True)` | 固定拒绝文案（`SystemExit` 也算「操作被拒绝」，不是崩溃） |

> 上表的**差异是 0.7.2 的既有行为，0.8.0 原样保留**（避免老客户端依赖的码值/文案突变），
> 已由 `scripts/test_mcp_protocol.py` 锁定；只有统一后需要一致的地方才收敛。

HTTP 层：

- 无效 Key → `401 {"ok": false, "error": "...", "error_code": "invalid_apikey"}`
- 缺 Key → `401 {"ok": false, "error": "MCP 需要 Authorization: Bearer <apikey>", "error_code": "missing_apikey"}`
- 通知类消息 → `202`，无 body

---

## 6. 冒烟自检

```bash
KEY=<你的 apikey>
# 购物组：初始化 + 工具数
curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  http://127.0.0.1:8787/api/mcp
curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  http://127.0.0.1:8787/api/mcp | python3 -c 'import json,sys;print(len(json.load(sys.stdin)["result"]["tools"]))'

# 账单组：同一把 Key
curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' \
  http://127.0.0.1:8099/api/mcp

# 无效 Key 必须是 401（不能被登录页 302 吞掉）
curl -s -o /dev/null -w '%{http_code}\n' -H 'Authorization: Bearer bad' -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize"}' http://127.0.0.1:8787/api/mcp
```

日常复核一条命令：

```bash
bash scripts/status.sh          # 含四端点 MCP 冒烟（无 Key 时验 401）
```

## 7. 排障

| 现象 | 原因 |
|---|---|
| 401 `missing_apikey` | 没带 `Authorization`，或 nginx 没透传该头 |
| 401 `invalid_apikey` | Key 被吊销 / 不是长期 apikey（登录 token 不能用于 `/api/mcp`） |
| 302 跳登录页 | 请求打到了页面路由（`GET` 而非 `POST`，或路径写错） |
| 405 | 用 `GET` 打了 MCP 端点（MCP 只接受 `POST`） |
| 工具报「未知工具」 | 端点挂错了：购物工具在 `/api/mcp`，账单工具在 `/utility/api/mcp` |
*（内容由AI生成，仅供参考）*
