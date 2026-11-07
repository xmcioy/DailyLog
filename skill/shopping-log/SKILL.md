---
name: shopping-log-recorder
description: 记录老板的购物信息到本地购物知识库。触发场景：用户发来购买信息（文字/图片/聊天记录截图/订单截图/营养成分表/配料表），说"记录一下""我买了""帮我记一笔"等；或用户查询购物记录、要求统计/汇总。若用户提供了营养成分表或配料表，一并记录并给出分析建议。数据统一经 shoppinglog MCP 写入，禁止直连数据库/脚本。
---

# 购物记录技能（shopping-log-recorder）

**一条链路**：图片/文字 → `shoppinglog` MCP 落库（服务端自动算健康分、自动重建站点）→ 本地 Markdown 留档 → 腾讯文档覆盖同步 → 回复摘要。

## 0. 三条铁律

1. **只经 MCP 写数据**：`upload_images` → `add_item`（复购用 `item_id`）→ 需改字段用 `update_item`。**禁止**调用 `shop.py`、**禁止**执行 SQL、**禁止**手改 `site/data.js`、**禁止**手跑 `sync_site.py`（服务端写入后已自动重建）。
2. **健康分与上线由服务端负责**：`add_item` / `update_item` 返回里 `health_score` 有值即成功；`site_synced: true` 表示展示站点已同步。
3. **任一字段填错就 `update_item` 改，不要重建记录**：重复 `add_item` 会产生重复档案。

## 1. 固定位置（不可更改）

- 知识库根目录：`/Users/meria/Documents/ShoppingLog`
- 条目：`<根>/entries/YYYY-MM-DD-<编号>-<商品名>.md`，索引：`<根>/index.md`
- 图片：由 MCP `upload_images` 归档到网站 `images/YYYY-MM/`，**本地不再另存一份**，Markdown 里直接引用返回的路径
- 网站/服务：运行目录 `/Users/meria/myapp/shoppinglog`，源码 `/Users/meria/project/ShoppingLog`
- 腾讯文档：`我的购物记录`，file_id `OxaSMtqlHMaI`

## 2. 录入流程

1. **解析**：从消息与附件提取字段。食品类必须按第 6 节「图片全量提取红线」逐张读图，再按第 3 节补品类字段，价格按第 7 节处理。编号 = `YYYYMMDD-序号`，序号 = 当天已有条目数 +1。
2. **图片**：`sips` 压缩（最长边 ≤1280px、JPEG 质量 ≤80、单张 ≤300KB，HEIC 先转 JPEG），剔除①配料表特写②详情介绍图③订单截图三类，其余全部上传：
   `upload_images(paths=[...], purchase_date="YYYY-MM-DD", name="商品名")` → 拿返回的 `images` 路径数组。
3. **落库**：`add_item(...)` 一次写全（字段见第 3 节，`images` 传上一步返回值）。复购同一商品：`add_item(item_id=<已有id>, price=<本次价格>, purchase_date=...)`，商品档案不重复建。
4. **校验返回**：`ok: true` + `id` + `health_score` + `site_synced: true`。异常按第 10 节排查。
5. **本地留档**：写 `entries/YYYY-MM-DD-<编号>-<商品名>.md`（模板见第 5 节），并把条目追加进 `index.md`（条目数/总花费/品类分布）。
6. **腾讯文档**：按第 8 节覆盖式同步该商品。
7. **回复**：给出编号、商品、价格、健康分、文件路径；食品给营养分析摘要。

## 3. add_item 字段速查

通用：`name`(必填) `price`(必填，实际商品价格) `purchase_date` `category`(食品/零食/药品保健/美妆护肤/衣物/鞋/包配/运动户外/母婴/数码家电/其他) `subcategory` `brand` `quantity` `channel` `place` `rating`(0.5 步进) `review` `tags`(数组) `repurchase`(yes/no/maybe) `original_price` `paid_price` `gift_card_value` `jd_bean_value` `product_group` `flavor_name` `images` `visibility`(private/public) `share_note`

食品扩展：`ingredients` `nutrition`(见第 4 节键名) `nutrition_analysis` `flavors`(数组，如 `["提拉米苏×2","巴斯克×2"]`) `eating_method`(包装原文逐字转录) `shelf_life` `produced_date` `expiry_date` `storage_condition` `origin` `manufacturer` `manufacturer_address` `manufacturer_phone` `entrusting_party` `entrusting_address` `standard_no` `license` `allergens` `tips` `service_hotline` `specs` `image_desc`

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
- 服务端已自动归一化（`energy/protein/中文键/千卡/带单位字符串` 都会被纠正，千卡自动 ×4.184），但仍请直接写标准键，省去一次排错。
- 前端只渲染上表键名，写别的键 = 页面营养表空白。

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
nutrition: {energy_kj: 1907, protein_g: 12.5, fat_g: 14.1, carbs_g: 69, sugar_g: 0, sodium_mg: 1026}
ingredients: <配料表原文>
flavors: [<口味×数量>]
produced_date: <生产日期>
expiry_date: <到期日>
shelf_life: <保质期>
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
3. **口味**：多口味/多拼/礼盒逐一记录名称+数量；单一口味或未标注则留空，禁止臆造。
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
| MCP 401 / 鉴权失败 | token 轮换 | 查库 `SELECT token FROM users` 取当前值覆盖 MCP 配置，勿重装 |
| `update_item` 返回 ok 但字段没变 | 旧版扩展字段更新缺陷（已修） | 重跑 `update_item`；仍不生效再 `get_item` 核对 |
| 页面营养表空白 | 键名非标准（已自动归一化兜底） | 用 `update_item` 重传标准键 |
| 页面数据没更新 | 站点数据未重建（已自动） | 调 `sync_site` 手动补救 |
| 健康分 null | 无营养也无配料 | 补 `nutrition` 或 `ingredients` 后 `update_item` 自动重算 |

## 11. 原则

- 信息不足按已有字段记录，空缺留待补充，**不臆造**。
- 用户说"删掉某条"才删：`delete_item(id)` + 删除本地 md，走删除确认。
- 腾讯文档只写上述固定文档，不新建。
