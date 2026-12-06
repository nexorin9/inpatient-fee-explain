"""生成三路 conformance 的同源产物（xlsx / sql / json）。

跑法：``python tests/fixtures/build_conformance_fixtures.py``（可重复执行，结果一致）。

产物在 ``tests/fixtures/conformance/`` 下：

* ``dropfile_12.xlsx`` —— 收费科投递文件；
* ``oracle_12.sql`` —— HIS Oracle 只读视图的建表与 INSERT 脚本；
* ``his_api_12.json`` —— HIS 正式接口的回放数据。

**这不是金标准**：判定 truth 来自 ``tests/gold/``（任务 4 的人工标注）。
本目录只供三路一致性比对、失败路径与后续压力集使用。
"""

from __future__ import annotations

from pathlib import Path

from conformance_dataset import build_all, main

if __name__ == "__main__":
    main()
