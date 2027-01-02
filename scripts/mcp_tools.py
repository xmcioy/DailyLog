#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DailyLog MCP 工具集（协议无关的纯逻辑层）。

被两处复用：
  - `scripts/server.py`  → `POST /api/mcp`（MCP 跑在服务进程里，推荐）
  - `scripts/mcp_server.py` → stdio 管道（仅做转发，给只支持 stdio 的客户端）

设计要点：
  - 这里**只做参数整形与结果裁剪**，真正的数据操作全部通过 `api()` 回调走 HTTP，
    也就是和网页用同一条鉴权/校验链路，不会出现"MCP 一套逻辑、网页另一套"的漂移。
  - 进程内**没有数据库连接**，拿不到任何人的数据，除非 Token 允许。

`api` 回调签名：api(method, path, payload=None, timeout=30) -> dict
"""

import base64
import json
import threading
import urllib.parse
from pathlib import Path

import health_score
import version as version_info  # 版本号唯一来源：仓库根 VERSION 文件
import shared.mcp_core as mcp_core  # 0.8.0 公共层：JSON-RPC 协议实现

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "dailylog-shop"

# 分类枚举：与前端 site/index.html 的 CATEGORIES 下拉、shop.DEFAULT_CATEGORIES 严格一致。
# 为什么 category 必填：留空/未命中时前端用 `category||"其他"` 兜底渲染，
# 且 shop.CAT_TO_EXT 路由失配 → 扩展字段（营养/配料/规格/型号等）无处落库。
CATEGORIES = ("食物", "衣服", "鞋", "包配", "美妆护肤", "数码家电", "家居日用", "母婴",
              "运动户外", "图书文具", "药品保健", "餐饮", "宠物", "其他")
# 常见误写 → 标准值。模型很容易把食品类写成「食品」，前端枚举里没有这个值，
# 直接拒绝会让录入反复失败，所以做一次静默归一（shop.CAT_TO_EXT 也认「食品」）。
CAT_ALIASES = {"食品": "食物", "零食": "食物", "吃的": "食物"}


def _norm_category(item):
    """校验并归一化 category；空值、非法值都直接报错（不写库），
    常见误写（食品/零食）归一为标准值（食物）。"""
    raw = str(item.get("category") or "").strip()
    if not raw:
        raise RuntimeError(
            "缺少 category（分类必填，不能留空）：可选 " + "/".join(CATEGORIES) +
            "。留空会落入「其他」分区，并导致营养/配料/规格等扩展字段无法落库")
    cat = CAT_ALIASES.get(raw, raw)
    if cat not in CATEGORIES:
        raise RuntimeError(
            f"category={raw!r} 不是合法分类：可选 " + "/".join(CATEGORIES) +
            "。非法值同样会落入「其他」分区并丢失扩展字段")
    item["category"] = cat
    return cat


def _clean(d):
    """去掉 None 值，避免把「没提供」当成「清空」。"""
    return {k: v for k, v in (d or {}).items() if v is not None}


# --------------------------------------------------------------------------
# 工具实现
# --------------------------------------------------------------------------
def t_whoami(api, args):
    me = api("GET", "/me")
    if not me.get("ok"):
        raise RuntimeError(me.get("error") or "读取账号失败")
    return {
        "username": me.get("username"),
        "display_name": me.get("display_name"),
        "is_admin": bool(me.get("is_admin")),
        "created_at": me.get("created_at"),
    }


def t_list_items(api, args):
    d = api("GET", "/items")
    items = d.get("items") or []
    q = (args.get("q") or "").strip().lower()
    cat = (args.get("category") or "").strip()
    frm = (args.get("from_date") or "").strip()
    to = (args.get("to_date") or "").strip()
    grade = (args.get("grade") or "").strip().upper()
    limit = int(args.get("limit") or 50)

    def grade_ok(it):
        """按健康档次筛选：A/B/C/D；none = 还没有健康评分的记录。"""
        if not grade:
            return True
        s = it.get("health_score")
        if grade == "NONE":
            return s is None
        g, _ = health_score.grade_of(s)
        return g == grade

    def keep(it):
        if not grade_ok(it):
            return False
        if cat and it.get("category") != cat:
            return False
        d0 = it.get("purchase_date") or ""
        if frm and d0 < frm:
            return False
        if to and d0 > to:
            return False
        if q:
            blob = " ".join(str(it.get(k) or "") for k in
                            ("name", "brand", "review", "tags", "category", "channel"))
            if q not in blob.lower():
                return False
        return True

    rows = [it for it in items if keep(it)]
    rows.sort(key=lambda x: (x.get("purchase_date") or "", x.get("id") or 0), reverse=True)
    rows = rows[:limit]
    # 只回传对模型有用的字段，避免一次吐几十 KB
    slim = []
    for it in rows:
        slim.append(_clean({
            "id": it.get("id"),
            "name": it.get("name"),
            "price": it.get("price"),
            "purchase_date": it.get("purchase_date"),
            "category": it.get("category"),
            "brand": it.get("brand"),
            "channel": it.get("channel"),
            "place": it.get("place"),
            "quantity": it.get("quantity"),
            "rating": it.get("rating"),
            "review": it.get("review"),
            "tags": it.get("tags"),
            "repurchase": it.get("repurchase"),
            "visibility": it.get("visibility"),
            "images": it.get("images"),
            "health_score": it.get("health_score"),
            "health_level": it.get("health_level"),
            "health_grade": health_score.grade_of(it.get("health_score"))[0],
        }))
    return {"count": len(slim), "total_matched": len([it for it in items if keep(it)]),
            "items": slim}


def _squash(v):
    if v is None:
        return ""
    return str(v).strip()


def _check_group(item):
    """分组多口味：product_group + flavor_name 必须成对出现。

    一个商品多个口味 = 多条独立商品记录，共享同一个 product_group（建议 slug），
    各自 flavor_name 区分口味；展示端按 product_group 合并为一个商品、口味可切换。
    与 flavors 数组的区别：flavors 是同一 SKU 内的口味明细，不产生独立商品页。
    """
    pg = _squash(item.get("product_group"))
    fn = _squash(item.get("flavor_name"))
    if pg and not fn:
        raise RuntimeError("传了 product_group 就必须同时传 flavor_name（口味名）")
    if fn and not pg:
        raise RuntimeError("传了 flavor_name 就必须同时传 product_group（分组标识）")
    if pg:
        item["product_group"] = pg
    if fn:
        item["flavor_name"] = fn
    return item


def t_get_item(api, args):
    iid = int(args["id"])
    d = api("GET", "/items")
    for it in d.get("items") or []:
        if it.get("id") == iid:
            return it
    raise RuntimeError(f"找不到记录 #{iid}（可能不存在，或不属于当前 Token 的账号）")


def t_add_item(api, args):
    item = dict(args.get("item") or {})
    for k, v in args.items():
        if k == "item" or v is None:
            continue
        item.setdefault(k, v)
    _check_group(item)
    # 复购已有商品：传 item_id 即可，只新增一条购买记录，商品档案不重复建
    if item.get("item_id"):
        if item.get("price") is None or item.get("price") == "":
            raise RuntimeError("缺少 price（本次购买价格）")
        res = api("POST", "/add", _clean(item))
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "新增失败")
        return {"id": res.get("id"), "purchase_id": res.get("purchase_id"),
                "reused": True, "ok": True}
    if not item.get("name"):
        raise RuntimeError("缺少 name")
    cat = _norm_category(item)
    if cat not in CATEGORIES:
        raise RuntimeError(
            f"category「{cat}」不在枚举内（枚举与前端下拉一致）：" + "/".join(CATEGORIES) +
            "。写错分类会导致扩展表路由失配，扩展字段丢失")
    if item.get("price") is None or item.get("price") == "":
        raise RuntimeError("缺少 price（实际商品价格）")
    # tags 允许数组或逗号串，服务端存逗号分隔文本
    if isinstance(item.get("tags"), list):
        item["tags"] = ",".join(str(x) for x in item["tags"])
    if isinstance(item.get("nutrition"), dict):
        item["nutrition"] = json.dumps(item["nutrition"], ensure_ascii=False)
    if isinstance(item.get("flavors"), list):
        item["flavors"] = json.dumps(item["flavors"], ensure_ascii=False)
    res = api("POST", "/add", _clean(item))
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or "新增失败")
    return {"id": res.get("id"), "ok": True,
            "health_score": res.get("health_score"),
            "health_level": res.get("health_level"),
            "site_synced": (res.get("site") or {}).get("ok")}


def t_update_item(api, args):
    iid = args.get("id")
    if not iid:
        raise RuntimeError("缺少 id")
    body = dict(args.get("item") or {})
    for k, v in args.items():
        if k in ("id", "item") or v is None:
            continue
        body.setdefault(k, v)
    body["id"] = int(iid)
    if "product_group" in body or "flavor_name" in body:
        _check_group(body)
    if isinstance(body.get("tags"), list):
        body["tags"] = ",".join(str(x) for x in body["tags"])
    if isinstance(body.get("nutrition"), dict):
        body["nutrition"] = json.dumps(body["nutrition"], ensure_ascii=False)
    if isinstance(body.get("flavors"), list):
        body["flavors"] = json.dumps(body["flavors"], ensure_ascii=False)
    res = api("POST", "/update", body)
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or "更新失败")
    return {"id": int(iid), "ok": True, "images_removed": res.get("images_removed", 0),
            "health_score": res.get("health_score"),
            "health_level": res.get("health_level"),
            "site_synced": (res.get("site") or {}).get("ok")}


def t_delete_item(api, args):
    iid = int(args["id"])
    res = api("POST", "/delete", {"id": iid})
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or "删除失败")
    return {"id": iid, "deleted": True}


def t_delete_purchase(api, args):
    pid = args.get("id")
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        raise RuntimeError("缺少 id（purchases 里的购买记录 id，可从 get_item 返回的 purchases 取）")
    res = api("POST", "/purchase/delete", {"id": pid})
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or "删除购买记录失败")
    return {"id": pid, "deleted": True, "item_id": res.get("item_id"),
            "remaining_purchase_count": res.get("purchase_count"),
            "site_synced": (res.get("site") or {}).get("ok")}


def t_upload_images(api, args):
    paths = args.get("paths") or []
    if isinstance(paths, str):
        paths = [paths]
    if not paths:
        raise RuntimeError("缺少 paths（本地图片绝对路径数组）")
    blobs, names = [], []
    for p in paths:
        f = Path(p).expanduser()
        if not f.is_file():
            raise RuntimeError(f"文件不存在: {p}")
        if f.stat().st_size > 15 * 1024 * 1024:
            raise RuntimeError(f"图片过大（>15MB）: {p}")
        blobs.append(base64.b64encode(f.read_bytes()).decode())
        names.append(f.name)  # 原始文件名：HEIC 转 JPEG 后仍能看出原图叫什么
    res = api("POST", "/images", {
        "images": blobs,
        "filenames": names,
        "purchase_date": args.get("purchase_date"),
        "name": args.get("name"),
    }, timeout=120)
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or "上传失败")
    return {"images": res.get("images") or []}


def t_public_feed(api, args):
    qs = {"page": int(args.get("page") or 1), "size": int(args.get("size") or 10)}
    if args.get("q"):
        qs["q"] = args["q"]
    res = api("GET", "/public?" + urllib.parse.urlencode(qs))
    groups = res.get("groups") or []
    out = []
    for g in groups:
        out.append({
            "name": g.get("name"),
            "owner_count": g.get("owner_count"),
            "reviews": [_clean({
                "owner": it.get("owner_name"),
                "rating": it.get("rating"),
                "review": it.get("review"),
                "share_note": it.get("share_note"),
                "health_score": it.get("health_score"),
            }) for it in (g.get("items") or [])],
        })
    return {"total_products": res.get("total"), "page": res.get("page"),
            "pages": res.get("pages"), "groups": out}


def t_sync_site(api, args):
    """重建 site/data.js（写入后服务端已自动执行，此工具用于手动补救）。"""
    res = api("POST", "/sync-site", {})
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or "重建站点数据失败")
    return {"ok": True, "items": res.get("items")}


def t_stats(api, args):
    d = api("GET", "/items")
    items = d.get("items") or []
    by_cat, by_month = {}, {}
    total = 0.0
    for it in items:
        price = it.get("price") or 0
        try:
            total += float(price)
        except (TypeError, ValueError):
            pass
        c = it.get("category") or "其他"
        by_cat[c] = by_cat.get(c, 0) + 1
        m = (it.get("purchase_date") or "")[:7]
        if m:
            by_month[m] = round(by_month.get(m, 0) + float(price or 0), 2)
    return {
        "records": len(items),
        "total_spend": round(total, 2),
        "by_category": dict(sorted(by_cat.items(), key=lambda x: -x[1])),
        "by_month": dict(sorted(by_month.items(), reverse=True)[:12]),
    }


TOOLS = [
    {
        "name": "whoami",
        "description": "查看当前 Token 对应的账号（确认 MCP 鉴权是否配置正确）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "list_items",
        "description": "查询自己的购物记录。支持关键词、分类、日期区间过滤，按购买日期倒序。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": {"type": "string", "description": "关键词（匹配名称/品牌/评价/标签/渠道）"},
                "category": {"type": "string", "description": "分类精确匹配，如 食品"},
                "from_date": {"type": "string", "description": "起始日期 YYYY-MM-DD（含）"},
                "to_date": {"type": "string", "description": "结束日期 YYYY-MM-DD（含）"},
                "grade": {"type": "string",
                          "description": "健康档次：A(≥80) / B(60-79) / C(40-59) / D(<40) / none(未评分)"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 50，上限 200"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_item",
        "description": "按 id 读取一条完整记录（含扩展字段）。",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "add_item",
        "description": (
            "新增一条购物记录。两种用法："
            "① 新建商品：name、price、category 必填（category 是分类枚举，空值会被拒绝）；"
            "② 复购已有商品：传 item_id（可从 list_items 拿到）+ 本次 price/purchase_date，"
            "只新增一条购买记录，商品档案不重复建。"
            "其余字段可选：purchase_date/brand/channel/place/quantity/rating/review/tags/"
            "repurchase/visibility/share_note/images(先调 upload_images 拿路径)/"
            "ingredients/nutrition(必须是对象，标准键 energy_kj/protein_g/fat_g/trans_fat_g/carbs_g/sugar_g/fiber_g/sodium_mg/calcium_mg；禁止塞整段中文营养成分表，会报 400)/expiry_date/shelf_life/produced_date/manufacturer/"
            "license/origin/storage_condition/allergens/flavors 等。"
            "【多口味铁律】一个商品多个口味（包装上有 2 组配料表 / 2 份营养表）时，"
            "必须用 flavors 数组分开记：每个口味一个对象，各自带 nutrition 与 ingredients，"
            "禁止合并成一条 nutrition（也不得用「香辣味_每100克」这类嵌套键凑数，"
            "服务端会拆分并告警）。健康分按各口味分别算、取最低分。"
            "无法归类的额外字段放进 item 对象即可透传。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer", "description": "复购已有商品时传，只新增购买记录"},
                "name": {"type": "string"},
                "price": {"type": "number", "description": "实际商品价格（单件/单份价）"},
                "purchase_date": {"type": "string", "description": "YYYY-MM-DD"},
                "category": {"type": "string", "enum": list(CATEGORIES),
                             "description": "必填（新建商品时）。分类枚举，与网页下拉一致；「食品」「零食」会被自动归为「食物」。空值/非法值直接报错（留空会落入「其他」且营养/配料/规格等扩展字段无法落库）"},
                "brand": {"type": "string"},
                "channel": {"type": "string"},
                "place": {"type": "string"},
                "quantity": {"type": "number"},
                "rating": {"type": "number", "description": "1~5，支持 0.5 步进"},
                "review": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "repurchase": {"type": "string", "enum": ["yes", "maybe", "no"]},
                "visibility": {"type": "string", "enum": ["public", "private"]},
                "share_note": {"type": "string"},
                "images": {"type": "array", "items": {"type": "string"},
                           "description": "upload_images 返回的 images 路径"},
                "flavors": {
                    "type": "array",
                    "description": (
                        "多口味商品**必须**用它分开记录：一个商品有 N 个口味、"
                        "包装上出现 N 组配料表/N 份营养成分表时，每个口味一个对象，"
                        "各自带自己的 nutrition 与 ingredients；"
                        "禁止把多个口味压进同一条 nutrition（含嵌套键如 \"香辣味_每100克\"，"
                        "旧写法会被服务端自动拆分并告警）。"
                        "单口味商品可只写口味名或省略。"
                    ),
                    "items": {
                        "anyOf": [
                            {"type": "string", "description": "口味名（无独立数据时）"},
                            {
                                "type": "object",
                                "properties": {
                                    "flavor": {"type": "string", "description": "口味名，必填，如「香辣味」"},
                                    "spec": {"type": "string", "description": "该口味规格，如「80g」"},
                                    "nutrition": {"type": "object", "additionalProperties": True,
                                                  "description": "该口味每100g 营养表，标准键同 nutrition"},
                                    "ingredients": {"type": "string", "description": "该口味配料表（逐字转录）"},
                                    "nutrition_analysis": {"type": "string"},
                                    "additives": {"type": "array", "items": {"type": "string"}},
                                    "additive_count": {"type": "integer"},
                                    "note": {"type": "string"},
                                },
                                "required": ["flavor"],
                                "additionalProperties": True,
                            },
                        ]
                    },
                },
                "product_group": {
                    "type": "string",
                    "description": (
                        "分组多口味标识：同一商品的不同口味各建一条独立记录时，各条传同一个 "
                        "product_group（建议 slug，如 hema_nb_niuroujuan_20261113）；"
                        "展示端按它合并为一个商品、口味可切换。必须与 flavor_name 成对传入；"
                        "单口味商品不要传"
                    ),
                },
                "flavor_name": {
                    "type": "string",
                    "description": (
                        "口味名（如「谷饲安格斯肥牛卷」「草原牛肉卷」），必须与 product_group 成对传入。"
                        "记录仍各自独立（价格/日期/规格/图片/厂商各归各），仅展示合并"
                    ),
                },
                "item": {"type": "object", "description": "其它任意字段，透传给服务端",
                         "additionalProperties": True},
            },
            "required": ["name", "price"],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_item",
        "description": (
            "修改已有记录（只改传入的字段，未传的保留原值）。"
            "传 nutrition/ingredients 或 flavors 时服务端自动重算健康分；"
            "多口味商品用 flavors 传完整的口味数组（每项 {flavor, spec, nutrition, "
            "ingredients}），一次覆盖全部口味，不要只传某一个口味的营养表。"
            "如需强制重算可加 {\"recalc\": true}。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "item": {"type": "object", "additionalProperties": True,
                         "description": "要修改的字段，如 {\"review\":\"...\"}"},
            },
            "required": ["id"],
            "additionalProperties": True,
        },
    },
    {
        "name": "delete_item",
        "description": "删除一条记录（连同它的图片文件）。",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "delete_purchase",
        "description": (
            "删除某商品下的一条购买记录（不动商品档案、不删图片）。"
            "用于把误拆成多条商品的分组多口味记录合并回一条："
            "保留基准商品，其余商品逐条 delete_purchase 清空购买记录后再 delete_item。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "购买记录 id（shop_purchases.id）"},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "upload_images",
        "description": (
            "把本地图片上传到服务并归档，返回 images 路径数组。"
            "拿到后把路径传给 add_item / update_item 的 images 字段。"
            "图片存在服务端，skill 不需要（也不允许）直接往数据目录写文件。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"},
                          "description": "本地图片绝对路径数组（最多 20 张）"},
                "purchase_date": {"type": "string", "description": "用于归档目录 YYYY-MM-DD"},
                "name": {"type": "string", "description": "用于文件名，可选"},
            },
            "required": ["paths"],
            "additionalProperties": False,
        },
    },
    {
        "name": "public_feed",
        "description": "公开广场：按商品分组的公开评价（不含价格/购买日期等购买记录）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page": {"type": "integer"},
                "size": {"type": "integer"},
                "q": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "trips_list",
        "description": ("查询自己的旅游行程（按年份分组）。支持年份/状态/关键词过滤，"
                        "按出发日期倒序；返回每条行程的天数、路线、明细条数。"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "year": {"type": "string", "description": "出发年份，如 2026"},
                "status": {"type": "string", "description": "状态精确匹配，如 已结束"},
                "q": {"type": "string", "description": "关键词（匹配标题/路线/状态）"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 50，上限 200"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "trip_get",
        "description": "按 id 读取一次行程的完整按天时间线（每天标题/城市/备注/条目）与统计。",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer", "description": "行程 id（trips_list 返回的 id）"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "sync_site",
        "description": "重建展示站点数据文件 site/data.js。写入记录后服务端已自动重建，仅在怀疑数据未上线时手动补救。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "stats",
        "description": "统计自己的记录：总数、总花费、分类分布、按月花费。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]



# --------------------------------------------------------------------------
# JSON-RPC / MCP
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# 旅游记录（0.8.38 整合 triplog）
# --------------------------------------------------------------------------
def t_trips_list(api, args):
    """行程列表：按年份分组，支持年份/状态/关键词过滤。"""
    d = api("GET", "/trips")
    if d.get("ok") is False:
        raise RuntimeError(d.get("error") or "读取行程失败")

    year = (args.get("year") or "").strip()
    status = (args.get("status") or "").strip()
    q = (args.get("q") or "").strip().lower()
    limit = int(args.get("limit") or 50)

    out = []
    for g in d.get("groups") or []:
        if year and str(g.get("year")) != year:
            continue
        for t in g.get("items") or []:
            if status and (t.get("status") or "") != status:
                continue
            if q:
                blob = " ".join(str(t.get(k) or "") for k in
                                ("title", "route", "status")).lower()
                if q not in blob:
                    continue
            out.append({
                "id": t.get("id"),
                "title": t.get("title"),
                "year": g.get("year"),
                "span": t.get("span"),
                "day_count": t.get("day_count"),
                "route": t.get("route"),
                "status": t.get("status"),
                "item_count": t.get("item_count"),
                "attachment_count": t.get("attachment_count"),
            })
            if len(out) >= limit:
                return {"total": d.get("total"), "returned": len(out), "trips": out}
    return {"total": d.get("total"), "returned": len(out), "trips": out}


def t_trip_get(api, args):
    """单个行程的完整时间线（按天 + 日内条目）。"""
    try:
        tid = int(args.get("id") or 0)
    except (TypeError, ValueError):
        tid = 0
    if tid <= 0:
        raise RuntimeError("id 必填，且必须是正整数行程 id（可先用 trips_list 查）")
    d = api("GET", f"/trips/{tid}")
    if d.get("ok") is False:
        raise RuntimeError(d.get("error") or f"行程不存在：{tid}")

    trip = d.get("trip") or {}
    days = []
    for day in d.get("days") or []:
        days.append({
            "day_index": day.get("day_index"),
            "day_date": day.get("day_date"),
            "title": day.get("title"),
            "city": day.get("city"),
            "note": day.get("note"),
            "items": [
                {k: it.get(k) for k in
                 ("start_time", "item_type", "title", "place", "note", "cost", "currency")}
                for it in (day.get("items") or [])
            ],
        })
    return {
        "trip": {k: trip.get(k) for k in
                 ("id", "title", "start_date", "end_date", "day_count",
                  "route", "status", "span", "summary", "source_url")},
        "days": days,
        "stats": d.get("stats") or {},
        "attachments": d.get("attachments") or [],
    }


HANDLERS = {
    "whoami": t_whoami,
    "list_items": t_list_items,
    "get_item": t_get_item,
    "add_item": t_add_item,
    "update_item": t_update_item,
    "delete_item": t_delete_item,
    "delete_purchase": t_delete_purchase,
    "upload_images": t_upload_images,
    "public_feed": t_public_feed,
    "stats": t_stats,
    "sync_site": t_sync_site,
    "trips_list": t_trips_list,
    "trip_get": t_trip_get,
}


# --------------------------------------------------------------------------
# 协议层（0.8.0：与水电费侧共用 shared.mcp_core，本文件只留工具注册表）
# --------------------------------------------------------------------------
_SERVER = mcp_core.McpServer(
    name=SERVER_NAME,
    version=version_info.get_version,
    tools=TOOLS,
    handlers=HANDLERS,
    protocol_version=PROTOCOL_VERSION,
    # 购物侧历史口径：initialize 用服务端协议版本（不回显客户端），
    # 只有 notifications/initialized 不回包，其它方法一律回包。
    echo_client_protocol=False,
    notification_by_absent_id=False,
    # 工具处理器签名是 fn(api, args)：api 是调用方注入的回环回调。
    # 用 thread-local 存放：ThreadingHTTPServer 每请求一线程，全局变量会串号。
    call_handler=lambda fn, args: fn(_CTX.api, args),
    result_wrapper=lambda result: mcp_core.json_result(result),
    unknown_tool_code=-32602,
    unknown_tool_message="未知工具: {name}",
    unknown_method_message="不支持的方法: {method}",
    # 购物侧额外支持 resources/list、prompts/list（返回空集合）
    extra_methods={
        "resources/list": lambda params: {"resources": []},
        "prompts/list": lambda params: {"prompts": []},
    },
    exception_payload=lambda e: mcp_core.text_result(f"{type(e).__name__}: {e}", True),
)

_CTX = threading.local()


def handle(req, api):
    """处理一条 JSON-RPC 请求。

    返回响应 dict；**通知类消息返回 None**（调用方不应回包）。
    `api` 是回调，由调用方提供（进程内回环 / 直连）。
    """
    _CTX.api = api
    try:
        return _SERVER.handle(req)
    finally:
        _CTX.api = None
