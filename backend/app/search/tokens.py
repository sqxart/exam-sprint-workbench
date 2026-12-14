"""供 SQLite unicode61 全文索引使用的中英文分词。"""

import re


_HAN = re.compile(r"[\u3400-\u9fff\U00020000-\U0002ffff]")


def token_runs(run: str) -> list[str]:
    """拆开中英文交界，返回连续的汉字或字母数字词。"""
    return re.findall(r"[\u3400-\u9fff\U00020000-\U0002ffff]+|[a-zA-Z0-9]+", run.casefold())


def index_tokens(text: str) -> str:
    """按原次序排列连续中文二元词和完整词串，保留英文数字。"""
    tokens = []
    for word in token_runs(text):
        if _HAN.match(word) and len(word) > 1:
            tokens.extend(word[i:i+2] for i in range(len(word) - 1))
        tokens.append(word)
    return " ".join(tokens)


_token_runs = token_runs
_index_tokens = index_tokens
