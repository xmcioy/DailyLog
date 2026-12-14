---
name: shopping-log-recorder
description: 记录老板的购物信息到本地购物知识库。触发场景：用户发来购买信息（文字/图片/聊天记录截图/订单截图/营养成分表/配料表），说"记录一下""我买了""帮我记一笔"等；或用户查询购物记录、要求统计/汇总。若用户提供了营养成分表或配料表，一并记录并给出分析建议。数据统一经 shoppinglog MCP 写入，禁止直连数据库/脚本。
---

# 购物记录技能（shopping-log-recorder）

**一条链路**：图片/文字 → `shoppinglog` MCP 落库（服务端自动算健康分、自动重建站点）→ 本地 Markdown 留档 → 腾讯文档覆盖同步 → 回复摘要。

## 0. 四条铁律

1. **只经 MCP 写数据**：`upload_images` → `add_item`（复购用 `item_id`）→ 需改字段用 `update_item`。**禁止**调用 `shop.py`、**禁止**执行 SQL、**禁止**手改 `site/data.js`、**禁止**手跑 `sync_site.py`（服务端写入后已自动重建）。
2. **健康分与上线由服务端负责**：`add_item` / `update_item` 返回里 `health_score` 有值即成功；`site_synced: true` 表示展示站点已同步。
3. **任一字段填错就 `update_item` 改，不要重建记录**：重复 `add_item` 会产生重复档案。
4. **`category` 必填，且必须用第 3 节的枚举值（食品类写 `食物`，写成「食品/零食」会被自动归一为「食物」）**：漏填 → 前端用 `category||"其他"` 兜底成「其他」，`CAT_TO_EXT` 路由失配 → 营养/配料/规格/型号等**扩展字段整列丢失**，事后只能人工补。MCP 已硬校验空值（直接报错），但落库后仍必须 `get_item` 回读确认。

## 1. 固定位置（不可更改）

- 知识库根目录：`/Users/meria/Documents/ShoppingLog`
- 条目：`<根>/entries/YYYY-MM-DD-<编号>-<商品名>.md`，索引：`<根>/index.md`
- 图片：由 MCP `upload_images` 归档到网站 `images/YYYY-MM/`，**本地不再另存一份**，Markdown 里直接引用返回的路径
- 网站/服务：运行目录 `/Users/meria/myapp/shoppinglog`，源码 `/Users/meria/project/ShoppingLog`
- 腾讯文档：`我的购物记录`，file_id `OxaSMtqlHMaI`

## 2. 录入流程

1. **解析**：先从消息与附件提取字段，**第一步就把 `category` 定下来**（按第 3 节枚举，食品/零食类统一写 `食物`；拿不准时问用户，**禁止留空**、禁止自造枚举外的值）。食品类必须按第 6 节「图片全量提取红线」逐张读图，再按第 3 节补品类字段，价格按第 7 节处理。编号 = `YYYYMMDD-序号`，序号 = 当天已有条目数 +1。
2. **图片**：`sips` 压缩（最长边 ≤1280px、JPEG 质量 ≤80、单张 ≤300KB，HEIC 先转 JPEG），剔除①配料表特写②详情介绍图③订单截图三类，其余全部上传：
   `upload_images(paths=[...], purchase_date="YYYY-MM-DD", name="商品名")` → 拿返回的 `images` 路径数组。
3. **落库**：`add_item(...)` 一次写全（字段见第 3 节，`category` 必带，`images` 传上一步返回值）。复购同一商品：`add_item(item_id=<已有id>, price=<本次价格>, purchase_date=...)`，商品档案不重复建。
4. **校验返回**：`ok: true` + `id` + `health_score` + `site_synced: true`；再 `get_item(id)` 回读，确认 `category` 是预期枚举值（不是空串/「其他」）、扩展字段（营养/配料/规格等）已落库。异常按第 10 节排查。
5. **本地留档**：写 `entries/YYYY-MM-DD-<编号>-<商品名>.md`（模板见第 5 节），并把条目追加进 `index.md`（条目数/总花费/品类分布）。
6. **腾讯文档**：按第 8 节覆盖式同步该商品。
7. **回复**：给出编号、商品、价格、健康分、文件路径；食品给营养分析摘要。

## 3. add_item 字段速查

通用：`name`(必填) `price`(必填，实际商品价格) `purchase_date` `category`(**必填**，枚举：食物/餐饮/衣服/鞋/包配/美妆护肤/数码家电/家居日用/母婴/运动户外/图书文具/药品保健/宠物/其他；**食品类统一用 `食物`**，写成「食品/零食」服务端会自动归一为 `食物`；空值或枚举外的值会被 MCP 直接拒绝) `subcategory` `brand` `quantity` `channel` `place` `rating`(0.5 步进) `review` `tags`(数组) `repurchase`(yes/no/maybe) `original_price` `paid_price` `gift_card_value` `jd_bean_value` `product_group` `flavor_name` `images` `visibility`(private/public) `share_note`

食品扩展：`ingredients` `nutrition`(见第 4 节键名) `nutrition_analysis` `flavors`(多口味必填，**对象数组** `[{flavor, spec, nutrition, ingredients}]`，每个口味各带独立配料表+营养表 → 详见 4.1) `eating_method`(包装原文逐字转录) `shelf_life` `produced_date` `expiry_date` `storage_condition` `origin` `manufacturer` `manufacturer_address` `manufacturer_phone` `entrusting_party` `entrusting_address` `standard_no` `license` `allergens` `tips` `service_hotline` `specs` `image_desc`

其他品类：药品保健 `indications/dosage/contraindications/adverse_reactions/cautions/approval_no`；衣物 `size/color/material/care/style/season`；数码 `model/specs/warranty/serial`；美妆 `ingredients/standard_no`。

## 4. 营养标准键名（**唯一规范**）

| 标准键 | 含义 | 单位 |
|---|---|---|
| `energy_kj` | 能量 | kJ |
| `protein_g` | 蛋白质 | g |
| `fat_g` | 脂肪 | g |
| `carbs_g` | 碳水化合物 | g |
| `sugar_g` | 糖 | g |
| `sodium_mg` | 钠 | mg |

- 一律每 100g 数值，**纯数字不带单位**。
- **`nutrition` 必须是对象**：禁止传字符串（如"每100g：能量1777kJ、蛋白质4.5g…"整段中文串）。传字符串服务端解析失败会直接 400 报错，旧版则静默存 null 致页面整块空白。
- 服务端已自动归一化（`energy/protein/中文键/千卡/带单位字符串` 都会被纠正，千卡自动 ×4.184），但仍请直接写标准键，省去一次排错。
- 前端只渲染上表键名，写别的键 = 页面营养表空白。

### 4.1 多口味商品 = 必须拆开记（铁律）

**判据**：包装上出现 **N 组配料表 / N 份营养成分表**（双拼、多口味装、口味分栏标注），或同一商品名内含"×2 口味""双拼""组合装(不同口味)"，即视为 **N 个口味的多口味商品**，必须一个口味一条独立数据。

强制做法：

1. 顶层 `nutrition` / `ingredients` **只放一个基准口味**（通常第一个），其余全部进 `flavors` 数组；**每个口味都必须带自己的 `nutrition` 与 `ingredients`**，两个表都齐全的口味才算录完。
2. `flavors` 结构（对象数组，禁止只写字符串）：
   ```json
   [{"flavor": "香辣味", "spec": "80g", "nutrition": {标准键对象}, "ingredients": "配料表原文"},
    {"flavor": "烧烤味", "spec": "80g", "nutrition": {标准键对象}, "ingredients": "配料表原文"}]
   ```
3. **严禁**把多个口味压进同一个 `nutrition`：不得出现 `香辣味_每100克`、`flavor2`、`烧烤味_蛋白质` 这类自造嵌套键（服务端会尝试拆到 `flavors` 并告警，但数值语义可能丢失）。也不得只记"主口味"而丢掉其它口味。
4. 每个口味的营养表各自做能量反算自洽校验（4×蛋白+9×脂肪+4×碳水≈kcal×4.184），不可用 A 口味的数值套给 B 口味。
5. 健康分由服务端统一计算（GB 28050 NRV 口径），同款多口味会按 `product_group` 对齐：完整资料口味各自算分取最低作代表，缺表口味继承并注明来源。**不要自己算分传参**（非管理员传的 `health_score` 会被丢弃重算）。缺某口味的营养表或配料表会导致该口味被封顶并继承同组分，属数据缺口，应补齐而不是调分。
6. 单口味商品：可只填 `flavor_name` 或不填，**不要**为凑格式造 `flavors`。
7. 录入后 `get_item(id)` 回读，确认 `flavors` 长度 = 口味数且每项都有 `nutrition` + `ingredients`；缺项视为录入未完成。

### 4.2 分组多口味 = 多条独立记录 + 展示合并（product_group）

**判据**：同一个商品的不同口味，**价格 / 规格 / 购买批次 / 图片 / 厂商产地各不相同**（如「谷饲安格斯肥牛卷 1kg ¥47.9」「澳洲谷饲安格斯肥牛卷 1kg ¥51.7」「草原牛肉卷 300g ¥13」），本质是 **同一商品的 N 个口味，各买各的**。

强制做法：

1. **一个口味一条独立记录**（`add_item` 调 N 次），每条各自带真实 `price` / `purchase_date` / `specs` / `images` / 厂商产地；`name` 可为统一商品名，也可带口味差异（如「超盒算NB 谷饲安格斯肥牛卷 1kg」）；合并展示的唯一依据是同组 `product_group` 相同，`flavor_name` 必填，用于区分口味与切换 tab。
2. 每条都传 **相同的 `product_group`**（建议 slug：`品牌_品名_日期`，如 `hema_nb_niuroujuan_20261113`）+ **各自的 `flavor_name`**（如「谷饲安格斯肥牛卷」）。两者**必须成对传入**，只传一个会被 MCP 拒绝。
3. 展示端按 `product_group` 自动合并为一个商品、口味可切换（站点 `site/index.html` 分组渲染）；统计/账目仍按各口味真实价格分别计。
4. **禁止**把这种"各买各的"多口味压成一条记录 + `flavors` —— 那会丢掉各口味的独立价格、购买日期与图片；反过来，一次购买整包多口味、只有营养/配料不同时，才用 4.1 的 `flavors`。
5. 纠正/重构分组时：先用 `get_item` 拿到 `purchases[].id`，多余的购买笔数用 `delete_purchase` 清理（别删商品档案）；改分组归属用 `update_item` 传 `product_group` + `flavor_name`（成对）。
6. 录入后 `get_item` 回读，确认同组各条 `product_group` 相同、`flavor_name` 互不相同、`price` 各自正确。

## 5. 本地 Markdown 模板（紧凑版）

```markdown
---
id: <YYYYMMDD-序号>
date: <YYYY-MM-DD>
category: <品类>
name: <商品名>
brand: <品牌>
price: <实际商品价格>
original_price: <标价>
paid_price: <实付>
quantity: <数量>
channel: <渠道>
rating: <1-5>
tags: [<标签>]
nutrition: {energy_kj: 1907, protein_g: 12.5, fat_g: 14.1, carbs_g: 69, sugar_g: 0, sodium_mg: 1026}   # 多口味时这里写基准口味，其余见 flavors
ingredients: <配料表原文>   # 多口味时写基准口味配料，其余见 flavors
flavors:
  - flavor: <口味名1>
    spec: <规格，如 80g>
    nutrition: {energy_kj: , protein_g: , fat_g: , carbs_g: , sugar_g: , sodium_mg: }
    ingredients: <该口味配料表原文>
  - flavor: <口味名2>
    spec: <规格>
    nutrition: {…}
    ingredients: <该口味配料表原文>
# 单口味商品写 flavors: [] 或不写，切勿用字符串数组占位
produced_date: <生产日期>
expiry_date: <到期日>
shelf_life: <保质期>
# consumed_at 由「保质期提醒页」勾选「吃完了/用完了」时自动写入（NULL=未用完），录入时不要手填/覆盖
storage_condition: <贮存条件>
manufacturer: <生产商 名称/地址/电话>
entrusting_party: <委托方 名称/地址>
standard_no: <产品标准号>
license: <SC 编号>
allergens: <致敏物质原文>
eating_method: <食用/烹饪方法原文，逐字转录>
images: [<MCP 返回的图片路径>]
---

## 营养与配料分析
<2-4 句>

## 评价
<原文>
```

## 6. 图片全量提取红线（食品类）

逐张读图，图片上所有可读信息全量字段化，缺项不编造：

1. **生产日期 / 到期日是两个独立字段**，图片可读必须各自落地；写"见背面喷码"时**必须翻到对应面放大复核**（PIL 2.5x + 对比增强）；到期日可由生产日期+保质期推算，注明"推算"。
2. **食用/烹饪方法必须逐字转录原文**（标点、步骤、时长、火候、水量全保留），禁止总结缩写。字段名统一 `eating_method`。
3. **口味**：多口味/多拼/礼盒逐一记录名称+数量；**只要有 2 份以上营养表/配料表，就按 4.1 拆成 `flavors` 多条（每条独立 nutrition + ingredients）**，禁止合并成一条；单一口味或未标注则留空，禁止臆造。
4. **模糊或缺图**：如实说明并请用户补拍，不猜。
5. 其余必提：产品类型、净含量、产品标准号、SC 许可证、保质期、贮存条件、产地、生产商（名称/地址/电话）、委托方、服务热线、配料表、营养成分表、致敏物质、温馨提示。

## 7. 价格规则

- `price` = **实际商品单价**。京东 = 实付 + 礼品卡 + 京豆；生鲜外卖 = 到手价；积分兑换 = 1 积分 1 元。
- 多件/多包总价必须换算成单价（总价 ÷ 件数），`quantity` 记件数，**严禁把总价当单价**。
- `original_price` 填标价/划线价，`paid_price` 填实付。

## 8. 腾讯文档覆盖同步（每次录入后必做）

固定文档 file_id `OxaSMtqlHMaI`。**同一商品只保留一块最新记录**，覆盖不追加：

1. 生成该商品的表格版 Markdown（`## 商品名（品牌 规格）` + `| 项目 | 内容 |` 表格 + 评价 + 标签）。**必须用 `doc.insert_markdown` 插入**才能渲染成富文本表格，禁止 `doc.replace_text` 直接写表格源码。
2. `doc.find(file_id, text="## <商品名>")` 定位旧块：
   - **有旧块**：① `doc.replace_text(ranges=[{"begin": 旧标题begin, "end": 下一标题begin 或 文档末尾 position}], text="待更新")` —— 占位文本**不能为空串**；② `doc.get_last_operable_pos` 取 position → `doc.insert_markdown(idx=position, markdown=新内容)`。
   - **无旧块**：`doc.get_last_operable_pos` → `doc.insert_markdown` 追加到末尾。
   - `idx out of range` 时 idx 减 1 重试；返回的 `last_index` 不能直接当下一段 idx。
3. 验证：`doc.find` 确认该商品标题**只有一处**，回复里附文档链接。

## 9. 查询与统计

- 明细：`list_items(q=?, category=?, from_date=?, to_date=?, grade=?, limit=?)`
- 单条完整字段：`get_item(id)`；汇总：`stats()`
- 需要营养维度排行/多条件筛选时，先 `list_items` 拿 id 再 `get_item` 取细节，不要直连数据库。
- 输出表格：编号/日期/品类/商品/价格/评分/健康分。

## 10. 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| MCP 401 / `invalid_apikey` | Bearer 填的不是 apikey（例如填了登录 token），或 apikey 被主动重置 | **立即停止，不要重试、不要重装、不要反复调 `mcp_enable`**——重试 100 次也不会好，只会白烧 token。直接告诉用户「apikey 无效，请提供新的 API Key」，拿到新值后写入 MCP 配置 `SHOPLOG_APIKEY` / `Authorization: Bearer` 并重连。（参考值：查库 `SELECT apikey FROM users WHERE username=...`；**绝不能用 token**——token 每次登录轮换，用它必然反复 401） |
| `update_item` 返回 ok 但字段没变 | 旧版扩展字段更新缺陷（已修） | 重跑 `update_item`；仍不生效再 `get_item` 核对 |
| 记录显示「其他」/营养配料规格空白 | 录入时 `category` 为空或不在枚举（CAT_TO_EXT 路由失配，扩展表没建行） | `update_item(id=..., category="食物")` 改对分类后服务端会重算健康分并自动补建扩展表行（0.6.21 起，仅改分类也会补行），随后用 `update_item` 补真实字段；MCP 现已拒绝空分类 |
| 页面营养表空白 | 键名非标准 / nutrition 曾传成字符串被存 null | 用 `update_item` 以**标准键对象**重传，`get_item` 回读确认 |
| 页面数据没更新 | 站点数据未重建（已自动） | 调 `sync_site` 手动补救 |
| 健康分 null | 无营养也无配料 | 补 `nutrition` 或 `ingredients` 后 `update_item` 自动重算 |

## 11. 原则

- 信息不足按已有字段记录，空缺留待补充，**不臆造**。
- 用户说"删掉某条"才删：`delete_item(id)` + 删除本地 md，走删除确认。
- 腾讯文档只写上述固定文档，不新建。
