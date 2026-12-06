"""中文预切分：自建医学词条词典 + FTS5 unicode61 的组合。

SQLite FTS5 自带的 ``unicode61`` 分词器把**连续的汉字当成一个 token**
（"静脉输液" 整段变成一个词），中文检索基本没法用。本模块在**入库前**
把文本切成词条序列（词与词之间用空格分隔），FTS5 再按空格切开 ——
于是 unicode61 就能按词索引了。

切分规则：

* **最长匹配**：先在医学词条词典里找最长命中（"静脉输液" 优先于 "输液"）；
* **命中词条同时展开子词**：命中 "静脉输液" 时额外产出 "静脉" / "输液"，
  这样查 "输液" 也能命中查 "静脉输液" 的那条记录；
* **未命中兜底**：词典没覆盖的汉字**逐字切开**（不丢字，宁可粒度粗，
  也不能让一段文本整个消失）；拉丁字母与数字按整段保留（"0.5mg" → "0" + "5mg"）；
* **归一**：全角转半角（NFKC）、拉丁字母转小写，大小写与全角差异不挡检索；
* **不联网**：词典随包发布（``data/med_terms.txt``），可用环境变量
  ``FEE_MED_TERMS_FILE`` 指向院内自定义词典覆盖基线。

生僻字、全角括号、中英混排都不会抛异常 —— 切词失败只降级粒度，
绝不打断入库。
"""

from __future__ import annotations

import os
import unicodedata
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

#: 词典文件路径（相对本文件，随包发布）
TERMS_FILE = Path(__file__).with_name("data") / "med_terms.txt"

#: 院内自定义词典的环境变量（覆盖基线，不是追加）
TERMS_ENV = "FEE_MED_TERMS_FILE"

#: 汉字区段（CJK 统一表意文字 + 扩展 A + 兼容表意文字）
_CJK_RANGES: Sequence[tuple[int, int]] = (
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0x20000, 0x2A6DF),
)


def is_cjk(char: str) -> bool:
    """这个字符算不算汉字（用于切分时区分汉字段与拉丁段）。"""
    if not char:
        return False
    code = ord(char)
    for low, high in _CJK_RANGES:
        if low <= code <= high:
            return True
    return False


#: 兼容别名（旧名保留，模块内沿用）
_is_cjk = is_cjk


def load_terms(path: Optional[Any] = None) -> List[str]:
    """读词条词典。

    优先级：显式传入的路径 > 环境变量 ``FEE_MED_TERMS_FILE`` > 随包基线。
    读不到文件不报错（返回空列表）—— 词典缺失只降级切词粒度，
    不该让整条入库路径挂掉；调用方会看到降级标记。
    """
    candidate: Optional[Path] = None
    if path is not None:
        candidate = Path(path)
    elif os.environ.get(TERMS_ENV):
        candidate = Path(os.environ[TERMS_ENV])
    else:
        candidate = TERMS_FILE
    try:
        raw = candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    terms: List[str] = []
    seen = set()
    for line in raw.splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if text in seen:
            continue
        seen.add(text)
        terms.append(text)
    return terms


class MedicalTermTokenizer:
    """按医学词条词典做最长匹配切分。"""

    def __init__(self, terms: Iterable[str] = ()) -> None:
        self._terms: List[str] = [t for t in terms if t]
        self._by_first: Dict[str, List[str]] = {}
        for term in self._terms:
            self._by_first.setdefault(term[0], []).append(term)
        for bucket in self._by_first.values():
            # 长词优先：最长匹配才能把"静脉输液"整体切出来
            bucket.sort(key=len, reverse=True)
        self._max_len = max((len(t) for t in self._terms), default=1)

    # -- 对外 ---------------------------------------------------------------

    @property
    def terms(self) -> List[str]:
        return list(self._terms)

    @property
    def is_degraded(self) -> bool:
        """词典为空 = 切词降级（只能逐字切，检索质量下降但不报错）。"""
        return not self._terms

    def tokenize(self, text: str) -> List[str]:
        """切成词条序列（保留重复，词频留给 BM25 那一路用）。"""
        if not text:
            return []
        normalized = unicodedata.normalize("NFKC", text)
        tokens: List[str] = []
        run = ""
        run_is_cjk = False

        def flush() -> None:
            nonlocal run, run_is_cjk
            if not run:
                return
            if run_is_cjk:
                tokens.extend(self._segment_cjk(run))
            else:
                tokens.append(run.lower())
            run = ""
            run_is_cjk = False

        for char in normalized:
            if _is_cjk(char):
                if not run_is_cjk:
                    flush()
                    run_is_cjk = True
                run += char
            elif char.isalnum():
                if run_is_cjk:
                    flush()
                    run_is_cjk = False
                run += char
            else:
                flush()
        flush()
        return tokens

    def pre_tokenize(self, text: str) -> str:
        """切成空格分隔的串 —— 直接写进 FTS5 的 ``content`` 列。"""
        return " ".join(self.tokenize(text))

    # -- 内部 ---------------------------------------------------------------

    def _segment_cjk(self, run: str) -> List[str]:
        """汉字段最长匹配；未命中的字逐个吐出（不丢字）。"""
        tokens: List[str] = []
        index = 0
        length = len(run)
        while index < length:
            matched = self._longest_match(run, index, min_len=1)
            if matched:
                tokens.append(matched)
                tokens.extend(self._sub_terms(matched))
                index += len(matched)
            else:
                tokens.append(run[index])
                index += 1
        return tokens

    def _longest_match(
        self, text: str, start: int, *, min_len: int = 1, exclude: Iterable[str] = ()
    ) -> str:
        """从 ``start`` 开始找词典里最长的命中词（``exclude`` 里的词跳过）。"""
        skip = set(exclude)
        limit = min(self._max_len, len(text) - start)
        for size in range(limit, min_len - 1, -1):
            candidate = text[start : start + size]
            if candidate in skip:
                continue
            if candidate in self._by_first.get(text[start], ()):
                return candidate
        return ""

    def _sub_terms(self, term: str) -> List[str]:
        """命中词条里再找出更短的词典词（深度一层）。

        "静脉输液" → 额外产出 "静脉" / "输液"，
        于是查 "输液" 也能命中这条记录。
        """
        found: List[str] = []
        seen = {term}
        index = 0
        while index < len(term):
            matched = self._longest_match(term, index, min_len=2, exclude=seen)
            if matched:
                seen.add(matched)
                found.append(matched)
                index += len(matched)
            else:
                index += 1
        return found


#: 进程内共享的默认分词器（词典只读一次）
_DEFAULT: Optional[MedicalTermTokenizer] = None


def default_tokenizer() -> MedicalTermTokenizer:
    """取默认分词器（词典缺失时降级为逐字切，不抛异常）。"""
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = MedicalTermTokenizer(load_terms())
    return _DEFAULT


def reset_default_tokenizer() -> None:
    """重置默认分词器（改了 ``FEE_MED_TERMS_FILE`` 后要重载时用）。"""
    global _DEFAULT
    _DEFAULT = None


__all__ = [
    "TERMS_ENV",
    "TERMS_FILE",
    "MedicalTermTokenizer",
    "default_tokenizer",
    "is_cjk",
    "load_terms",
    "reset_default_tokenizer",
]
