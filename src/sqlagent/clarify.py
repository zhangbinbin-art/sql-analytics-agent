# -*- coding: utf-8 -*-
"""歧义检测：生成 SQL 之前，先判断这个问题是否缺了「不问就一定答错」的关键约束。

设计原则：**只问真正会改变结果的歧义**，不做礼貌性追问。
每多问一次，用户就多一次点击；问错了比不问更烦人。
所以「metadata 里已经写死默认口径」的东西不问（例如退款率默认按单量），
只问那些文档里没定义、模型只能靠猜的。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .schema import Catalog

# 出现这些词，说明用户已经指明了口径
_REFUND_QUALIFIERS = ("金额", "单量", "笔数", "订单数", "占比", "比例")
_THRESHOLD_WORDS = ("大于", "超过", "不低于", "至少", "介于", "以上", "以下", "美元", "阈值")

_DIMENSION_WORDS = (
    "站点", "国家", "地区", "区域", "渠道", "类目", "品类", "商品", "品牌",
    "会员", "等级", "支付方式", "承运商", "承运", "年龄", "每月", "每个月", "按月",
    "各月", "月度", "每日", "按天", "年度", "季度", "每周", "按周", "同比", "环比",
    "用户", "客户", "买家", "汇总", "不拆分",
)

_TIME_MONTH_TOKENS = ("本月", "这个月", "当月")
_YEAR_WORDS = ("今年", "去年", "前年", "本年", "上年")
_PROMO_WORDS = ("黑五", "双11", "双十一", "618", "prime day", "网一")
_VAGUE_SEGMENTS = ("高价值", "优质", "活跃", "核心客户", "大客户", "头部")

# 规则 3 用的「整句只剩一个指标名」判定
_NOISE = re.compile(
    r"(20\d{2}|本月|这个月|当月|上个月|上月|今年|去年|今天|昨天|"
    r"年|月|日|是多少|有多少|多少|分别|的|和|与|，|,|？|\?|（|）|\(|\)|\s)")
_BARE_METRICS = ("销售额", "gmv", "订单数", "客单价", "销量", "成交额", "流水",
                 "房费收入", "房费", "收入", "营收", "入住率")
# 规则 3 的第二个开关：只有出现相对时间词，才说明歧义来自时间边界
_RELATIVE_TIME = ("上个月", "上月", "本月", "这个月", "当月", "最近", "今年", "去年", "昨天", "今天", "本周", "上周")


def _is_bare_metric(question: str) -> bool:
    """例如「上个月的销售额是多少」——去掉时间和疑问词后，整句只剩指标名。"""
    core = _NOISE.sub("", question).lower()
    return core in _BARE_METRICS

DATA_START = "2025-01-01"
DATA_END = "2026-11-27"


@dataclass(frozen=True)
class Option:
    label: str      # 按钮上显示的文字
    append: str     # 选中后追加到原问题后面，用于消歧


@dataclass
class Clarification:
    topic: str
    question: str
    options: list[Option] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "topic": self.topic,
            "question": self.question,
            "options": [{"label": o.label, "append": o.append} for o in self.options],
        }


def _has_any(text: str, words: tuple[str, ...]) -> bool:
    return any(w in text for w in words)


def _metrics_in(question: str, catalog: Catalog) -> list:
    lowered = question.lower()
    return [m for m in catalog.metrics
            if any(alias.lower() in lowered for alias in m.aliases)]




# ---------------------------------------------------------------------------
# 结构化澄清：先看 schema + 口径配置，判断"缺什么"是否真的必须问
# ---------------------------------------------------------------------------

_NUMBER_WORDS = ("多少", "几", "合计", "总数", "一共", "总计", "是多少")
# 常见的指标词：出现这些词就不算"没说指标"，不追问
_METRIC_WORDS = ("金额", "收入", "营收", "销量", "订单", "客单", "退款", "优惠", "折扣",
                 "间夜", "件数", "数量", "人数", "用户数", "占比", "率")


def structural(question: str, catalog: Catalog) -> Clarification | None:
    """基于 schema 的结构化校验；只返回「必须澄清」的情形。

    可选补充（比如没指定拆分维度）不追问——默认给总数，用户不满意再补。
    """
    metrics = catalog.match_metrics(question)
    wants_number = any(word in question for word in _NUMBER_WORDS)
    mentions_table = any(table.name.lower() in question.lower()
                         for table in catalog.tables.values())
    mentions_column = any(column.name.lower() in question.lower()
                          for table in catalog.tables.values()
                          for column in table.columns)
    mentions_metric_word = any(word in question for word in _METRIC_WORDS)

    # 必须澄清：问了一个数值，但既没说指标，也没提任何表/列
    if (wants_number and not metrics and not mentions_table
            and not mentions_column and not mentions_metric_word):
        options = [Option(m.name, f"（统计 {m.name}）") for m in catalog.metrics[:3]]
        if options:
            return Clarification(
                topic="metric",
                question="你想看哪个指标？",
                options=options,
            )
    return None


def optional_hints(question: str, catalog: Catalog) -> list[str]:
    """可选补充项：不追问，只作为提示返回。"""
    hints = []
    if not any(word in question for word in ("各", "按", "分别", "分", "每")):
        hints.append("未指定拆分维度，默认给总数")
    if not any(word in question.lower() for word in ("年", "月", "季", "周", "日期", "today")):
        hints.append("未指定时间范围，默认按全量数据")
    return hints


def detect(question: str, catalog: Catalog) -> Clarification | None:
    q = question.strip()
    lowered = q.lower()
    hit = _metrics_in(q, catalog)

    # ---- 规则 1：退款率口径（仅在整句只问退款率时才问；已有多指标时按文档默认走）----
    # 只有当 metadata 明确标注「退款率」有歧义时才追问；
    # 已经写死金额口径的库（如 shop_q3）不该再问
    refund_metric = next((m for m in hit if m.name == "退款率"), None)
    if (refund_metric is not None and refund_metric.ambiguous
            and len(hit) == 1 and not _has_any(q, _REFUND_QUALIFIERS)):
        return Clarification(
            topic="metric",
            question="「退款率」有两种常见口径，结果差别不小，你要哪一种？",
            options=[
                Option("按单量：退款订单数 / 支付订单数", "（退款率按单量口径计算）"),
                Option("按金额：退款金额 / 销售额", "（退款率按金额口径计算）"),
            ],
        )

    # ---- 规则 1b：退款排行榜口径（"退款最多" 没说是比笔数还是比金额）----
    # 只有问「退款金额/笔数谁最多」才需要澄清；问「退款率」时口径已在 metadata 里定义
    if ("退款" in q and "退款率" not in q
            and any(w in q for w in ("最多", "最高", "最大"))
            and not _has_any(q, _REFUND_QUALIFIERS)):
        return Clarification(
            topic="metric",
            question="「退款最多」是按笔数算还是按金额算？",
            options=[
                Option("按退款笔数", "（按退款笔数排序）"),
                Option("按退款金额（折算美元）", "（按退款金额排序）"),
            ],
        )

    data_end = getattr(catalog, "data_end", "") or DATA_END
    # ---- 规则 2：时间边界不清（本月撞上数据截止日）----
    if _has_any(q, _TIME_MONTH_TOKENS) and not re.search(r"20\d{2}", q):
        return Clarification(
            topic="time",
            question=f"数据只到 {data_end}，「本月」按哪天算？",
            options=[
                Option(f"截至 {data_end}（当月部分数据）", f"（统计区间起至 {data_end}）"),
                Option("上一个完整月（2026 年 10 月）", "（统计 2026 年 10 月整月）"),
            ],
        )

    # ---- 规则 2b：大促没写年份（数据横跨 2025、2026 两个大促）----
    if (any(word in lowered for word in _PROMO_WORDS)
            and not re.search(r"20\d{2}", q)
            and not _has_any(q, _YEAR_WORDS)):
        return Clarification(
            topic="time",
            question="哪一年的促销期？数据覆盖 2025 和 2026 两年。",
            options=[
                Option("2025 年", "（2025 年促销期）"),
                Option("2026 年", "（2026 年促销期）"),
            ],
        )

    # ---- 规则 4：模糊客群（"高价值"没有定义，模型只能瞎猜阈值）----
    if _has_any(q, _VAGUE_SEGMENTS) and not _has_any(q, _THRESHOLD_WORDS):
        return Clarification(
            topic="segment",
            question="「高价值」按什么标准界定？",
            options=[
                Option("累计消费 ≥ 500 美元", "（高价值客户定义为累计消费 ≥ 500 美元）"),
                Option("累计消费 ≥ 1000 美元", "（高价值客户定义为累计消费 ≥ 1000 美元）"),
                Option("会员等级 gold 及以上", "（高价值客户定义为会员等级 gold 或 platinum）"),
            ],
        )

    # ---- 规则 3：整句只剩一个指标，且带相对时间（如「上个月的销售额是多少」）----
    # 这条最容易误伤：一旦放宽成「没有维度词就问」，40 条题里 5 条被无谓打断。
    # 两个条件同时满足才追问：
    #   1) 去掉时间/疑问词后整句只剩指标名
    #   2) 题面还带「上个月/本月/今年」这类相对时间词，说明时间边界才是歧义源
    # 只写「客单价是多少」这种没有相对时间的，直接回答总数即可，不该打断。
    if _is_bare_metric(q) and any(word in q for word in _RELATIVE_TIME):
        return Clarification(
            topic="dimension",
            question="这个问题没指定拆分维度，你要看哪一种？",
            options=[
                Option("不拆分，给一个总数", "（不拆分维度，直接给汇总总数）"),
                Option("按站点拆分", "（按站点拆分）"),
                Option("按渠道拆分", "（按下单渠道拆分）"),
                Option("按月拆分", "（按月份拆分）"),
            ],
        )

    return None
