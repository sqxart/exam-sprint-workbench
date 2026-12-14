"""从课堂回放、教师课件和复习材料建立五门典型高校课程的本地档案。"""

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection

from ..config import READONLY_REPLAY_ROOT
from ..database import get_connection, init_db
from ..models.schemas import OfflineProfilePatchRequest, SyllabusStatus
from .ingestion import _apply_patch, extract_text_from_file, located_lines, scan_and_ingest_course
from .mirror import sync_course_mirror


@dataclass(frozen=True)
class _Reference:
    """用相对文件名及原文短句定位证据；课件图片可使用页内定位。"""

    file: str
    excerpt: str
    locator: str = ""


@dataclass(frozen=True)
class _Chapter:
    """一条课程专属学习路径，分号用于分隔同一栏目里的多个条目。"""

    code: str
    title: str
    hours: float
    importance: int
    points: str
    patterns: str
    prerequisites: str
    derivations: str
    extensions: str
    references: tuple[_Reference, ...] = ()
    status: SyllabusStatus = "core"
    reason: str = ""


PROBABILITY = (
    _Chapter("Ch1", "随机事件与概率", 2, 4, "事件运算；条件概率、独立性与贝叶斯公式",
             "用全概率公式分解事件；从文字条件写出条件概率", "集合运算与计数原理",
             "从交事件概率推导乘法公式和贝叶斯公式", "比较有放回与无放回抽样"),
    _Chapter("Ch2", "随机变量及其分布", 3, 4, "分布律、密度与分布函数；二项、指数和正态分布",
             "由密度求区间概率；按试验条件选择分布", "函数积分与事件概率",
             "从累积概率得到分布函数并求导还原密度", "用分布函数法处理分段变换"),
    _Chapter("Ch3", "多维分布、和与极大极小", 4, 5, "联合与边缘分布；和的卷积；极大值与极小值分布",
             "画积分区域求和的密度；由独立性求最大值或最小值分布", "分布函数；独立随机变量",
             "先写极值事件，再将交事件概率写成乘积", "改变独立条件，检查乘积公式何时失效"),
    _Chapter("Ch3-X", "连续型商分布与 √(X²+Y²) 的分布", 2.5, 1,
             "商的取值范围；半径变量的事件区域", "用二维积分求商或半径的分布",
             "二重积分与雅可比行列式", "将半径约束变为圆盘上的联合密度积分",
             "比较圆对称分布与非圆对称分布",
             status="excluded", reason="冲刺预设默认跳过该拓展分布专题，可按本校考纲调整。"),
    _Chapter("Ch4", "数字特征与协方差", 2.5, 4, "期望和方差；协方差、相关系数",
             "求线性组合的方差；由联合分布计算相关系数", "一维和多维分布",
             "展开中心化乘积得到协方差的计算式", "构造不相关但不独立的随机变量"),
    _Chapter("Ch5", "大数定律与中心极限定理", 2, 3, "样本均值的概率收敛；独立同分布和的标准化",
             "用正态近似估计随机和的尾概率", "均值与方差；正态分布函数",
             "用切比雪夫不等式控制样本均值的偏差", "比较小样本与大样本的正态近似误差"),
    _Chapter("Ch6", "样本、统计量与抽样分布", 2.5, 4, "简单随机样本；卡方、t、F 分布及自由度",
             "从标准正态样本构造卡方统计量", "正态变量的标准化；变量独立性",
             "由独立标准正态平方和构造卡方分布，再构造 t 统计量", "比较总体方差已知与未知时的标准化方式"),
    _Chapter("Ch7", "参数的点估计", 2.5, 4, "矩估计；极大似然；无偏性",
             "从样本矩解参数；判断似然最大值是否落在参数边界", "样本矩；独立样本联合密度",
             "由独立性写似然函数并在参数可行域内最大化", "比较同一参数的矩估计与极大似然估计"),
    _Chapter("Ch7-7.2", "7.2 估计量的一致性", 1.5, 1, "依概率收敛；一致估计量",
             "由依概率收敛定义判断一致性", "大数定律与概率不等式",
             "由均方误差趋零推出依概率收敛", "比较无偏性和一致性的反例",
             status="excluded", reason="冲刺预设默认跳过估计量一致性专题，可按本校考纲调整。"),
    _Chapter("Ch7-7.3-7.4", "7.3–7.4 单正态总体的双侧置信区间", 3, 5,
             "均值与方差的枢轴量；双侧分位点", "根据方差是否已知选择 Z 或 t 区间；构造方差的卡方区间",
             "抽样分布和分位数", "从枢轴量的双侧概率不等式反解未知参数", "比较置信水平、样本量对区间宽度的影响"),
    _Chapter("Ch8", "单正态总体的假设检验", 3, 5, "原假设与备择假设；显著性水平和拒绝域",
             "写出检验统计量、临界值与统计结论", "正态抽样分布；分位点",
             "在原假设下确定统计量分布，由第一类错误概率定拒绝域", "比较双侧检验与双侧置信区间"),
    _Chapter("Ch8-X", "双总体复杂检验与方差、回归分析", 4, 1, "双总体均值差；方差分解；回归系数检验",
             "构造双总体比较统计量；解释回归方差分析表", "单总体检验；独立样本",
             "由平方和分解引出 F 检验", "分析配对样本和独立样本的建模差异",
             status="excluded", reason="冲刺预设默认聚焦单正态总体检验，可按本校考纲展开双总体与回归专题。"),
)


PHYSICS = (
    _Chapter("E1", "静电场与高斯定理", 3, 5, "电场通量；球、柱、平面对称性；一维积分",
             "选高斯面求场强；根据对称性判场的方向", "库仑定律；面积矢量",
             "由对称性提出积分中不变的场强，再用包围电荷求解", "比较实心球、空心球和球壳的分段场强"),
    _Chapter("E2", "电势与场强计算", 2.5, 4, "电势差；电势叠加；等势面与场强",
             "积分求两点电势差；由电势分布反求场强", "静电力做功；标量叠加",
             "从单位正电荷的势能差得到电势差与线积分的关系", "对比同一均匀带电圆环轴线上的电势与场强"),
    _Chapter("E3", "静电场中的导体、电介质与电容器", 3.5, 5, "静电平衡；电介质极化；电容与电场能",
             "求球形或平板电容器电容；判断断电或恒压插入介质的变化", "高斯定理；电势差",
             "给定极板电荷，由场强积分出电压，再取电荷与电压之比", "讨论分层介质的等效电容"),
    _Chapter("M1", "稳恒磁场、毕奥–萨伐尔定律与安培环路定理", 3, 5,
             "载流有限直段与圆弧；磁场叠加；安培环路定理",
             "分段求圆心处磁场；沿对称回路求磁感应强度", "电流元；叉乘与右手定则",
             "从电流元的贡献积分得到圆弧中心磁场，再与直导线分量叠加", "比较有限直段与无限长导线的极限"),
    _Chapter("M2", "磁场对电流与运动电荷的作用", 2.5, 4, "安培力；洛伦兹力；带电粒子圆周运动",
             "判断受力方向并求轨道半径；积分求导线受力", "向心力；叉乘",
             "把洛伦兹力分解为垂直与平行速度分量，建立螺旋运动模型", "分析速度选择器中电场与磁场的配合"),
    _Chapter("M3", "磁介质", 2, 4, "磁化强度；磁场强度 H；介质磁导率",
             "根据磁化方向区分顺磁与抗磁；求有介质的螺线管内磁场", "安培环路定理；磁矩",
             "区分磁化电流与自由电流，引入 H 表示自由电流的环量", "比较线性磁介质与铁磁材料的磁滞"),
    _Chapter("M4", "电磁感应与法拉第定律", 3, 5, "磁通量变化率；楞次定律；动生电动势",
             "由面积或磁场随时间变化求感应电动势；判断感应电流方向", "磁通量；回路方向",
             "从回路磁通量随时间变化得到感应电动势并用楞次定律判号", "移动线框穿过非均匀磁场时比较两种算法"),
    _Chapter("M5", "麦克斯韦方程与电磁波概念", 1.5, 2, "位移电流；电磁波传播",
             "辨认四个积分方程描述的物理来源", "磁通量；电磁感应",
             "由充电电容器的两种选面解释位移电流项", "用波的传播方向判定电场与磁场的相对方向",
             status="low_freq"),
    _Chapter("X", "力学、热学、光学与量子专题", 8, 1, "力学与热学模型；波动光学和量子现象",
             "比较经典与量子模型的适用条件", "能量守恒；波与粒子",
             "从电磁波的经典传播讨论物质与辐射交换能量的限制", "自选双缝干涉或光电效应作体系拓展",
             status="excluded", reason="本预设聚焦电磁学核心模块，其余专题可在伴学模式按需展开。"),
)


MARXISM = (
    _Chapter("Intro", "导论与马克思主义基本立场", 2, 4, "人民立场；实践观点；科学性与革命性",
             "辨析材料中的立场、观点与方法", "世界观与方法论",
             "从理论来源和实践需要解释马克思主义的形成", "用同一社会现象比较不同立场的解释"),
    _Chapter("P1", "物质观与意识观", 2.5, 4, "物质的客观实在性；意识的能动作用",
             "材料辨析物质决定意识与意识的反作用", "哲学基本问题",
             "从意识产生的自然与社会条件说明其物质基础", "辨析人工智能输出与人的意识活动"),
    _Chapter("P2", "唯物辩证法三大规律", 3, 5, "对立统一；质量互变；否定之否定",
             "用矛盾分析法解释材料；区分量变与质变", "联系与发展；辩证否定",
             "从矛盾双方的统一与斗争说明事物发展的动力", "比较改革过程中的渐进积累与阶段跃迁"),
    _Chapter("P3", "实践、认识与真理观", 3, 5, "实践的客观实在性；真理的客观性、绝对性与相对性",
             "论证实践是检验真理的唯一标准；辨析真理两种性质", "主体与客体；感性认识与理性认识",
             "从实践的结构、过程和结果说明其客观实在性", "用科学理论修正的案例说明真理的发展"),
    _Chapter("P4", "价值评价与真善统一", 2, 4, "价值评价的主体尺度；真理尺度与价值尺度",
             "辨析符合事实与符合主体需要的区别", "实践；真理的客观性",
             "从实践目的和客观规律说明真理尺度与价值尺度的统一", "讨论技术决策中的事实依据与价值评价"),
    _Chapter("H1", "唯物史观与社会基本矛盾", 3, 5, "生产力与生产关系；经济基础与上层建筑",
             "分析制度变迁的物质根源；判断社会存在与社会意识", "物质资料生产；社会结构",
             "从生产方式内部矛盾说明两对基本矛盾的联系", "用技术演变案例区分直接原因和制度条件"),
    _Chapter("E1", "商品经济与劳动价值论", 2.5, 4, "使用价值与价值；劳动二重性；社会必要劳动时间",
             "解释劳动生产率变化对单位商品价值量的影响", "交换与分工",
             "从商品二因素追溯具体劳动与抽象劳动的区别", "分析企业提高个别劳动生产率的经济后果"),
    _Chapter("E2", "剩余价值与资本主义本质", 3, 5, "劳动力商品；必要劳动时间与剩余劳动时间",
             "解释等价交换条件下剩余价值的形成；计算剩余价值率", "商品价值；货币转化为资本",
             "从劳动力商品的价值与使用价值说明增殖的来源", "比较绝对剩余价值与相对剩余价值的生产"),
    _Chapter("E3", "资本主义民主制度与当代垄断变化", 1.5, 2, "资本主义政治制度；国家垄断资本主义",
             "用所有制关系解释政治法律形式和垄断变化", "资本积累；生产集中",
             "由生产集中讨论垄断组织与国家干预的历史联系", "比较自由竞争与垄断条件下的竞争形式",
             status="low_freq"),
    _Chapter("S1", "社会主义与共产主义", 1.5, 2, "社会主义发展的历史条件；共产主义社会特征",
             "从生产力与人的发展说明历史趋势", "社会基本矛盾；科学社会主义",
             "由资本主义基本矛盾讨论社会制度变革的条件", "辨析远大理想与现实运动的关系",
             status="low_freq"),
    _Chapter("X", "美学价值专题与拓展阅读", 2.5, 1, "审美判断；经典文本的美学讨论",
             "比较真、善、美三类评价的对象", "价值评价与主体尺度",
             "从审美经验分析感性判断与道德判断的不同条件", "选读美学文本并与价值评价理论对照",
             status="excluded", reason="冲刺预设默认跳过美学拓展专题，可按本校教学要求调整。"),
)


DISCRETE = (
    _Chapter("Ch1-3", "命题逻辑与推理", 4, 5, "命题符号化；等值演算；推理规则",
             "真值表判定；用等值式化简并证明推理有效", "命题与联结词",
             "从真值表解释蕴含与归谬规则", "比较演绎证明和反例法"),
    _Chapter("Ch4-5", "一阶逻辑", 3, 5, "谓词与量词；约束变元；一阶推理",
             "将自然语言翻译为量词公式；量词否定", "命题等值式",
             "从论域和赋值说明量词对偶", "比较交换量词前后的真值"),
    _Chapter("Ch6", "集合代数", 2, 4, "集合运算；幂集；集合恒等式",
             "用元素法证明集合等式", "逻辑联结词", "从隶属关系推导集合的德摩根律",
             "比较集合等式和对应命题公式"),
    _Chapter("Ch7", "二元关系、闭包与偏序", 3, 5, "关系性质；传递闭包；哈斯图",
             "计算闭包；从哈斯图辨认极值元", "笛卡尔积与集合",
             "从关系合成解释传递闭包", "比较偏序与等价关系"),
    _Chapter("Ch14-17", "图论与树", 3, 2, "欧拉图；生成树；图着色",
             "判定欧拉回路；用 Kruskal 求最小生成树", "顶点、边与连通性",
             "从连通且无圈推出树的边数", "比较不同边权下的生成树",
             status="low_freq"),
)


NUMERICAL = (
    _Chapter("Ch1", "误差与有效数字", 2, 3, "舍入误差；消去误差", "改写算式减少相近数相减",
             "浮点表示", "由扰动的相对变化推导误差放大倍数", "对比代数等价的计算顺序"),
    _Chapter("Ch2", "非线性方程求根", 3, 5, "二分法；牛顿法；终止条件",
             "写出迭代格式和停止准则", "中值定理与导数", "由切线方程推出牛顿迭代",
             "比较重根与单根的收敛速度"),
    _Chapter("Ch3", "线性方程组的数值解法", 4, 5, "LU 分解；迭代矩阵与谱半径",
             "矩阵分解求解；比较迭代格式的收敛性", "矩阵乘法和特征值",
             "写出误差递推说明谱半径如何控制收敛", "构造收敛速度不同的迭代矩阵"),
    _Chapter("Ch4-5", "插值与拟合", 3, 4, "牛顿插值；差商；最小二乘拟合",
             "构造插值多项式；计算插值余项", "多项式与导数", "用逐次添加节点推导差商形式",
             "比较插值和拟合对数据扰动的反应"),
    _Chapter("Ch6", "数值积分与微分", 3, 5, "复化求积；龙贝格公式；高斯求积",
             "判断代数精度；填写龙贝格递推表", "插值多项式与定积分",
             "对线性插值多项式积分得到梯形公式", "对比逐步二分区间时的误差"),
    _Chapter("Ch7", "常微分方程数值解", 2, 4, "欧拉公式；改进欧拉公式",
             "手算预测和校正步骤", "初值问题与导数", "从积分方程构造预测校正格式",
             "改变步长观察误差"),
    _Chapter("X", "上机编程题", 2, 1, "算法实现与调试", "编程实现迭代求解",
             "循环与终止条件", "将手算迭代写成循环", "比较程序误差和手算误差",
             status="excluded", reason="冲刺预设默认聚焦笔试手算题型，可按本校考核方式开启。"),
)


_COURSES = (
    ("probability-a", "概率论与数理统计A", "概率论", "2026-12-15", PROBABILITY,
     dict(exam_format="闭卷笔试", calculator_policy="不用计算器",
          grading="平时 40%，期末 60%")),
    ("physics-a2", "大学物理AII", "大物", "", PHYSICS, {}),
    ("marxism-basic", "马克思主义基本原理", "马原", "2026-12-24", MARXISM, {}),
    ("discrete-math", "离散数学", "离散", "2026-11-24", DISCRETE,
     dict(status="completed", exam_format="闭卷", grading="平时 40%，期末 60%")),
    ("numerical-methods", "数值计算方法", "数值", "2026-11-13", NUMERICAL,
     dict(status="completed", exam_format="线下笔试", calculator_policy="允许携带计算器")),
)

_EXAM_REFERENCES: dict[str, tuple[_Reference, ...]] = {}


def _source_dirs(root: Path, name: str) -> tuple[dict[str, Path], list[Path]]:
    """定位课件、课外转写及共享目录下属于本课的子目录。"""
    primary = next((p for p in sorted(root.glob(name + "*")) if p.is_dir()), root / name)
    asr = next((p / name for p in sorted(root.glob("音频*")) if (p / name).is_dir()), root / "音频（课堂转写稿txt）" / name)
    paths = [primary, asr]
    for prefix in ("备考", "学习通资料"):
        paths.extend(p / name for p in sorted(root.glob(prefix + "*")))
    return {"根": root, "课程": primary, "转写": asr}, [p for p in paths if p.is_dir()]


def _references(refs, folders, text_cache) -> list[dict]:
    """将已有摘录定位到真实文件，文本引文须逐行命中，图片使用既有定位。"""
    items = []
    for ref in refs:
        group, relative = ref.file.split("/", 1)
        path = folders[group] / relative
        if not path.is_file():
            continue
        kind = {"转写": "asr", "课程": "markdown", "根": "markdown"}[group]
        locator = ref.locator
        if locator:
            kind = "slide"
        else:
            if path not in text_cache:
                text, _ = extract_text_from_file(path)
                text_cache[path] = list(located_lines(text, kind))
            locator = next((loc for loc, line in text_cache[path] if ref.excerpt in line), "")
        if locator:
            items.append(dict(source_type=kind, source_file=str(path.resolve()), locator=locator, quote=ref.excerpt))
    return items


def seed_real_courses(conn: Connection, replay_root: Path | None = None, *, missing_only: bool = False) -> list[str]:
    """启动时仅补建缺课，显式刷新时仍可更新既有档案与新增资料。"""
    existing = {row[0] for row in conn.execute("SELECT slug FROM courses")} if missing_only else set()
    pending = [course for course in _COURSES if course[0] not in existing]
    if not pending:
        return []
    root = (replay_root if replay_root is not None else READONLY_REPLAY_ROOT).resolve()
    manifest = next(iter(sorted(root.glob("视频直链清单*.txt"))), None)
    seeded = []
    for slug, name, short, exam_date, definitions, details in pending:
        folders, paths = _source_dirs(root, name)
        text_cache = {}
        chapters = [
            dict(chapter_code=c.code, title=c.title, sort_order=order, importance=c.importance,
                 syllabus_status=c.status, estimated_hours=c.hours, exclusion_reason=c.reason,
                 key_points=c.points.split("；"), question_patterns=c.patterns.split("；"),
                 deep_prerequisites=c.prerequisites.split("；"), deep_derivations=c.derivations.split("；"),
                 deep_extensions=c.extensions.split("；"), evidence_items=_references(c.references, folders, text_cache))
            for order, c in enumerate(definitions, 1)
        ]
        metadata = dict(name=name, short_name=short, **details)
        if exam_date:
            metadata["exam_date"] = exam_date
        patch = OfflineProfilePatchRequest(
            course=metadata, chapters=chapters,
            evidence_items=_references(_EXAM_REFERENCES.get(slug, ()), folders, text_cache),
        )
        with conn:
            inserted = conn.execute("INSERT INTO courses(slug, name) VALUES (?, ?) ON CONFLICT(slug) DO NOTHING",
                                    (slug, name))
            if missing_only and not inserted.rowcount:
                continue
            _apply_patch(conn, slug, patch)
        if paths or manifest:
            result = scan_and_ingest_course(conn, slug, paths, manifest)
            if result.errors:
                raise OSError(f"{name} 部分资料未能读取：" + "、".join(result.errors))
        else:
            sync_course_mirror(conn, slug)
        seeded.append(slug)
    return seeded


if __name__ == "__main__":
    with closing(get_connection(init_db())) as connection:
        for course_slug in seed_real_courses(connection):
            print(course_slug)
