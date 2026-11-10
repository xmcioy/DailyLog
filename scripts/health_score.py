#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地食品健康评分（纯规则算法，不依赖任何模型 API）。

依据（每 100g 基准）: 能量 / 蛋白质 / 脂肪 / 饱和脂肪 / 碳水 / 糖 /
膳食纤维 / 钠 + 配料表中添加剂数量与风险成分。

对外函数:
  score_food(nutrition=None, ingredients=None, additive_count=0, additives=None) -> dict
    返回 {"score": int, "level": str, "reasons": [str, ...], "summary": str}
"""

import re

# 配料中的高风险成分（减分项）
RISK_INGREDIENTS = {
    "氢化植物油": 10, "起酥油": 10, "人造奶油": 10, "植脂末": 10,  # 反式脂肪来源
    "果葡糖浆": 6, "白砂糖": 4, "葡萄糖浆": 4, "蔗糖": 3,          # 添加糖
    "谷氨酸钠": 3, "食用香精": 3, "山梨酸钾": 3, "苯甲酸钠": 3,
    "亚硝酸钠": 8, "甜蜜素": 6, "安赛蜜": 6, "阿斯巴甜": 6,
}

# 功能性添加剂关键词（用于计数与提示，不逐个重罚）：
# 增稠/稳定、乳化、水分保持/膨松（含磷酸盐）、防腐、色素、香精、增味、甜味。
# 早前只认 RISK_INGREDIENTS 那十来个词，配料表里一大串增稠剂/乳化剂/磷酸盐
# 全被漏检，导致「未检出明显添加剂」+5 反常加分、膨化食品分数虚高。
ADDITIVE_WORDS = (
    # 增稠 / 稳定
    "明胶", "卡拉胶", "黄原胶", "瓜尔胶", "果胶", "琼脂", "海藻酸钠",
    "羧甲基纤维素钠", "羟丙基二淀粉磷酸酯", "乙酰化二淀粉磷酸酯",
    "磷酸酯双淀粉", "氧化淀粉", "变性淀粉", "乙酰化二淀粉",
    # 乳化
    "单硬脂酸甘油酯", "单,双甘油脂肪酸酯", "双甘油脂肪酸酯", "蔗糖脂肪酸酯",
    "聚甘油脂肪酸酯", "硬脂酰乳酸钠", "酪蛋白酸钠", "丙二醇脂肪酸酯",
    # 水分保持 / 膨松 / 磷酸盐
    "三聚磷酸钠", "焦磷酸钠", "六偏磷酸钠", "磷酸氢二钠", "磷酸二氢钙",
    "焦磷酸二氢二钠", "碳酸氢钠", "碳酸氢铵", "硫酸铝钾", "硫酸铝铵",
    "葡萄糖酸-δ-内酯",
    # 防腐 / 抗氧化
    "山梨酸钾", "苯甲酸钠", "脱氢乙酸钠", "丙酸钙", "乳酸链球菌素",
    "特丁基对苯二酚",
    # 色素 / 香精 / 增味 / 甜味
    "柠檬黄", "日落黄", "胭脂红", "诱惑红", "亮蓝", "焦糖色", "红曲红",
    "食品用香精", "食用香精", "香兰素", "乙基麦芽酚", "谷氨酸钠",
    "呈味核苷酸二钠", "甜蜜素", "安赛蜜", "阿斯巴甜", "三氯蔗糖",
)

# 原料 / 工艺风险（与 RISK_INGREDIENTS 刻意不重叠，避免同一成分双扣）。
# 匹配时按词长降序并从文本中剔除命中项，防止「植物油」重复命中「精炼植物油」。
PROCESS_RISK = {
    "棕榈油": 6, "代可可脂": 6, "人造奶油": 8, "起酥油": 8, "植脂末": 8,
    "精炼植物油": 3, "植物油": 2, "大豆油": 2, "菜籽油": 2, "猪油": 4,
    "麦芽糊精": 3, "麦芽糖浆": 3, "葡萄糖浆": 3,
}

E_CODE_RE = re.compile(r"E\s?\d{3}[a-z]?", re.I)

# 档次表：分数下限 + 字母档 + 中文档名。
# 前后端共用同一套阈值（site/shared.js 的 healthGrade 与这里保持一致），
# 「档」是筛选维度（A/B/C/D），「档名」只是给人看的文案。
GRADE_BANDS = (
    (80, "A", "优秀"),
    (60, "B", "良好"),
    (40, "C", "一般"),
    (0, "D", "需注意"),
)


def grade_of(score):
    """分数 → (字母档, 中文档名)。score 为空返回 (None, None)。"""
    if score is None:
        return None, None
    for lo, letter, name in GRADE_BANDS:
        if score >= lo:
            return letter, name
    return "D", "需注意"


def band_of(letter):
    """字母档 → (下限, 上限, 档名)，用于 SQL 区间筛选。未知档位返回 None。"""
    up = None
    for i, (lo, lt, name) in enumerate(GRADE_BANDS):
        if lt == str(letter or "").upper():
            up = GRADE_BANDS[i - 1][0] if i > 0 else None
            return lo, up, name
    return None


def _cap(v, lo=0, hi=100):
    return max(lo, min(hi, int(round(v))))


def score_food(nutrition=None, ingredients=None, additive_count=0, additives=None):
    """本地健康评分。nutrition 为每 100g 的 dict（标准键：energy_kj/protein_g/fat_g/...）。"""
    nut = nutrition or {}
    ing = (ingredients or "") or ""
    reasons = []
    # 有营养成分表按 70 起评；只有配料表时按 60 起评（缺能量/脂肪/钠等硬指标，
    # 不能给到「良好以上」的起跑线，否则膨化零食只凭配料就能拿高分）。
    score = 70.0 if nut else 60.0

    # ---- 能量 ----
    en = nut.get("energy_kj")
    if en is not None:
        if en >= 2000:
            score -= 10
            reasons.append("能量偏高（≥2000kJ/100g）")
        elif en >= 1500:
            score -= 5
            reasons.append("能量略高（≥1500kJ/100g）")

    # ---- 蛋白质（加分） ----
    pro = nut.get("protein_g")
    if pro is not None:
        if pro >= 10:
            score += 8
            reasons.append("蛋白质丰富（≥10g/100g）")
        elif pro >= 6:
            score += 5
            reasons.append("蛋白质含量尚可（≥6g/100g）")
        elif pro < 3:
            score -= 3
            reasons.append("蛋白质含量低（<3g/100g）")

    # ---- 脂肪 / 饱和脂肪 ----
    fat = nut.get("fat_g")
    if fat is not None:
        if fat > 20:
            score -= 12
            reasons.append("脂肪偏高（>20g/100g）")
        elif fat > 10:
            score -= 6
            reasons.append("脂肪略高（10–20g/100g）")
    # 饱和脂肪与反式脂肪分开算：早前用 `sat_fat_g or trans_fat_g` 一把抓，
    # 饱和脂肪为 0 时会拿反式脂肪顶替，反式脂肪非零时也可能完全不参与评分。
    sat = nut.get("sat_fat_g")
    if sat is not None:
        if sat >= 10:
            score -= 12
            reasons.append("饱和脂肪高（≥10g/100g）")
        elif sat >= 5:
            score -= 8
            reasons.append("饱和脂肪较多（≥5g/100g）")
    tr = nut.get("trans_fat_g")
    if tr is not None and tr > 0:
        if tr >= 1:
            score -= 10
            reasons.append("含反式脂肪（≥1g/100g）")
        else:
            score -= 5
            reasons.append("检出反式脂肪")

    # ---- 碳水 ----
    carb = nut.get("carbs_g")
    if carb is not None and carb > 60:
        score -= 4
        reasons.append("碳水化合物偏高（>60g/100g）")

    # ---- 糖 ----
    sugar = nut.get("sugar_g")
    if sugar is not None:
        if sugar > 15:
            score -= 12
            reasons.append("含糖量高（>15g/100g）")
        elif sugar > 5:
            score -= 6
            reasons.append("含糖量偏高（5–15g/100g）")

    # ---- 膳食纤维（加分） ----
    fiber = nut.get("fiber_g")
    if fiber is not None:
        if fiber >= 5:
            score += 10
            reasons.append("膳食纤维丰富（≥5g/100g）")
        elif fiber >= 3:
            score += 6
            reasons.append("含膳食纤维（≥3g/100g）")

    # ---- 钠 ----
    na = nut.get("sodium_mg")
    if na is not None:
        if na > 800:
            score -= 12
            reasons.append("钠含量高（>800mg/100g）")
        elif na > 500:
            score -= 8
            reasons.append("钠含量偏高（500–800mg/100g）")
        elif na > 300:
            score -= 4
            reasons.append("钠含量略高（300–500mg/100g）")

    # ---- 添加剂 ----
    add_hits = list(additives or [])
    if not add_hits and ing:
        add_hits = [m for m in RISK_INGREDIENTS if m in ing]
        add_hits += [w for w in ADDITIVE_WORDS if w in ing]
        add_hits += [re.sub(r"\s", "", e).upper() for e in E_CODE_RE.findall(ing)]
        add_hits = list(dict.fromkeys(add_hits))
    # 早前这里是 `add_n = additive_count if additive_count is not None else ...`，
    # 而 additive_count 默认值就是 0，于是只要有配料表就恒判「未检出添加剂 +5」，
    # 哪怕配料表里几十种添加剂也照样加分——这是膨化/油炸类分数虚高的直接原因。
    explicit_n = additive_count if isinstance(additive_count, (int, float)) else 0
    add_n = max(int(explicit_n or 0), len(add_hits))
    if not ing:
        # 未识别到配料表，无法评价添加剂，不加减分
        pass
    elif add_n == 0:
        score += 5
        reasons.append("未检出明显添加剂")
    elif add_n <= 1:
        reasons.append("含少量添加剂（1种）")
    elif add_n <= 4:
        score -= 5
        reasons.append(f"含多种添加剂（{add_n}种）")
    else:
        score -= 10
        reasons.append(f"添加剂较多（{add_n}种）")

    # ---- 原料 / 工艺风险（油、糖浆、代可可脂等，按词长降序去重匹配）----
    proc_pen = 0
    rest = ing
    for marker in sorted(PROCESS_RISK, key=len, reverse=True):
        if marker and marker in rest:
            proc_pen += PROCESS_RISK[marker]
            reasons.append(f"含「{marker}」")
            rest = rest.replace(marker, "")
    score -= min(proc_pen, 12)

    # ---- 主料本身就是糖 / 油（配料表前三位）----
    if ing:
        head = [h for h in re.split(r"[、，,;；。]", ing) if h][:3]
        if any("糖" in h for h in head) or any("油" in h or "奶油" in h for h in head):
            score -= 4
            reasons.append("主料含糖/油脂（配料前三位）")

    # ---- 配料风险成分 ----
    risk_penalty = 0
    for marker, p in RISK_INGREDIENTS.items():
        if marker in ing:
            risk_penalty += p
            reasons.append(f"含风险成分「{marker}」")
    score -= min(risk_penalty, 18)

    if not nut:
        reasons.append("缺少营养成分表，按配料结果起评")

    # 扣分极值兜底：再差的零食也不至于贴到个位数，保留 15 分下限使分档可读。
    score = _cap(max(score, 15), 5, 99)
    # 档位与档名统一走 GRADE_BANDS：前端 healthGrade() 用同一套阈值，
    # 卡片上的「A/B/C/D」与「优秀/良好/一般/需注意」永远一致。
    grade, level = grade_of(score)

    if not reasons:
        reasons.append("信息不足，按基础分计")
    summary = f"健康评分 {score}/100（{level}）：" + "、".join(reasons[:5]) + "。"
    return {"score": score, "level": level, "grade": grade,
            "reasons": reasons, "summary": summary}


# ============================================================
# 日化 / 通用成分健康评分（非食品，如美妆护肤等）
# 有配料表即可打分；识别高风险成分并提示，温和/功效成分加分。
# ============================================================

# 风险成分：扣分 + 提示（键名按成分表常见写法，匹配时按长度降序避免子串双扣）
COSMETIC_RISK = {
    "月桂醇聚醚硫酸酯钠": {"penalty": 10, "tip": "含硫酸盐表活（SLES），清洁力强但刺激性较高，头皮敏感或易脱发人群建议降低使用频率"},
    "月桂醇聚硫酸酯钠": {"penalty": 10, "tip": "含硫酸盐表活（SLES），清洁力强但刺激性较高，头皮敏感或易脱发人群建议降低使用频率"},
    "月桂醇硫酸酯钠": {"penalty": 10, "tip": "含硫酸盐表活（SLS），刺激性较高，敏感头皮慎用"},
    "甲基氯异噻唑啉酮": {"penalty": 12, "tip": "含 MIT/MCIT 强致敏防腐剂，敏感人群可能引起接触性皮炎，建议避开"},
    "甲基异噻唑啉酮": {"penalty": 12, "tip": "含 MIT 强致敏防腐剂，敏感人群可能引起接触性皮炎，建议避开"},
    "椰油酰胺dea": {"penalty": 6, "tip": "含椰油酰胺DEA，有潜在致敏/刺激风险，尽量避免"},
    "椰油酰胺mea": {"penalty": 5, "tip": "含椰油酰胺MEA，可能引起头皮刺激或致敏，敏感人群注意"},
    "水杨酸钠": {"penalty": 6, "tip": "含水杨酸盐，三岁以下儿童禁用，孕期/哺乳期慎用，避免长期大面积使用"},
    "水杨酸": {"penalty": 6, "tip": "含水杨酸，三岁以下儿童禁用，孕期/哺乳期慎用，避免长期大面积使用"},
    "苯氧乙醇": {"penalty": 4, "tip": "含苯氧乙醇（防腐剂），极少数人可能刺激"},
    "苯甲酸钠": {"penalty": 4, "tip": "含苯甲酸钠（防腐剂），酸性体系下释放苯甲酸，敏感人群注意"},
    "山梨酸钾": {"penalty": 3, "tip": "含山梨酸钾（防腐剂），一般较温和"},
    "焦糖色": {"penalty": 2, "tip": "含焦糖色（着色剂），无护理功效，仅为外观"},
    "香精": {"penalty": 4, "tip": "含香精，敏感头皮可能刺激，建议先做皮试"},
    "乙醇": {"penalty": 4, "tip": "含乙醇（酒精），干性/敏感头皮可能干燥刺激"},
}

# 温和 / 功效成分：加分
COSMETIC_BONUS = {
    "月桂酰谷氨酸钠": 5, "椰油酰甲基牛磺酸钠": 5, "椰油酰甘氨酸钾": 5,
    "氨基酸": 3, "侧柏": 4, "积雪草": 3, "透明质酸": 3, "燕麦": 2,
    "泛醇": 3, "烟酰胺": 2, "神经酰胺": 3, "角蛋白": 2, "何首乌": 3,
    "生姜": 2, "人参": 2, "生育酚": 2, "甘油": 1, "尿囊素": 2,
}


def score_cosmetic(ingredients=None):
    """非食品（日化/美妆等）成分健康评分。

    返回与 score_food 同构的 dict：{"score","level","grade","reasons","summary"}；
    无成分表返回 None（不硬凑分）。
    """
    if not ingredients or not str(ingredients).strip():
        return None
    text = str(ingredients).lower()
    score = 75.0
    tips = []
    # 先匹配更长的成分名，避免「水杨酸钠」命中后又叠加「水杨酸」
    matched = []
    for key, spec in sorted(COSMETIC_RISK.items(), key=lambda kv: len(kv[0]), reverse=True):
        if key in text and not any(key in m for m in matched):
            score -= spec["penalty"]
            tips.append(spec["tip"])
            matched.append(key)
    for key, bonus in COSMETIC_BONUS.items():
        if key in text:
            score += bonus
    score = _cap(score, 5, 99)
    grade, level = grade_of(score)
    if not tips:
        tips.append("未识别到明显高风险成分")
    reasons = tips[:5]
    summary = f"成分评分 {score}/100（{level}）：" + "、".join(reasons[:3]) + "。"
    return {"score": score, "level": level, "grade": grade,
            "reasons": reasons, "summary": summary}
