"""召回结果与召回通道的公共形状。

三路召回（精确键 / 中文 BM25 / 项目内涵类别）产出同一种片段，
后面的 RRF 融合（任务 22）与 fan-in 栅栏（任务 23）才有一致的
输入可比。片段必须**自带出处**（``source_row_ref``）—— 依据卡上的每一项
都要能点回 HIS 原文行，这条契约从召回层就开始守。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Protocol, runtime_checkable


@dataclass
class RecallHit:
    """一条召回片段。

    * ``text`` —— 可读正文（医嘱内容 / 项目名称 / 文书片段……）；
    * ``metadata`` —— 结构化附属信息（项目码、科室、金额、时间……）；
    * ``source_row_ref`` —— HIS 行号出处，依据卡据此点回原文；
    * ``channel`` —— 来自哪一路召回（``exact`` / ``bm25`` / ``category``），
      融合时按路加权、降级时按路标注「基于 2/3 路」。
    """

    entity: str
    entity_key: str
    admission_hash: str
    source_row_ref: str
    text: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    channel: str = ""
    score: float = 0.0

    @property
    def key(self) -> str:
        """片段主键（融合去重用）。"""
        return f"{self.entity}:{self.entity_key}:{self.source_row_ref}"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "entity": self.entity,
            "entity_key": self.entity_key,
            "admission_hash": self.admission_hash,
            "source_row_ref": self.source_row_ref,
            "text": self.text,
            "metadata": self.metadata,
            "channel": self.channel,
            "score": self.score,
        }


@runtime_checkable
class RecallChannel(Protocol):
    """召回通道：三路召回各自实现一个，融合层按同一份 kwargs 逐路调用。"""

    #: 通道名（``exact`` / ``bm25`` / ``category``），融合时按它加权
    channel: str

    #: 通道的中文名，给界面显示「基于 2/3 路」用
    name: str

    def search(self, **kwargs: Any) -> List[RecallHit]:
        """执行召回；单路失败由调用方兜住（不得中断其余路）。"""
        ...


__all__ = ["RecallChannel", "RecallHit"]
