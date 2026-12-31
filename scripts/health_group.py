#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同款多口味的健康分对齐（商品单元级一致性）。

背景问题：
  「一包多口味」在库里是同一个 product_group 下的多条记录。每条独立按自己的
  营养表 + 配料表算分。只要某条口味的配料表没落库（OCR 没读到 / 用户没拍），
  它的分数就和同款另一个口味差出一整档，看起来像「评分不稳定」。
  实测案例：罗森糯糯铜锣烧 浓厚生巧味 #61（有配料）61 分 B、抹茶生巧味 #62
  （配料表为空）59 分 C —— 营养表差异只有 0.5%，档位却不同。

处理原则：
  1. 同组内有「输入完整」（营养表 + 配料表都在）的口味时，用其中最低分作为
     整组代表分；输入不完整的成员继承代表分，并在理由里写明代表来源。
     这是「用同款实测数据代表」，不是估算，也不给缺失数据额外加分。
  2. 组内全都缺表时，取组内最低分统一，避免同款因缺失程度不同而跳档。
  3. 输入完整的成员保持自身客观分，不做跨口味拉平（真实差异应当保留）。

真正的解法仍然是补齐缺失的那张表；本模块只消除「缺数据 → 档位乱跳」的噪音。
"""
import db  # noqa: F401  （保持与其它脚本一致的导入顺序，conn 由调用方传入）

INCOMPLETE_MARK = "评分不完整"
# 兼容历史文案：0.6.33 之前的理由里写作「缺少营养成分表 / 缺配料表…」
INCOMPLETE_ALSO = ("缺营养成分表", "缺配料表", "缺少营养成分表")


def _grade(score):
    import health_score
    g, lv = health_score.grade_of(score)
    return g, lv


def _is_complete(score, reason):
    """输入是否完整：有分且理由里没有「评分不完整」标记。"""
    txt = str(reason or "")
    if score is None:
        return False
    if INCOMPLETE_MARK in txt:
        return False
    return not any(k in txt for k in INCOMPLETE_ALSO)


def align_groups(conn, dry_run=False, group=None, user_id=None, overrides=None):
    """对齐同 product_group 的健康分。

    group 传具体分组名时只处理该组（录入/编辑后即时调用）；不传则扫全库。
    返回 [(item_id, old_score, new_score)]，dry_run 时不写库。
    """
    sql = ("SELECT id, user_id, product_group, name, health_score, health_reason "
           "FROM shop_items WHERE product_group IS NOT NULL AND TRIM(product_group) <> ''")
    args = []
    if group:
        sql += " AND product_group = ?"
        args.append(group)
    if user_id is not None:
        sql += " AND user_id = ?"
        args.append(user_id)
    sql += " ORDER BY id"

    groups = {}
    for r in conn.execute(sql, args).fetchall():
        key = (r["user_id"], str(r["product_group"]).strip())
        groups.setdefault(key, []).append(r)

    changes = []
    if overrides:
        merged = {}
        for key, rows in groups.items():
            fixed = []
            for r in rows:
                if r["id"] in overrides:
                    sc, rs = overrides[r["id"]]
                    r = dict(r)
                    r["health_score"] = sc
                    r["health_reason"] = rs
                fixed.append(r)
            merged[key] = fixed
        groups = merged

    for (uid, gname), rows in groups.items():
        if len(rows) < 2:
            continue
        complete = [r for r in rows if _is_complete(r["health_score"], r["health_reason"])]
        if complete:
            ref = min(complete, key=lambda r: (r["health_score"], r["id"]))
            ref_score, ref_id, ref_name = ref["health_score"], ref["id"], ref["name"]
            note = f"同款多口味按完整资料口味「{ref_name}」(#{ref_id}) 评分代表"
        else:
            scored = [r for r in rows if r["health_score"] is not None]
            if not scored:
                continue
            ref = min(scored, key=lambda r: (r["health_score"], r["id"]))
            ref_score, ref_id, ref_name = ref["health_score"], ref["id"], ref["name"]
            note = f"同款多口味资料均不完整，按组内最低分「{ref_name}」(#{ref_id}) 统一"
        for r in rows:
            if _is_complete(r["health_score"], r["health_reason"]):
                continue  # 完整成员保留自己客观算出的分
            if r["health_score"] == ref_score and INCOMPLETE_MARK in str(r["health_reason"] or "") \
                    and f"#{ref_id}" in str(r["health_reason"] or ""):
                continue  # 已对齐过
            g, lv = _grade(ref_score)
            reason = f"{note}：{ref_score} 分（{lv}）。本口味缺表数据待补，补后自动按自身数据重算。"
            changes.append((r["id"], r["health_score"], ref_score))
            if not dry_run:
                conn.execute(
                    "UPDATE shop_items SET health_score=?, health_level=?, health_reason=? WHERE id=?",
                    (ref_score, lv, reason, r["id"]))
    if changes and not dry_run:
        conn.commit()
    return changes


def align_one(conn, item_id):
    """单条写入后调用：只对齐该条所属分组，返回变更列表。"""
    row = conn.execute(
        "SELECT user_id, product_group FROM shop_items WHERE id=?", (item_id,)).fetchone()
    if not row or not row["product_group"] or not str(row["product_group"]).strip():
        return []
    return align_groups(conn, group=str(row["product_group"]).strip(),
                        user_id=row["user_id"])
