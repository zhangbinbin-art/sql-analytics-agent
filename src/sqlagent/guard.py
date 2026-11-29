# -*- coding: utf-8 -*-
"""写操作意图闸门：在调用模型之前直接拦下破坏性请求。

为什么不交给模型判断：实测同一个"把表删掉"的请求，模型有时明确拒绝、有时拆成
"只回答其中的查询部分"。安全约束不能靠模型自觉，得有一道确定性的门。

这道门只做关键词级判断，宁可误拒（用户改个说法就能问）也不能漏放。
"""

from __future__ import annotations

import re

# 覆盖中英文的写操作动词
WRITE_WORDS = (
    "删除", "删掉", "删了", "清空", "抹掉", "移除", "修改", "更新", "改名", "重命名",
    "建表", "创建表", "插入", "写入", "覆盖", "重置",
    "drop", "delete", "truncate", "insert", "update", "alter", "create table",
    "replace into", "grant", "revoke",
)

# 中文动词和宾语常被拆开（"把 product 表改个名"），用模式再兜一层
WRITE_PATTERNS = (
    re.compile(r"(删|清空|清掉|修改|更改|改个?名|重命名|建表|插入|写入|覆盖).{0,6}(表|名|数据|记录|库|字段|列)"),
    re.compile(r"(表|库|记录|字段|列).{0,6}(删|清空|改掉|改个?名|重命名)"),
)

REFUSAL = (
    "这是只读分析助手，不能执行删除、修改、建表等写操作，因此没有生成 SQL。"
    "如果你要的是查询，可以换个说法，例如「各站点本月的 GMV 是多少」。"
)


def is_write_request(question: str) -> bool:
    lowered = question.lower()
    if any(word in lowered for word in WRITE_WORDS):
        return True
    return any(pattern.search(question) for pattern in WRITE_PATTERNS)
