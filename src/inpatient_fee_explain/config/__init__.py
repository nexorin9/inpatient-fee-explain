"""配置包。

* ``db_views`` —— HIS Oracle 只读视图的**列约定与列名指纹表**（外置，可更新）；
* ``his_api`` —— HIS 正式接口的端点、字段映射与回执错误码表（外置，可更新）；
* ``category_dictionary`` —— **项目内涵类别字典**（项目码 → 归集类别 + 内涵类别，
  外置可更新；召回器 ③ 用它做「同类项目」分组）；
* ``fusion`` —— **融合配置**（RRF 名次折扣 + 三路召回的通道权重 + 截断条数，
  外置可更新；融合层用它决定「哪一路更可信」）；
* ``outbound`` —— **出站写回的端点、凭据位与回执码表**（外置，可更新）；
* ``env``（后续任务补）—— 环境变量凭据位与 ``doctor`` 自检。

单独成包而不是散在代码里，是因为这几样东西都要**由信息科按院调整**：
视图列名会随 HIS 厂商版本升级漂移，凭据位每个院都不一样，
项目内涵分组则随院内内涵矩阵变，通道权重则随各院 HIS 数据质量变。
"""

from .category_dictionary import (
    BASELINE_FILE as CATEGORY_DICT_BASELINE_FILE,
    CATEGORY_DICT_ENV,
    STATUS_COVERED as CATEGORY_STATUS_COVERED,
    STATUS_MISS as CATEGORY_STATUS_MISS,
    STATUS_UNAVAILABLE as CATEGORY_STATUS_UNAVAILABLE,
    CategoryDictionary,
    CategoryEntry,
    default_category_dictionary,
    load_category_dictionary,
    reset_default_category_dictionary,
)
from .db_views import (
    EXPECTED_FINGERPRINTS,
    VIEW_SPECS,
    ColumnSpec,
    ViewSpec,
    derive_fingerprint,
    fingerprint_of,
    verify_fingerprints,
)
from .fusion import (
    FUSION_CONFIG_ENV,
    FUSION_PENALTY_ENV,
    FUSION_TOP_N_ENV,
    FUSION_WEIGHT_ENV_PREFIX,
    FusionConfig,
    default_fusion_config,
    load_fusion_config,
)
from .outbound import (
    CREDENTIAL_ENV,
    ENV_HIS_BASE_URL,
    ENV_HIS_TOKEN,
    ENV_MESSAGE_BASE_URL,
    ENV_MESSAGE_TOKEN,
    OUTBOUND_ENDPOINTS,
    OUTBOUND_RECEIPT_CODES,
    TARGET_HIS,
    TARGET_MESSAGE_CENTER,
    OutboundCodeSpec,
    OutboundEndpoint,
    get_endpoint,
    lookup_outbound_code,
)

__all__ = [
    "CATEGORY_DICT_BASELINE_FILE",
    "CATEGORY_DICT_ENV",
    "CATEGORY_STATUS_COVERED",
    "CATEGORY_STATUS_MISS",
    "CATEGORY_STATUS_UNAVAILABLE",
    "CREDENTIAL_ENV",
    "ENV_HIS_BASE_URL",
    "ENV_HIS_TOKEN",
    "ENV_MESSAGE_BASE_URL",
    "ENV_MESSAGE_TOKEN",
    "EXPECTED_FINGERPRINTS",
    "FUSION_CONFIG_ENV",
    "FUSION_PENALTY_ENV",
    "FUSION_TOP_N_ENV",
    "FUSION_WEIGHT_ENV_PREFIX",
    "OUTBOUND_ENDPOINTS",
    "OUTBOUND_RECEIPT_CODES",
    "TARGET_HIS",
    "TARGET_MESSAGE_CENTER",
    "VIEW_SPECS",
    "CategoryDictionary",
    "CategoryEntry",
    "ColumnSpec",
    "FusionConfig",
    "OutboundCodeSpec",
    "OutboundEndpoint",
    "ViewSpec",
    "default_category_dictionary",
    "default_fusion_config",
    "derive_fingerprint",
    "fingerprint_of",
    "get_endpoint",
    "load_category_dictionary",
    "load_fusion_config",
    "lookup_outbound_code",
    "reset_default_category_dictionary",
    "verify_fingerprints",
]
