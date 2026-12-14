#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
健康评分 v2（纯规则算法，不依赖任何模型 API）—— 唯一权威实现。

体系：**同品类同一套维度、同一套权重、同一套档位**，只吃客观输入
（每 100g 营养成分表 + 配料表/成分表），同输入必得同分，
与录入路径、OCR 顺序、人工判断无关。完整规则见 docs/HEALTH-SCORE.md。

食品： score = 0.40×营养质量N + 0.35×配方质量F + 0.25×加工程度P
   N  营养质量：以 GB 28050 NRV% 为统一分母，限制项（钠/糖/饱和脂肪/脂肪/能量）
      按 NRV% 扣分并叠加阈值硬档，有益项（蛋白/纤维/钙）加分封顶；
      糖未标时按碳水推定糖当量（发酵酒类 0.60 / 甜味源前三位 0.45 /
      含甜味源 0.35 / 无甜味源 0.20），糖醇配方不吃「标签糖值」的洗白。
   F  配方质量：90 分基准，按「配方家族」扣分（反式脂肪源 / 精制糖浆 / 添加糖 /
      代糖 / 前三位精制淀粉 / 加工油脂 / 添加剂种数分档）。同一族只扣一次。
   P  加工程度：NOVA 口径四级（100/88/72/35），按配料表工业成分与工艺判定。
   一票封顶：含反式脂肪源（植脂末/氢化油/起酥油等）→ 总分封顶 59；
   钠或糖达 NRV 100% → 封顶 50；硬伤不允许被「高蛋白/高纤维/NOVA2」补偿。
   缺表（营养表或配料表其一缺失）：缺失维度取中性值，总分 ×0.80 且封顶 79，
   理由里写明「评分不完整」——不允许「数据少反而分高」。

日化/美妆： score = 0.55×成分安全S + 0.25×温和功效B + 0.20×标识完整C
   风险成分扣分、温和/功效成分加分、成分表完整度，同一套档位。

对外函数:
  score_food(nutrition=None, ingredients=None, additive_count=0, additives=None) -> dict
  score_cosmetic(ingredients=None) -> dict
  返回 {"score": int, "level": str, "grade": str, "reasons": [str, ...], "summary": str}
"""

import re

# ============================================================
# 通用：档位表（前后端共用阈值，site/shared.js 的 healthGrade 与这里一致）
# ============================================================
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


def _num(v):
    """转 float，失败返回 None（缺数据不按 0 处理）。"""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---- NRV 参照值（每 100g）：GB 28050《预包装食品营养标签通则》
# 蛋白质/钙/纤维为「推荐摄入」参照；脂肪/饱和脂肪/糖/钠为「限制摄入」参照
# （饱和脂肪、糖取 WHO 每日上限 20g / 50g）。全部以「占 NRV 百分比」为单位，
# 与包装上的 NRV% 列可直接对照，分数可复算、可解释。
NRV = {
    "energy_kj": 8400.0, "protein_g": 60.0, "fat_g": 60.0, "sat_fat_g": 20.0,
    "carbs_g": 300.0, "sugar_g": 50.0, "fiber_g": 25.0,
    "sodium_mg": 2000.0, "calcium_mg": 800.0,
}

LIMIT_LABEL = {
    "energy_kj": "能量", "protein_g": "蛋白质", "fat_g": "脂肪", "sat_fat_g": "饱和脂肪",
    "carbs_g": "碳水", "sugar_g": "糖", "fiber_g": "膳食纤维",
    "sodium_mg": "钠", "calcium_mg": "钙",
}
UNIT = {
    "energy_kj": "kJ", "protein_g": "g", "fat_g": "g", "sat_fat_g": "g",
    "carbs_g": "g", "sugar_g": "g", "fiber_g": "g", "sodium_mg": "mg", "calcium_mg": "mg",
}


def _nrv_pct(key, value):
    """含量 → NRV%。值缺失或非法返回 None。"""
    ref = NRV.get(key)
    v = _num(value)
    if ref is None or v is None:
        return None
    return v / ref * 100.0


# ============================================================
# 食品维度 1：营养质量 N
# ============================================================
# 限制项权重：NRV% 每 1 个百分点扣多少分。钠/糖最高（剂量-反应关系最明确），
# 脂肪/能量次之（能量按 8400kJ 分母，单看能量对「一餐 vs 一袋」不敏感）。
LIMIT_WEIGHT = {
    "sodium_mg": 0.45, "sugar_g": 0.55, "sat_fat_g": 0.35,
    "fat_g": 0.35, "energy_kj": 0.30,
}
# 阈值硬档：线性扣分在高浓度端太软（钠 2100mg 的蘸料和 900mg 的零食线性差 3 分），
# 这里按 NRV 分档追加固定惩罚，让「极咸 / 极甜 / 极油」真正掉档。
LIMIT_STEPS = {
    "sodium_mg": ((30, 4.0), (40, 6.0), (60, 8.0), (100, 14.0)),
    "sugar_g": ((25, 4.0), (50, 8.0)),
    "sat_fat_g": ((30, 4.0), (60, 8.0)),
    "fat_g": ((50, 4.0),),
    "energy_kj": ((40, 4.0),),
}
# 有益项权重与单项封顶：防止「高蛋白」把高油高钠零食整体托到良好档。
BONUS_WEIGHT = {"protein_g": 0.12, "fiber_g": 0.20, "calcium_mg": 0.08}
BONUS_CAP = {"protein_g": 8.0, "fiber_g": 8.0, "calcium_mg": 4.0}

# 糖未标时的碳水→糖当量系数（v1 只给 0.10 的弱信号，导致「糯米+糖」的酒酿
# 拿到 98 分、白砂糖排第二位的山药饼 84 分，这是本次改造的核心修正点）。
SUGAR_EQ_RATIO = {"ferment": 0.60, "sweet_head": 0.45, "sweet": 0.35, "plain": 0.20}
FERMENT_MARKERS = ("酒曲", "醪糟", "酒酿", "米酒", "发酵酒", "甜酒")
SWEET_MARKERS = (
    "白砂糖", "绵白糖", "红糖", "黑糖", "冰糖", "蔗糖", "蜂蜜", "果葡糖浆",
    "葡萄糖浆", "玉米糖浆", "麦芽糖浆", "麦芽糊精", "糖蜜", "炼乳", "糖粉",
    "果酱", "海藻糖", "异麦芽酮糖", "浓缩果汁",
)
SWEETENER_MARKERS = (
    "赤藓糖醇", "赤鲜糖醇", "麦芽糖醇", "山梨糖醇", "木糖醇", "阿斯巴甜",
    "三氯蔗糖", "安赛蜜", "甜蜜素", "甜菊糖苷", "甜菊糖", "蔗糖素", "纽甜",
)
# 反式脂肪：WHO 建议摄入量为 0，只要标了就重罚。
TRANS_FAT_PENALTY = ((1.0, 25.0), (0.0, 12.0))
# 酒精发酵（酒酿/米酒等）：酒精属空热量且有明确摄入限制，单列固定扣分。
ALCOHOL_PENALTY = 8.0


def _ing_items(ing):
    """配料表 → 条目列表（用于「前三位」位置判断）。"""
    parts = re.split(r"[、，,;；。\n\+]", str(ing or ""))
    return [p.strip(" 　\t") for p in parts if p.strip(" 　\t")]


NO_SUGAR_PHRASES = ("无蔗糖", "零蔗糖", "0蔗糖", "无糖", "零糖", "0糖")


def _strip_sweeteners(text):
    """去掉甜味剂/糖醇字样后再判「有没有糖」（糖醇不是糖）。"""
    for m in sorted(SWEETENER_MARKERS, key=len, reverse=True):
        text = text.replace(m, "")
    for m in NO_SUGAR_PHRASES:
        text = text.replace(m, "")
    return text


def _sugar_ratio(ing):
    """无糖标签时的碳水→糖当量系数 + 判定依据。

    条目用「、」连接后再匹配：直接拼接会让「料酒」+「酿造酱」拼出「酒酿」这种跨界误判。
    「糖」字兜底覆盖「低糖红豆馅」这类未列明糖种、但实为添加糖的复合配料。
    """
    items = _ing_items(ing)
    text = "、".join(items)
    head = "、".join(items[:3])
    if any(m in text for m in FERMENT_MARKERS):
        return SUGAR_EQ_RATIO["ferment"], "发酵糖化（含酒曲/酒酿类）"
    plain_head, plain_text = _strip_sweeteners(head), _strip_sweeteners(text)
    if any(m in plain_head for m in SWEET_MARKERS) or "糖" in plain_head:
        return SUGAR_EQ_RATIO["sweet_head"], "甜味来源在配料前三位"
    if any(m in plain_text for m in SWEET_MARKERS) or "糖" in plain_text:
        return SUGAR_EQ_RATIO["sweet"], "配料含甜味来源"
    return SUGAR_EQ_RATIO["plain"], "无甜味来源"


def _has_sweetener(ing):
    text = str(ing or "")
    return any(m in text for m in SWEETENER_MARKERS)


def _nutrition_dim(nut, ing):
    """营养质量 N（0-100，基准 100）。返回 (分数, 理由列表)。"""
    if not nut:
        return 72.0, ["缺营养成分表，营养维度取中性值 72"]

    score = 100.0
    reasons = []

    def apply_limit(key, value, note=""):
        nonlocal score
        pct = _nrv_pct(key, value)
        if pct is None:
            return
        cut = pct * LIMIT_WEIGHT[key]
        extra = 0.0
        for th, pen in LIMIT_STEPS.get(key, ()):
            if pct >= th:
                extra = pen
                break
        total = cut + extra
        if total < 0.5:
            return
        score -= total
        label = LIMIT_LABEL.get(key, key)
        tail = f"，超 {int(th)}% 档再扣 {extra:g}" if extra else ""
        reasons.append(f"{label} {value:g}{UNIT.get(key, '')}（NRV {pct:.0f}%，扣 {total:.1f} 分{tail}）{note}")

    # 钠 / 饱和脂肪 / 脂肪 / 能量：有值就算
    for key in ("sodium_mg", "sat_fat_g", "fat_g", "energy_kj"):
        v = _num(nut.get(key))
        if v is None:
            continue
        apply_limit(key, v)

    # 糖：实测优先；糖醇配方 / 未标糖 时按碳水推定（取更严者）
    carbs = _num(nut.get("carbs_g"))
    ratio, why = _sugar_ratio(ing)
    proxy = carbs * ratio if carbs is not None else None
    sugar_v = _num(nut.get("sugar_g"))
    if sugar_v is not None:
        if (sugar_v < 5 and proxy is not None and proxy > sugar_v * 1.5
                and _has_sweetener(ing)):
            apply_limit("sugar_g", round(proxy, 1),
                        f"（标签糖 {sugar_v:g}g，但配方含糖醇/甜味剂，按碳水推定 {proxy:.1f}g）")
        else:
            apply_limit("sugar_g", sugar_v)
    elif proxy is not None:
        apply_limit("sugar_g", round(proxy, 1),
                    f"（未标糖，按碳水 {carbs:g}g×{ratio:g} 推定，依据：{why}）")

    # 有益项
    for key, w in BONUS_WEIGHT.items():
        pct = _nrv_pct(key, nut.get(key))
        if pct is None:
            continue
        gain = min(pct * w, BONUS_CAP[key])
        if gain < 0.5:
            continue
        score += gain
        reasons.append(f"{LIMIT_LABEL.get(key, key)}占 NRV {pct:.0f}%（加 {gain:.1f} 分）")

    # 反式脂肪
    tr = _num(nut.get("trans_fat_g"))
    if tr is not None and tr > 0:
        pen = next(p for th, p in TRANS_FAT_PENALTY if tr >= th)
        score -= pen
        reasons.append(f"含反式脂肪 {tr:g}g/100g（扣 {pen:.0f} 分，建议摄入量为 0）")

    # 酒精发酵
    text = "、".join(_ing_items(ing))
    if any(m in text for m in FERMENT_MARKERS):
        score -= ALCOHOL_PENALTY
        reasons.append(f"含酒精发酵工艺（酒酿/米酒类，扣 {ALCOHOL_PENALTY:.0f} 分）")

    return max(0.0, min(100.0, score)), reasons


# ============================================================
# 食品维度 2：配方质量 F
# ============================================================
FORMULA_BASE = 90.0
# 配方家族：同一族只扣一次（v1 把「白砂糖」在 RISK_INGREDIENTS、PROCESS_RISK、
# 「主料含糖/油」三处重复扣，是同类商品分数撕裂（玉米粒 33 vs 脆脆条 74）的主因）。
FORMULA_FAMILIES = (
    ("反式脂肪源", 15.0, ("氢化植物油", "部分氢化", "起酥油", "人造奶油", "植脂奶油",
                     "植脂末", "代可可脂", "人造黄油", "麦淇淋")),
    ("精制糖浆", 8.0, ("果葡糖浆", "玉米糖浆", "葡萄糖浆", "麦芽糖浆", "麦芽糊精",
                   "糖蜜", "转化糖浆")),
    ("添加糖", 6.0, ("白砂糖", "绵白糖", "红糖", "黑糖", "冰糖", "蔗糖", "蜂蜜",
                  "炼乳", "糖粉", "果酱", "浓缩果汁")),
    ("代糖/糖醇", 4.0, SWEETENER_MARKERS),
)
SUGAR_HEAD_PENALTY = 10.0     # 添加糖落在配料前三位：用 10 分替代 6 分
STARCH_HEAD_PENALTY = 5.0
STARCH_MARKERS = ("小麦粉", "专用小麦粉", "变性淀粉", "玉米淀粉", "预拌粉", "淀粉")
PROCESS_OILS = ("棕榈油", "猪油", "鸡油", "牛油", "精炼植物油", "植物油",
                "大豆油", "菜籽油", "食用油脂制品")
PROCESS_OIL_PENALTY, PROCESS_OIL_CAP = 2.0, 6.0
# 添加剂种数 → 扣分（0 种不加分：「没写=健康」不成立，加分只给可量化的营养项）
ADDITIVE_PENALTY = ((0, 0.0), (2, 3.0), (5, 7.0), (9, 12.0), (10 ** 9, 18.0))

# 功能性添加剂关键词（计数用，不逐个重罚）
ADDITIVE_WORDS = (
    "明胶", "卡拉胶", "黄原胶", "瓜尔胶", "果胶", "琼脂", "海藻酸钠",
    "羧甲基纤维素钠", "羟丙基二淀粉磷酸酯", "乙酰化二淀粉磷酸酯",
    "磷酸酯双淀粉", "氧化淀粉", "变性淀粉", "乙酰化二淀粉",
    "单硬脂酸甘油酯", "单,双甘油脂肪酸酯", "单，双甘油脂肪酸酯", "双甘油脂肪酸酯",
    "蔗糖脂肪酸酯", "聚甘油脂肪酸酯", "硬脂酰乳酸钠", "硬脂酰乳酸钙",
    "酪蛋白酸钠", "丙二醇脂肪酸酯",
    "三聚磷酸钠", "焦磷酸钠", "六偏磷酸钠", "磷酸氢二钠", "磷酸氢钙", "磷酸二氢钙",
    "焦磷酸二氢二钠", "碳酸氢钠", "碳酸氢铵", "硫酸铝钾", "硫酸铝铵",
    "葡萄糖酸-δ-内酯", "磷酸三钙",
    "山梨酸钾", "苯甲酸钠", "脱氢乙酸钠", "丙酸钙", "乳酸链球菌素", "亚硝酸钠",
    "特丁基对苯二酚", "BHA", "BHT",
    "柠檬黄", "日落黄", "胭脂红", "诱惑红", "亮蓝", "焦糖色", "红曲红",
    "食品用香精", "食用香精", "香精", "香兰素", "乙基麦芽酚", "谷氨酸钠",
    "呈味核苷酸二钠", "5'-呈味核苷酸二钠", "黄原胶", "乳酸钙钠", "柠檬酸钠", "柠檬酸", "DL-苹果酸",
    "二氧化硅", "β-胡萝卜素", "天然胡萝卜素", "维生素C", "D-异抗坏血酸钠",
    "木瓜蛋白酶", "蛋白酶", "酶制剂",
)
E_CODE_RE = re.compile(r"E\s?\d{3}[a-z]?", re.I)

# 兼容 v1 常量名（其它脚本/文档可能引用；v2 不再用它做扣分，改用 FORMULA_FAMILIES）
RISK_INGREDIENTS = {
    "氢化植物油": 10, "起酥油": 10, "人造奶油": 10, "植脂末": 10,
    "果葡糖浆": 6, "白砂糖": 4, "葡萄糖浆": 4, "蔗糖": 3,
    "谷氨酸钠": 3, "食用香精": 3, "山梨酸钾": 3, "苯甲酸钠": 3,
    "亚硝酸钠": 8, "甜蜜素": 6, "安赛蜜": 6, "阿斯巴甜": 6,
}
PROCESS_RISK = {
    "棕榈油": 6, "代可可脂": 6, "人造奶油": 8, "起酥油": 8, "植脂末": 8,
    "精炼植物油": 3, "植物油": 2, "大豆油": 2, "菜籽油": 2, "猪油": 4,
    "麦芽糊精": 3, "麦芽糖浆": 3, "葡萄糖浆": 3,
}


def _additive_hits(ing, additive_count=0, additives=None):
    """配料表 → (命中的添加剂词, 添加剂种数)。长词优先替换，避免「香精」重复命中。"""
    hits = list(additives or [])
    if not hits and ing:
        text = str(ing)
        for w in sorted(ADDITIVE_WORDS, key=len, reverse=True):
            if w and w in text:
                hits.append(w)
                text = text.replace(w, "")
        hits += [re.sub(r"\s", "", e).upper() for e in E_CODE_RE.findall(ing)]
        hits = list(dict.fromkeys(hits))
    explicit = additive_count if isinstance(additive_count, (int, float)) else 0
    return hits, max(int(explicit or 0), len(hits))


def _formula_dim(ing, additive_count=0, additives=None):
    """配方质量 F（0-100，基准 90）。返回 (分数, 理由列表, 添加剂种数)。"""
    if not ing:
        return 85.0, ["缺配料表，配方维度取中性值 85"], 0

    score = FORMULA_BASE
    reasons = []
    text = str(ing)
    items = _ing_items(text)
    head = "".join(items[:3])
    rest = text  # 已扣家族的词从 rest 里剔除，避免「植物油」二次计入加工油脂

    for name, pen, markers in FORMULA_FAMILIES:
        hit = [m for m in markers if m in rest]
        if not hit:
            continue
        applied = pen
        if name == "添加糖" and any(m in head for m in markers):
            applied = SUGAR_HEAD_PENALTY
            reasons.append(f"添加糖在配料前三位（扣 {applied:g} 分）")
        else:
            reasons.append(f"含{name}「{hit[0]}」（扣 {applied:g} 分）")
        score -= applied
        for m in sorted(hit, key=len, reverse=True):
            rest = rest.replace(m, "")

    # 前三位精制淀粉
    starch = [m for m in STARCH_MARKERS if m in head]
    if starch:
        score -= STARCH_HEAD_PENALTY
        reasons.append(f"前三位为精制淀粉「{starch[0]}」（扣 {STARCH_HEAD_PENALTY:g} 分）")

    # 加工油脂（家族命中后剔除，避免重复扣）
    oil_hits = []
    oil_pen = 0.0
    for m in sorted(PROCESS_OILS, key=len, reverse=True):
        if m in rest:
            oil_hits.append(m)
            oil_pen += PROCESS_OIL_PENALTY
            rest = rest.replace(m, "")
    if oil_pen:
        applied = min(oil_pen, PROCESS_OIL_CAP)
        score -= applied
        reasons.append(f"含加工油脂「{'」「'.join(oil_hits[:3])}」（扣 {applied:g} 分）")

    # 添加剂种数分档
    hits, add_n = _additive_hits(ing, additive_count, additives)
    pen = next(v for edge, v in ADDITIVE_PENALTY if add_n <= edge)
    if pen:
        score -= pen
        sample = "」「".join(hits[:3])
        reasons.append(f"添加剂 {add_n} 种「{sample}」（扣 {pen:g} 分）")

    return max(0.0, min(100.0, score)), reasons, add_n


# ============================================================
# 食品维度 3：加工程度 P（NOVA 四级）
# ============================================================
NOVA_SCORE = {1: 100.0, 2: 88.0, 3: 72.0, 4: 35.0}
NOVA_LABEL = {
    1: "NOVA1 未加工/初加工",
    2: "NOVA2 基础辅料加工",
    3: "NOVA3 传统加工（腌/酱/发酵/干制/烘焙）",
    4: "NOVA4 超加工（工业添加剂/香精/乳化/膨松）",
}
NEUTRAL_PROCESS = 70.0
INDUSTRIAL_MARKERS = (
    "香精", "色素", "着色剂", "乳化剂", "增稠剂", "膨松剂", "防腐剂", "抗结剂",
    "甜味剂", "植脂末", "氢化", "分离蛋白", "蛋白粉", "改良剂", "酶制剂",
    "卡拉胶", "黄原胶", "明胶", "磷酸盐", "三聚磷酸钠", "六偏磷酸钠",
    "呈味核苷酸", "谷氨酸钠", "味精", "亚硝酸", "特丁基对苯二酚", "山梨酸钾",
    "苯甲酸钠", "脱氢乙酸", "乳酸链球菌素", "丙酸钙", "红曲", "焦糖色",
    "二氧化硅", "复配", "预拌粉", "奶精",
)
CRAFT_MARKERS = (
    "酱腌", "腌制", "熏", "烤", "炸", "罐头", "发酵", "干制", "干坛",
    "复合调味料", "复配调味料", "酿造", "烘焙", "膨化", "熟制", "灭菌",
    "杀菌", "酒曲", "豆豉", "腐乳", "风干", "盐渍", "卤",
)


def _process_dim(ing, add_n):
    """加工程度 P（NOVA 口径）。返回 (分数, 理由列表)。"""
    if not ing:
        return NEUTRAL_PROCESS, ["缺配料表，加工维度取中性值 70"]
    text = str(ing)
    items = _ing_items(text)
    has_ind = any(m in text for m in INDUSTRIAL_MARKERS)
    has_craft = any(m in text for m in CRAFT_MARKERS)
    if add_n >= 3 or has_ind:
        nova = 4
    elif add_n >= 1 or has_craft:
        nova = 3
    elif len(items) <= 2:
        nova = 1
    elif len(items) <= 6:
        nova = 2
    else:
        nova = 3
    return NOVA_SCORE[nova], [f"{NOVA_LABEL[nova]}（{NOVA_SCORE[nova]:g} 分）"]


# ============================================================
# 食品总分
# ============================================================
W_NUTRITION, W_FORMULA, W_PROCESS = 0.40, 0.35, 0.25
INCOMPLETE_FACTOR = 0.80   # 缺一张表：整体可信度折减
INCOMPLETE_CAP = 79        # 且不得进 A 档
INCOMPLETE_MARK = "评分不完整"

# 一票封顶：加权平均会把硬伤摊薄（植脂末的 15 分扣分，能被「高纤」「NOVA2」摊回来），
# 而反式脂肪源、每日参考值级别的钠/糖属于「不该被其他项补偿」的缺陷。
TRANS_SOURCE_MARKERS = ("氢化植物油", "部分氢化", "植脂末", "起酥油", "人造奶油",
                        "植脂奶油", "代可可脂", "人造黄油")
TRANS_SOURCE_CAP = 59      # 含反式脂肪源 → 不得进 B 档
EXTREME_CAP = 50           # 钠/糖达 NRV 100% → 不得进 B 档


def score_food(nutrition=None, ingredients=None, additive_count=0, additives=None):
    """食品健康评分（纯规则，服务端唯一权威）。

    分数只取决于「每 100g 营养表 + 配料表」两项客观输入，同输入必得同分。
    缺任一张表：缺失维度取中性值、总分 ×0.80 且封顶 79，理由写明「评分不完整」，
    不允许「数据少反而分高」。
    """
    nut = nutrition or {}
    ing = (ingredients or "").strip()
    if not nut and not ing:
        return None

    n_score, n_reasons = _nutrition_dim(nut, ing)
    f_score, f_reasons, add_n = _formula_dim(ing, additive_count, additives)
    p_score, p_reasons = _process_dim(ing, add_n)

    base = W_NUTRITION * n_score + W_FORMULA * f_score + W_PROCESS * p_score
    score = base

    # 一票封顶（硬伤不许被其他维度补偿）
    caps = []
    ing_text = "、".join(_ing_items(ing))
    trans = [m for m in TRANS_SOURCE_MARKERS if m in ing_text]
    if trans:
        caps.append((TRANS_SOURCE_CAP,
                     f"含反式脂肪源「{trans[0]}」，总分封顶 {TRANS_SOURCE_CAP}"))
    na_v = _num(nut.get("sodium_mg"))
    if na_v is not None and na_v >= NRV["sodium_mg"]:
        caps.append((EXTREME_CAP,
                     f"钠 {na_v:g}mg/100g 达每日参考值 100%，总分封顶 {EXTREME_CAP}"))
    sug_v = _num(nut.get("sugar_g"))
    if sug_v is not None and sug_v >= NRV["sugar_g"] and any(m in ing_text for m in SWEET_MARKERS):
        caps.append((EXTREME_CAP,
                     f"糖 {sug_v:g}g/100g 达每日参考值 100% 且含添加糖，总分封顶 {EXTREME_CAP}"))
    if caps:
        score = min(score, min(c for c, _ in caps))

    incomplete = []
    if not nut:
        incomplete.append("营养成分表")
    if not ing:
        incomplete.append("配料表")
    head_note = ""
    if incomplete:
        score = min(score, base * INCOMPLETE_FACTOR, INCOMPLETE_CAP)
        head_note = "缺" + "、".join(incomplete) + f"，{INCOMPLETE_MARK}（×{INCOMPLETE_FACTOR:g}、上限 {INCOMPLETE_CAP}），"

    score = _cap(score, 5, 99)
    grade, level = grade_of(score)

    # 理由：维度摘要在前（便于一眼看出分从哪来），关键扣分项在后
    reasons = [f"营养 {n_score:.0f}×{W_NUTRITION:.2f} + 配方 {f_score:.0f}×{W_FORMULA:.2f} "
               f"+ 加工 {p_score:.0f}×{W_PROCESS:.2f}"]
    reasons += [r for r in n_reasons if "缺" not in r[:1]]
    reasons += f_reasons
    reasons += p_reasons
    reasons += [msg for _, msg in caps]
    if incomplete:
        reasons.insert(0, "缺" + "、".join(incomplete) + f"，{INCOMPLETE_MARK}")

    key_cuts = [r for r in reasons[2:] if "扣" in r][:4]
    summary = (f"健康评分 {score}/100（{level}）：" + head_note
               + (("、".join(key_cuts)) if key_cuts else "无明显扣分项")
               + f"；维度 营养 {n_score:.0f} / 配方 {f_score:.0f} / 加工 {p_score:.0f}。")
    return {"score": score, "level": level, "grade": grade,
            "reasons": reasons, "summary": summary}


# ============================================================
# 日化 / 通用成分评分（非食品）
# score = 0.55×成分安全S + 0.25×温和功效B + 0.20×标识完整C
# ============================================================
COSME_SAFE_BASE = 85.0
COSME_MILD_BASE = 70.0
COSME_MILD_CAP = 85.0      # 温和/功效成分最多把 B 维托到 85，不足以单靠「加了点植萃」进 A 档
W_SAFE, W_MILD, W_LABEL = 0.55, 0.25, 0.20

COSMETIC_RISK = {
    "月桂醇聚醚硫酸酯钠": {"penalty": 12, "tip": "含硫酸盐表活（SLES），清洁力强但刺激性较高，敏感头皮建议降低使用频率"},
    "月桂醇聚硫酸酯钠": {"penalty": 12, "tip": "含硫酸盐表活（SLES），清洁力强但刺激性较高，敏感头皮建议降低使用频率"},
    "月桂醇硫酸酯钠": {"penalty": 12, "tip": "含硫酸盐表活（SLS），刺激性较高，敏感头皮慎用"},
    "甲基氯异噻唑啉酮": {"penalty": 15, "tip": "含 MIT/MCIT 强致敏防腐剂，敏感人群可能引起接触性皮炎，建议避开"},
    "甲基异噻唑啉酮": {"penalty": 15, "tip": "含 MIT 强致敏防腐剂，敏感人群可能引起接触性皮炎，建议避开"},
    "椰油酰胺dea": {"penalty": 8, "tip": "含椰油酰胺DEA，有潜在致敏/刺激风险，尽量避免"},
    "椰油酰胺mea": {"penalty": 6, "tip": "含椰油酰胺MEA，可能引起刺激或致敏，敏感人群注意"},
    "水杨酸钠": {"penalty": 8, "tip": "含水杨酸盐，三岁以下儿童禁用，孕期/哺乳期慎用"},
    "水杨酸": {"penalty": 8, "tip": "含水杨酸，三岁以下儿童禁用，孕期/哺乳期慎用"},
    "苯氧乙醇": {"penalty": 5, "tip": "含苯氧乙醇（防腐剂），极少数人可能刺激"},
    "苯甲酸钠": {"penalty": 5, "tip": "含苯甲酸钠（防腐剂），敏感人群注意"},
    "山梨酸钾": {"penalty": 3, "tip": "含山梨酸钾（防腐剂），一般较温和"},
    "焦糖色": {"penalty": 2, "tip": "含焦糖色（着色剂），无护理功效，仅为外观"},
    "香精": {"penalty": 5, "tip": "含香精，敏感肌可能刺激，建议先做皮试"},
    "乙醇": {"penalty": 5, "tip": "含乙醇（酒精），干性/敏感肌可能干燥刺激"},
    "氢氧化钾": {"penalty": 15, "tip": "皂基体系（脂肪酸+氢氧化钾），pH 偏碱、清洁力强，干敏肌慎用"},
    "肉豆蔻酸": {"penalty": 6, "tip": "皂基脂肪酸成分，偏碱性清洁，屏障受损肌注意"},
    "硫酸盐": {"penalty": 10, "tip": "含硫酸盐表活，刺激性较高"},
}

COSMETIC_BONUS = {
    "月桂酰谷氨酸钠": 6, "椰油酰甲基牛磺酸钠": 6, "椰油酰甘氨酸钾": 6,
    "氨基酸": 4, "侧柏": 5, "积雪草": 4, "透明质酸": 6, "燕麦": 3,
    "泛醇": 8, "烟酰胺": 4, "神经酰胺": 8, "角蛋白": 3, "何首乌": 4,
    "生姜": 3, "人参": 3, "生育酚": 6, "甘油": 2, "尿囊素": 3,
    "葡糖苷": 4, "甜菜碱": 3,
}


def score_cosmetic(ingredients=None):
    """非食品（日化/美妆等）成分评分；无成分表返回 None。"""
    if not ingredients or not str(ingredients).strip():
        return None
    raw = str(ingredients)
    text = raw.lower()
    items = [i for i in re.split(r"[、，,;；。\n]", raw) if i.strip()]

    # S 成分安全
    safe = COSME_SAFE_BASE
    tips, matched = [], []
    for key, spec in sorted(COSMETIC_RISK.items(), key=lambda kv: len(kv[0]), reverse=True):
        if key in text and not any(key in m for m in matched):
            safe -= spec["penalty"]
            tips.append(spec["tip"])
            matched.append(key)
    safe = max(0.0, min(100.0, safe))

    # B 温和功效
    mild = COSME_MILD_BASE
    gains = [k for k in COSMETIC_BONUS if k in text]
    for k in gains:
        mild += COSMETIC_BONUS[k]
    mild = max(0.0, min(COSME_MILD_CAP, mild))

    # C 标识完整
    if len(items) >= 8 and ("微量成分" in raw or "其他微量" in raw):
        label, note = 100.0, "成分表完整（含微量成分段）"
    elif len(items) >= 5:
        label, note = 80.0, f"成分表 {len(items)} 项，未列微量成分段"
    else:
        label, note = 60.0, f"成分表仅 {len(items)} 项，信息偏简"

    score = _cap(W_SAFE * safe + W_MILD * mild + W_LABEL * label, 5, 99)
    grade, level = grade_of(score)
    reasons = [f"成分安全 {safe:.0f}×{W_SAFE:.2f} + 温和功效 {mild:.0f}×{W_MILD:.2f} "
               f"+ 标识完整 {label:.0f}×{W_LABEL:.2f}"]
    reasons += tips[:5] or ["未识别到明显高风险成分"]
    reasons.append(note)
    if gains:
        reasons.append(f"温和/功效成分：{'、'.join(gains[:5])}")
    summary = (f"成分评分 {score}/100（{level}）："
               + "、".join((tips[:2] or ["未识别到明显高风险成分"])) + "。")
    return {"score": score, "level": level, "grade": grade,
            "reasons": reasons, "summary": summary}


# ============================================================
# 分类路由（唯一入口）：同品类同一套规则
# ============================================================
FOOD_CATEGORIES = {"食物", "餐饮", "食品", "零食", "吃的"}


def score_by_category(nutrition=None, ingredients=None, category=""):
    """按品类分流到食品 / 日化评分。服务端与离线重算共用，避免两套入口算出两个分。

    历史上 recalc_health.py 直接调 score_food，导致洁面乳等非食品按食品口径打分
    （同一件商品线上 72、离线重算 63），这里收敛成唯一路由。
    """
    cat = (category or "").strip()
    if cat in FOOD_CATEGORIES:
        return score_food(nutrition, ingredients)
    return score_cosmetic(ingredients)
