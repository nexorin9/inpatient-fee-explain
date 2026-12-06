"""全院统一时区。

单独成模块是为了**断开循环导入**：``models`` → ``audit.hmac`` → ``audit``（包初始化）
→ ``audit.ledger`` → 若 ledger 再回头 import ``models``，就成环了。
时区常量本身没有依赖，放这里两边都能引。

HIS 里所有业务时间都是 ``Asia/Shanghai``；入库时间、日志时间、索引时间
一律用这个时区，不跟机器本地时区走。
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

#: 全院统一时区
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

__all__ = ["SHANGHAI_TZ"]
