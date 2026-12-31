# 家庭水电气账单技能（utility-bill-recorder）

> 版本：0.8.x（DailyLog 单库三服务版模板）
> 本文件为开源发布版（脱敏模板）。部署时把 `{{PLACEHOLDER}}` 替换为实际配置；
> 本地私有信息（账单数据、截图、腾讯文档 ID、邮箱、地址、域名、凭据）一律不入版本库。

## 0. 架构前提

DailyLog 为**单库三服务**：一套用户体系 + 同一 MySQL 库，用表前缀隔离业务。

| 角色 | 进程 | 端口 | 表前缀 | 职责 |
|---|---|---|---|---|
| auth | `dailylog-auth` | 127.0.0.1:8786 | `user_*` | 注册/登录/会话/密码/API Key/系统设置 |
| shop | `dailylog-shop` | 127.0.0.1:8787 | `shop_*` | 购物记录、`/api/mcp` |
| util | `dailylog-util` | 127.0.0.1:8099 | `util_*` | 水电气账单、`/utility/` 页面、`/utility/api/mcp` |

链路：**截图/PDF → `dailylog-util` MCP `add_bill` 落库 → 站点动态 API 自动生效 → 腾讯文档表格覆盖写入 → 回复摘要**。

账单只落 `util_*` 表，禁止写 `user_*` / `shop_*`；对 `user_users` 只读 JOIN。

## 1. 固定路径（部署时替换）

- 源码仓：`{{REPO_ROOT}}`（水电费子系统在 `utility/` 子目录）
- 运行目录（APP_DIR）：`{{UTIL_APP_DIR}}`
- 数据库：MySQL `{{DB_HOST}}:{{DB_PORT}}`，库 `{{DB_NAME}}`，账号 `{{DB_USER}}`（配置见 `{{UTIL_APP_DIR}}/db_config.json`）
- 站点：`{{WEB_BASE_URL}}/utility/`（反向代理到 `127.0.0.1:{{UTIL_PORT}}`，剥前缀）
- 站点产物目录：`{{UTIL_APP_DIR}}/site`（`images` 软链指向运行目录 `images`）
- 截图目录：`{{UTIL_APP_DIR}}/images/YYYY-MM/`
- CLI：`{{REPO_ROOT}}/utility/scripts/utility.py`
- MCP 服务端（stdio 入口）：`{{REPO_ROOT}}/utility/scripts/mcp_server.py`，`serverInfo.name = dailylog-util`
- 遗留同步脚本：`{{REPO_ROOT}}/utility/scripts/sync_site.py`（仅导出静态 `data.js`；站点已改为动态 API 取数）
- 腾讯文档在线表格：file_id=`{{TENCENT_DOC_FILE_ID}}`，链接 `{{TENCENT_DOC_URL}}`，子表 `{{TENCENT_DOC_SUB_SHEET}}`，28 列
- 腾讯文档文件夹：电费 `{{TENCENT_DOC_FOLDER_ELEC}}`，水费 `{{TENCENT_DOC_FOLDER_WATER}}`，燃气 `{{TENCENT_DOC_FOLDER_GAS}}`
- Python 解释器：`{{PYTHON}}`

## 2. 环境变量

服务侧（supervisor `conf.d/dailylog-util.ini`）：

| 变量 | 值 |
|---|---|
| `DAILYLOG_UTIL_DIR` | `{{UTIL_APP_DIR}}` |
| `DAILYLOG_UTIL_BACKEND` | `mysql` |
| `DAILYLOG_UTIL_PORT` | `{{UTIL_PORT}}` |
| `DAILYLOG_UTIL_PREFIX` | `/utility` |
| `DAILYLOG_AUTH_BASE` | `http://127.0.0.1:{{AUTH_PORT}}` |
| `DAILYLOG_INTERNAL_TOKEN` | 回环内部互认令牌（与 shop/auth 同值，勿外泄） |

CLI 侧脚本只认兼容变量 `UL_APP_DIR` / `UL_BACKEND` / `UL_USER`，跑 CLI 必须显式给，否则会落到仓库根的 SQLite 副本：

```bash
cd {{REPO_ROOT}}/utility
UL_APP_DIR={{UTIL_APP_DIR}} UL_BACKEND=mysql UL_USER={{USER}} {{PYTHON}} \
  scripts/utility.py --user {{USER}} list --type water --month YYYY-MM
```

## 3. 数据模型（单库 + `util_` 前缀，按费种拆表）

- **家庭**：`util_families(id, name, user_id, created_at)`、`util_family_members(family_id, user_id, role, created_at)`；多家庭相互隔离，禁止跨家庭合并统计。
- **账单三表**（禁止回退单表宽表）：
  - `util_bills_water`：`id, family_id, bill_month, usage, usage_unit, prev_reading, cur_reading, water_unit_price, sewage_unit_price, water_fee, sewage_fee, base_amount, surcharge_amount, billing_mode, amount, bill_date, image, note, current_tier, tier_remaining, year_usage, tier_detail, created_at`
  - `util_bills_electric`：同结构 + 峰谷四示数（`peak_prev_reading/peak_cur_reading/valley_prev_reading/valley_cur_reading`）+ `peak_usage/peak_price/valley_usage/valley_price` + `unit_price`
  - `util_bills_gas`：`id, family_id, bill_month, usage, usage_unit, prev_reading, cur_reading, unit_price, base_amount, surcharge_amount, billing_mode, amount, bill_date, image, note, current_tier, tier_remaining, year_usage, tier_detail, created_at`
- **分档子表** `util_bill_tiers`：`id, bill_type, bill_id, tier_no, tier_name, usage, peak_usage, valley_usage, unit_price, peak_price, valley_price, surcharge_unit, surcharge_amount, amount, source`，唯一键 `(bill_type, bill_id, tier_no)`；`tier_detail` 存价目表，子表存本期实际分档，两者并存。
- **用户/凭据（只读）**：`user_users`、`user_mcp_apikeys`（全站一套 Key，购物与账单共用）。
- 类型 `water|electric|gas`；单位 水/气 `m³`、电 `kWh`。
- **同家庭同月份同类型唯一**：`add_bill` 为 upsert，覆盖不产生重复行。
- **按 id 修改/删除必须带 `type`**：三表自增空间独立，同 id 可能多表并存。

## 4. 金额不变式

- `amount = base_amount + surcharge_amount`
- `surcharge_amount = Σ util_bill_tiers.surcharge_amount`
- 无 tiers 且未填 base/surcharge 时回退分项口径：水 `amount = water_fee + sewage_fee`；电 `amount = peak_usage×peak_price + valley_usage×valley_price`；气 `amount = usage×unit_price`
- `billing_mode`：`flat` / `base` / `surcharge`
- 跨档必须传 `tiers`，加价写 `surcharge_unit` / `surcharge_amount`，禁止只写 note。

## 5. 录入入口

### 5.1 MCP（首选）

服务名 `dailylog-util`，工具：`add_bill` `update_bill` `delete_bill` `list_bills` `get_summary` `list_families` `add_family` `share_family` `unshare_family` `list_members`。

HTTP（Bearer = `user_mcp_apikeys` 长期 Key）：

```
http://127.0.0.1:{{UTIL_PORT}}/api/mcp     # 直连 util 进程
{{WEB_BASE_URL}}/utility/api/mcp            # 单入口反代
```

```json
{
  "mcpServers": {
    "dailylog-util": {
      "type": "http",
      "url": "{{WEB_BASE_URL}}/utility/api/mcp",
      "headers": {"Authorization": "Bearer {{API_KEY}}"}
    }
  }
}
```

stdio（直连库；`mcp_server.py` 内部仍读 `UL_*` 兼容变量）：

```json
{
  "mcpServers": {
    "dailylog-util": {
      "command": "{{PYTHON}}",
      "args": ["{{REPO_ROOT}}/utility/scripts/mcp_server.py"],
      "env": {"UL_APP_DIR": "{{UTIL_APP_DIR}}", "UL_BACKEND": "mysql", "UL_USER": "{{USER}}"}
    }
  }
}
```

MCP 只认长期 API Key（会话 token 不放行）；吊销后旧 Key 立即失效，util 侧 60s 正向缓存由主站回环清除。

### 5.2 CLI（备用）

参数与 MCP 工具一一对应，必须带 §2 环境变量：

```bash
utility.py --user {{USER}} add --family <家庭> --month YYYY-MM --type water \
  --usage 11 --amount 44.55 --prev-reading 90 --cur-reading 101 \
  --water-unit-price 2.25 --sewage-unit-price 2.00 --water-fee 24.75 --sewage-fee 19.80 \
  --current-tier 第一档 --tier-remaining 135 --year-usage 85 \
  --tier-detail '{"第一档":{"上限":220,"水费价":2.25,"污水价":2.00,"污水计费比例":0.9,"综合价":4.05}}' \
  --bill-date YYYY-MM-DD --image YYYY-MM/xxx.jpg --note "..."
```

## 6. 通用录入流程

1. 解析截图/PDF 字段（缺项不编造，note 注明）。
2. 确认家庭：明示→用明示；多家庭未明示→问用户；单家庭→直接用。
3. 保存截图：≤1280px、JPEG ≤80、≤300KB，HEIC 先转 JPEG，落 `images/YYYY-MM/YYYYMM-<费种>-<家庭>.jpg`。
4. MCP `add_bill` 写入对应 `util_*` 表（含分项/峰谷/档位；跨档传 `tiers`）。
5. 回读校验 `amount` 不变式、峰谷四示数、档位四件套。
6. 站点无需手工导出（动态 API），用 `curl -H "Authorization: Bearer {{API_KEY}}" {{WEB_BASE_URL}}/utility/data.js` 断言新记录存在。
7. 腾讯文档覆盖式写入（键=家庭+月份+类型，28 列）。
8. 回复摘要：家庭、月份、类型、用量、费用（总价+分项+加价）、档位、本档剩余、年累计、截图、站点、表格链接。

## 7. 水费

1. 截图 → `images/YYYY-MM/`。
2. 解析：账期月份、上下期读数、用量、`水费金额`、`污水费金额`、应缴、账单日期。
   - 上海居民阶梯水价（示例口径，按当地政策替换）：≤220 m³ 第一档（水费 2.25 + 污水 2.00×0.9 = 4.05 元/m³）；220~300 第二档；>300 第三档。
   - 污水费按用水量 90% 计收：`sewage_fee = usage × 0.9 × sewage_unit_price`。
   - 未印阶梯时按年累计推算并注明。
3. 入库：`water_unit_price` `sewage_unit_price` `water_fee` `sewage_fee` `prev_reading` `cur_reading` `current_tier` `tier_remaining` `year_usage` `tier_detail` 齐全；`amount = water_fee + sewage_fee`；无阶梯 `billing_mode=flat`。
4. **应缴与分项不一致**：`amount` 按分项合计入库，差额与成因（如“上次结余/本次结转”）写 note；用户要求按应缴落账时再改并标注调整项。

## 8. 电费

1. 截图 → `images/YYYY-MM/`；批量可用腾讯文档电费文件夹 `{{TENCENT_DOC_FOLDER_ELEC}}`（`YYYYMM 账单.pdf` 视为已处理）。
2. 解析：账期月份；峰谷四示数分别读取；峰电量=峰本期−峰上期，谷电量=谷本期−谷上期；单价双正则兜底；阶梯加价单独成项进 `surcharge_amount` 与 `tiers`；费用取“本月应付电费”，预存抵扣/实付写 note。
3. 阶梯电价（加价口径，示例）：第一档 峰 0.617 / 谷 0.307；第二档 +0.05；第三档 +0.30；年用量分界 3120 / 4800 kWh。
4. 入库：峰谷四列 + `peak_usage/peak_price/valley_usage/valley_price` + `unit_price` + `base_amount` + `surcharge_amount` + `billing_mode` + `tiers`。

## 9. 燃气费

1. 邮箱收燃气账单（发件方为当地燃气公司平台），browser agent 检索“燃气/账单”邮件，提取 PDF 链接。
2. `curl` 下载到 `{{UTIL_APP_DIR}}/temp_gas/gas_YYYY-MM.pdf`（200 校验），解析户名/地址/户号/上下期读数/用量/单价/金额/结算周期/年累计与阶梯剩余。
3. 上传腾讯文档燃气文件夹 `{{TENCENT_DOC_FOLDER_GAS}}`，命名必须含地址：`YYYYMM 账单-<地址>`。
4. 入库 `util_bills_gas`；档位示例：≤310 m³ 第一档 3.00、310~520 3.30、>520 4.20 元/m³；跨档写 `tiers`。
5. 防重复：以“YYYYMM 账单-地址.pdf”为已处理标记。

## 10. 腾讯文档同步（28 列，覆盖式）

表头：`0家庭 | 1月份 | 2类型 | 3上次读数 | 4本次读数 | 5用量 | 6单位 | 7综合单价 | 8峰上期 | 9峰本期 | 10谷上期 | 11谷本期 | 12峰电量 | 13峰单价 | 14谷电量 | 15谷单价 | 16污水单价 | 17当前档位 | 18本档剩余量 | 19年累计 | 20档位明细 | 21费用 | 22账单日期 | 23截图 | 24备注 | 25水费金额 | 26污水费金额 | 27本期分档明细(JSON)`

- 键 = 家庭+月份+类型；`sheet.get_cell_data` 定位，`sheet.set_range_value` 覆盖整行，未命中写首个空行。
- 每批 ≤9 行或 ≤180 cells；写后回读验证。
- 第 27 列写本期各档用量与金额数组 JSON，无分档留空。
- 依赖腾讯文档 MCP；连接异常时如实报“表格未同步”，不得假称已写入。

## 11. 网页展示规则（禁止混排）

- 月度明细分费种三张独立表：水费表（含水费金额+污水费金额）、电费表（峰谷四列+阶梯加价）、燃气表（单价/用量/费用）。
- 年度趋势每费种单柱总价：水=`amount`（水费+污水）、电=`amount`（峰+谷+加价）、气=`amount`。
- 用能明细：费种 Tabs + 年份；堆叠柱按分项分色，柱顶标总价，叠加用量折线；底部三段阶梯进度条（水 220/300、电 3120/4800、气 310/520），指针取所选年份该费种最大一条账单的 `year_usage`。
- 分档金额合计与 `amount` 不一致时差额并入末档，保证柱高恒等于 `amount`。

## 12. 查询与统计

- 单条：`list_bills` 或 CLI `list`；年度/多家庭：`get_summary`；全量：`utility.py dump`（三表 UNION）。
- 多家庭必须按家庭分别汇总，禁止混算。

## 13. 硬约束

1. 污水费按用水量 90% 计收；`water_fee` 与 `sewage_fee` 独立落库并在表格第 25/26 列体现。
2. 水费总价 = 水费金额 + 污水处理费；年度趋势只画总价单柱。
3. 电费峰谷上期/本期读数分四列独立，禁止合并。
4. 三类账单各自独立存储与展示，禁止跨类型混排。
5. 水/电/燃气均分档计费，档位单价与加价都要记录；当前档位与本档剩余必须展示。
6. 阶梯加价口径统一：`tier_detail` 同时给目录价与加价额，`amount = base_amount + surcharge_amount` 自洽。
7. 燃气 PDF 先入腾讯文档燃气文件夹（命名带地址）→ 再解析入库。
8. 技能更新必须整体重写（禁止末尾追加补丁）；本地副本与仓库模板保持同源。

## 14. 常见问题

- 账单 App 的“阶梯总量”模块可能显示**当前最新累计**而非账单所属月口径，直接写入历史月会破坏累计单调性；用“上期累计 + 本期用量”交叉校验。
- 截图里的“欠费/预存/余额/上次结余”不是本期费用，不记；差额写 note。
- 缺失项留空不编造；燃气按金额计费无用量时用量留空、费用必填。
- 截图模糊 → 如实告知并请用户补发。
- 未登录直接取站点 `data.js` 返回 401 属正常。
- 在错误的 `UL_APP_DIR` 下跑脚本会报表不存在，属环境没给对，不是数据问题。
