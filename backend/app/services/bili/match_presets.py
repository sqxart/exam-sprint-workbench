"""内置学科 B 站分 P 匹配预设库：向后兼容五门首发课程并支持按学科继承。"""

from ...models.schemas import (
    BiliChapterBoostRule,
    BiliExclusionBoundaryRule,
    BiliMatchRules,
    BiliTopicGroupRule,
)

_MULTI_DIM_TERMS = [
    "二维随机变量", "二维离散", "二维连续", "两个随机变量", "多维随机变量",
    "联合分布", "边缘分布", "边缘密度", "条件分布", "条件密度", "x与y",
]


def _group(topic: str, synonyms_text: str) -> BiliTopicGroupRule:
    """用紧凑字符串声明一条内置主题词与同义词组。"""
    return BiliTopicGroupRule(topic=topic, synonyms=synonyms_text.split())


def _boundary(anchors_text: str, variants_text: str, reason: str = "") -> BiliExclusionBoundaryRule:
    """用紧凑字符串声明一条内置超纲排雷边界。"""
    return BiliExclusionBoundaryRule(anchors=anchors_text.split(), variants=variants_text.split(), reason=reason)


# 按学科拆分的内置默认预设：确保现有五门课零回归，同时支持任意新课独立配置。
_BUILTIN_PRESETS: dict[str, dict] = {
    "probability": {
        "slugs": ("probability-a",),
        "keywords": ("概率论", "数理统计"),
        "topic_groups": [
            _group("随机事件", "事件运算 条件概率 全概率 贝叶斯 古典概型 几何概型 伯努利"),
            _group(
                "随机变量",
                "分布律 分布函数 概率密度 离散型随机变量 连续型随机变量 概率分布 泊松分布 几何分布 超几何分布 均匀分布 指数分布 正态分布 二项分布",
            ),
            _group(
                "多维分布",
                "二维随机变量 二维离散 二维连续 联合分布 联合密度 边缘分布 边缘密度 条件分布 条件密度 极大极小 卷积 两个随机变量 x与y",
            ),
            _group("商的分布", "商分布 连续型商分布"),
            _group("一致性", "一致估计量 相合性"),
            _group("数字特征", "数学期望 期望 方差 协方差 相关系数 协方差矩阵"),
            _group("大数定律", "中心极限定理 切比雪夫 切比雪夫不等式"),
            _group("抽样分布", "统计量 卡方分布 t分布 f分布 三大分布 三大抽样分布 样本方差 样本均值 分位数"),
            _group("点估计", "参数估计 矩估计 距估计 极大似然 最大似然 无偏性 有效性 估计量的评价标准 评价标准"),
            _group("置信区间", "区间估计 置信限"),
            _group("假设检验", "显著性检验 原假设 备择假设 单边检验 单侧检验 单尾检验 双边检验 双侧检验 两类错误 拒绝域"),
            _group("方差分析", "方差分解"),
            _group("回归分析", "回归系数"),
        ],
        "exclusion_boundaries": [
            _boundary("商分布 商的分布", "商的分布 商分布 之商的分布 x/y √(x²+y²) 半径变量"),
            _boundary("一致性", "一致性 一致估计 相合性"),
            _boundary(
                "双总体 方差分析 回归分析",
                "双总体 两个正态总体 方差分析 回归分析 方差分解 回归系数 方差的差异性 均值的差异性 均值差 均值之差 方差比 方差之比",
            ),
        ],
        "chapter_boosts": [
            BiliChapterBoostRule(
                chapter_include=["数字特征"], title_any=["数字特征", "函数的期望", "数学期望"], bonus=8.0,
            ),
            BiliChapterBoostRule(
                chapter_include=["多维分布"], title_any=list(_MULTI_DIM_TERMS), title_exclude=["函数的期望"], bonus=6.0,
            ),
            BiliChapterBoostRule(
                chapter_include=["随机变量"],
                chapter_exclude=["多维", "数字"],
                title_any=["概率分布"],
                title_exclude=list(_MULTI_DIM_TERMS),
                bonus=3.0,
            ),
        ],
        "noise_terms": ["max", "min"],
    },
    "physics": {
        "slugs": ("physics-a2",),
        "keywords": ("大学物理", "电磁学"),
        "topic_groups": [
            _group("静电场", "库仑定律 电场强度 高斯定理 高斯定律 电通量"),
            _group("电势", "电势差 等势面 电位"),
            _group("电容器", "电容 导体 电介质 静电平衡"),
            _group("稳恒磁场", "恒定磁场 毕奥萨伐尔 安培环路 磁感应强度"),
            _group("洛伦兹力", "洛仑兹力 安培力"),
            _group("电磁感应", "法拉第 楞次定律 动生电动势 感生电动势"),
            _group("麦克斯韦", "位移电流 电磁波"),
            _group("力学", "刚体力学 刚体 质点运动学 动量守恒 牛顿运动定律"),
            _group("热学", "热力学 理想气体 气体动理论 卡诺循环"),
            _group("光学", "波动光学 干涉衍射 干涉 衍射 偏振"),
            _group("量子", "量子力学 光电效应 波粒二象性"),
        ],
        "exclusion_boundaries": [
            _boundary("力学 刚体", "刚体 质点力学 质点运动 动量守恒 牛顿力学 转动惯量"),
            _boundary("热学 热力学", "热学 热力学 理想气体 气体动理论 卡诺循环"),
            _boundary("光学 干涉 衍射", "波动光学 几何光学 光学 干涉 衍射 偏振"),
            _boundary("量子", "量子 波粒二象性 光电效应"),
        ],
        "chapter_boosts": [],
        "noise_terms": [],
    },
    "marxism": {
        "slugs": ("marxism-basic",),
        "keywords": ("马克思主义", "马原"),
        "topic_groups": [
            _group("马克思主义基本立场", "人民立场"),
            _group("物质观", "意识观 物质与意识 物质和意识 世界的物质性"),
            _group("唯物辩证法", "对立统一 矛盾分析法 质量互变 否定之否定"),
            _group("实践", "认识论 真理观 真理标准 认识运动"),
            _group("价值评价", "价值尺度 真善"),
            _group("唯物史观", "历史唯物主义 社会基本矛盾 生产力与生产关系 人类社会及其发展 社会存在 社会形态"),
            _group("商品经济", "劳动价值论 劳动二重性"),
            _group("剩余价值", "资本主义本质 资本主义的本质"),
            _group("垄断资本主义", "国家垄断 资本主义的发展"),
            _group("科学社会主义", "共产主义 社会主义的发展"),
            _group("美学", "审美"),
        ],
        "exclusion_boundaries": [_boundary("美学 审美", "美学 审美")],
        "chapter_boosts": [],
        "noise_terms": [],
    },
    "discrete_math": {
        "slugs": ("discrete-math",),
        "keywords": ("离散数学",),
        "topic_groups": [
            _group("命题逻辑", "命题演算 命题符号化 真值表 主范式 数理逻辑"),
            _group("一阶逻辑", "谓词逻辑 量词"),
            _group("集合代数", "集合论 集合运算 幂集 集合"),
            _group("二元关系", "关系性质 关系运算 闭包 偏序 等价关系 哈斯图"),
            _group("图论", "图着色 平面图 二分图 生成树 欧拉图"),
            _group("代数系统", "代数结构 群环域 半群 幺半群 群论 环论 域论"),
        ],
        "exclusion_boundaries": [_boundary("代数系统 代数结构", "代数系统 代数结构 群环域 半群 幺半群 群论 环论 域论")],
        "chapter_boosts": [],
        "noise_terms": [],
    },
    "numerical_methods": {
        "slugs": ("numerical-methods",),
        "keywords": ("数值分析", "数值计算", "计算方法"),
        "topic_groups": [
            _group("误差", "有效数字 舍入误差"),
            _group("非线性方程", "方程求根 牛顿法 二分法"),
            _group("线性方程组", "高斯消去 矩阵分解 lu分解"),
            _group("插值", "差商 拉格朗日 牛顿插值"),
            _group("拟合", "最小二乘"),
            _group("数值积分", "求积 龙贝格 辛普森"),
            _group("常微分方程", "欧拉法 欧拉公式 龙格库塔"),
            _group("上机", "编程 matlab 程序设计"),
        ],
        "exclusion_boundaries": [_boundary("上机 编程 matlab", "上机 编程 matlab 程序设计")],
        "chapter_boosts": [],
        "noise_terms": [],
    },
}


def builtin_topic_lines() -> list[str]:
    """按原始顺序展开所有内置主题词行，供兼容常量与全局兜底复用。"""
    return [
        " ".join([group.topic, *group.synonyms])
        for preset in _BUILTIN_PRESETS.values()
        for group in preset["topic_groups"]
    ]


def builtin_boundary_pairs() -> list[tuple[str, str]]:
    """按原始顺序展开所有内置排雷边界二元组，供兼容常量复用。"""
    return [
        (" ".join(item.anchors), " ".join(item.variants))
        for preset in _BUILTIN_PRESETS.values()
        for item in preset["exclusion_boundaries"]
    ]


def default_global_match_rules() -> BiliMatchRules:
    """合并全部内置学科预设，兼容未显式传入规则对象的纯函数匹配调用。"""
    topic_groups: list[BiliTopicGroupRule] = []
    boundaries: list[BiliExclusionBoundaryRule] = []
    boosts: list[BiliChapterBoostRule] = []
    noise: list[str] = []
    for preset in _BUILTIN_PRESETS.values():
        topic_groups.extend(item.model_copy(deep=True) for item in preset["topic_groups"])
        boundaries.extend(item.model_copy(deep=True) for item in preset["exclusion_boundaries"])
        boosts.extend(item.model_copy(deep=True) for item in preset["chapter_boosts"])
        for term in preset["noise_terms"]:
            if term not in noise:
                noise.append(term)
    return BiliMatchRules(
        topic_groups=topic_groups,
        exclusion_boundaries=boundaries,
        chapter_boosts=boosts,
        noise_terms=noise,
        use_builtin_defaults=True,
        is_customized=False,
        preset_id="global",
    )


def detect_preset_id(slug: str, course_name: str = "", short_name: str = "") -> str:
    """根据课程标识或规范化课程名匹配最贴近的内置学科预设。"""
    for preset_id, preset in _BUILTIN_PRESETS.items():
        if slug in preset["slugs"]:
            return preset_id
    combined = f"{course_name} {short_name}".strip()
    for preset_id, preset in _BUILTIN_PRESETS.items():
        if any(keyword in combined for keyword in preset["keywords"]):
            return preset_id
    return ""


def default_course_match_rules(slug: str, course_name: str = "", short_name: str = "") -> BiliMatchRules:
    """返回指定课程的默认初始规则；非内置学科返回空白规则并开启通用内置兜底。"""
    preset_id = detect_preset_id(slug, course_name, short_name)
    if not preset_id:
        return BiliMatchRules(use_builtin_defaults=True, is_customized=False, preset_id="")
    preset = _BUILTIN_PRESETS[preset_id]
    return BiliMatchRules(
        topic_groups=[item.model_copy(deep=True) for item in preset["topic_groups"]],
        exclusion_boundaries=[item.model_copy(deep=True) for item in preset["exclusion_boundaries"]],
        chapter_boosts=[item.model_copy(deep=True) for item in preset["chapter_boosts"]],
        noise_terms=list(preset["noise_terms"]),
        use_builtin_defaults=True,
        is_customized=False,
        preset_id=preset_id,
    )
