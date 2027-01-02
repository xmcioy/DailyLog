#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""旅游记录（``trip_`` 前缀）：行程列表 / 详情查询。

来龙去脉
--------
旅游记录原来是独立项目 ``triplog``（自带 ``server.py`` + SQLite + 三个静态页）。
0.8.38 起并入 DailyLog，成为第三个顶栏 Tab（``/trip/``）：

* **数据**：四张表迁到单库 ``dailylog`` 的 ``trip_`` 前缀，结构见 ``docs/schema.sql``；
  与原 ``trips/trip_days/trip_items/trip_attachments`` 一一对应，只多一列 ``user_id``。
* **归属**：行程是个人数据（不同于水电费的家庭共享），所有查询都带 ``user_id``
  条件，跨用户不可见。
* **鉴权**：不再有独立登录页，沿用主站 Cookie ``dailylog_token``；未登录由
  调用方返回 401，前端跳 ``/login.html``。
* **MCP**：走主站 ``/api/mcp``（同一套 apikey），工具见 ``scripts/mcp_tools.py``。

本模块只放**业务查询与方言无关的 SQL**，HTTP 分发留在 ``scripts/server.py``，
原因是主站已有统一的响应/鉴权/错误处理，这里再写一套会分叉。
"""

from __future__ import annotations

from datetime import datetime, timedelta

__all__ = [
    "REQUIRED_TABLES",
    "fmt_date",
    "date_span",
    "api_trips",
    "api_trip_detail",
    "api_stats",
]

# 旅游记录依赖的表（迁移与自检用；必须是 trip_ 前缀，业务账号按表授权）
REQUIRED_TABLES = ("trip_trips", "trip_days", "trip_items", "trip_attachments")


# ---------------------------------------------------------------- 小工具


def fmt_date(value) -> str | None:
    """把日期截到 ``YYYY-MM-DD``；兼容 datetime / 字符串 / NULL。"""
    if not value:
        return None
    text = str(value)
    return text[:10] if len(text) >= 10 else text


def _start_date_plus(start: str | None, offset: int) -> str | None:
    if not start:
        return None
    try:
        return (datetime.fromisoformat(start[:10] + "T00:00:00")
                + timedelta(days=offset)).strftime("%Y-%m-%d")
    except Exception:
        return None


def date_span(start: str | None, end: str | None, day_count: int | None) -> str:
    """人类可读的日期跨度，如 ``2026-05-28 ~ 2026-06-03 · 7 天``。"""
    if start and end:
        span = f"{start} ~ {end}"
    elif start:
        span = start
    else:
        span = "日期待补"
    if day_count:
        span += f" · {day_count} 天"
    return span


def _trip_dict(row) -> dict:
    d = row.as_dict() if hasattr(row, "as_dict") else dict(row)
    d["start_date"] = fmt_date(d.get("start_date"))
    d["end_date"] = fmt_date(d.get("end_date"))
    d["year"] = (d["start_date"] or "")[:4] or None
    return d


# ---------------------------------------------------------------- 查询


def api_trips(conn, user_id: int) -> dict:
    """按年份分组的行程列表（含每天的条目数 / 已填天数 / 附件数）。"""
    rows = conn.execute(
        "SELECT t.*, "
        "(SELECT COUNT(*) FROM trip_items i WHERE i.trip_id = t.id) AS item_count, "
        "(SELECT COUNT(*) FROM trip_days d WHERE d.trip_id = t.id AND EXISTS "
        "  (SELECT 1 FROM trip_items i2 WHERE i2.day_id = d.id)) AS filled_days, "
        "(SELECT COUNT(*) FROM trip_attachments a WHERE a.trip_id = t.id) AS attachment_count "
        "FROM trip_trips t WHERE t.user_id = ? "
        "ORDER BY COALESCE(t.start_date, '') DESC, t.id DESC",
        (user_id,),
    ).fetchall()

    items = []
    for row in rows:
        d = _trip_dict(row)
        items.append({
            "id": d["id"],
            "title": d.get("title"),
            "start_date": d.get("start_date"),
            "end_date": d.get("end_date"),
            "year": d.get("year"),
            "day_count": d.get("day_count"),
            "route": d.get("route"),
            "status": d.get("status"),
            "source_url": d.get("source_url"),
            "span": date_span(d.get("start_date"), d.get("end_date"), d.get("day_count")),
            "item_count": d.get("item_count") or 0,
            "filled_days": d.get("filled_days") or 0,
            "attachment_count": d.get("attachment_count") or 0,
        })

    groups: dict[str, list] = {}
    for it in items:
        groups.setdefault(it["year"] or "未填日期", []).append(it)

    def order_key(kv):
        year = kv[0]
        if year == "未填日期":
            return (1, 0)
        try:
            return (0, -int(year))
        except ValueError:
            return (1, 1)

    ordered = sorted(groups.items(), key=order_key)
    return {"total": len(items), "groups": [{"year": k, "items": v} for k, v in ordered]}


def api_trip_detail(conn, user_id: int, trip_id: int) -> dict | None:
    """单个行程的按天时间线 + 附件 + 统计；非本人（或不存在）一律返回 None。"""
    row = conn.execute(
        "SELECT * FROM trip_trips WHERE id = ? AND user_id = ?", (trip_id, user_id)
    ).fetchone()
    if not row:
        return None
    trip = _trip_dict(row)
    trip["span"] = date_span(trip.get("start_date"), trip.get("end_date"), trip.get("day_count"))

    day_rows = conn.execute(
        "SELECT * FROM trip_days WHERE trip_id = ? ORDER BY day_index", (trip_id,)
    ).fetchall()
    days = {int(r["day_index"]): (r.as_dict() if hasattr(r, "as_dict") else dict(r))
            for r in day_rows}

    item_rows = conn.execute(
        "SELECT * FROM trip_items WHERE trip_id = ? "
        "ORDER BY COALESCE(day_index, 9999), COALESCE(start_time, '99:99'), sort_order, id",
        (trip_id,),
    ).fetchall()

    items_by_day: dict[int, list] = {}
    for r in item_rows:
        d = r.as_dict() if hasattr(r, "as_dict") else dict(r)
        d["lat"] = float(d["lat"]) if d.get("lat") is not None else None
        d["lng"] = float(d["lng"]) if d.get("lng") is not None else None
        d["cost"] = float(d["cost"]) if d.get("cost") is not None else None
        items_by_day.setdefault(int(d.get("day_index") or 0), []).append(d)

    day_count = trip.get("day_count") or 0
    max_index = max([day_count] + list(days.keys()) + list(items_by_day.keys()) or [0])
    timeline = []
    for idx in range(1, max(max_index, 0) + 1):
        d = days.get(idx)
        day_date = (d or {}).get("day_date") or _start_date_plus(trip.get("start_date"), idx - 1)
        day_items = items_by_day.get(idx, [])
        timeline.append({
            "day_index": idx,
            "day_date": fmt_date(day_date),
            "title": (d or {}).get("title") or f"第 {idx} 天",
            "city": (d or {}).get("city"),
            "note": (d or {}).get("note"),
            "items": day_items,
            "placeholder": len(day_items) == 0,
        })

    attachments = []
    for a in conn.execute(
        "SELECT * FROM trip_attachments WHERE trip_id = ? ORDER BY id", (trip_id,)
    ).fetchall():
        attachments.append(a.as_dict() if hasattr(a, "as_dict") else dict(a))

    return {
        "trip": trip,
        "days": timeline,
        "attachments": attachments,
        "stats": {
            "day_count": len(timeline),
            "item_count": len(item_rows),
            "attachment_count": len(attachments),
        },
    }


def api_stats(conn, user_id: int) -> dict:
    """汇总统计（健康自检 / MCP 概览用）。"""
    def one(sql, params=(user_id,)):
        row = conn.execute(sql, params).fetchone()
        if not row:
            return 0
        d = row.as_dict() if hasattr(row, "as_dict") else dict(row)
        return int(list(d.values())[0] or 0)

    total = one("SELECT COUNT(*) FROM trip_trips WHERE user_id = ?")
    days = one(
        "SELECT COUNT(*) FROM trip_days d JOIN trip_trips t ON t.id = d.trip_id "
        "WHERE t.user_id = ?"
    )
    items = one(
        "SELECT COUNT(*) FROM trip_items i JOIN trip_trips t ON t.id = i.trip_id "
        "WHERE t.user_id = ?"
    )
    return {"trips": total, "days": days, "items": items}