# 出站接口字段规范（docs/api-spec.md）

本文件是**出站写回**的接口契约：退费申请、解释单归档、收费备注回写三处 HIS 端点，
加一个院内消息中心的 webhook。信息科按这份文档与 HIS 厂商对齐字段；字段名、必填项、
错误码语义都以本文为准，代码里的端点表在 `src/inpatient_fee_explain/config/outbound.py`，
两侧有防漂移测试兜着（`tests/test_writeback.py`）。

## 1. 边界：真实接口与测试替身

| 项 | 说明 |
|----|------|
| 真实接口 | `POST {HIS_API_BASE_URL}{path}`，`Authorization: Bearer {HIS_API_TOKEN}`，JSON 请求体 |
| 测试替身 | `tests/fake_his_writeback.py`（httpx `MockTransport`）：请求与回执都是真 JSON，只在测试层装配 |
| 红线 | **默认启动路径不得指向本地替身**：`HIS_API_BASE_URL` 指到回环地址会被直接拒绝，联调需显式设 `FEE_ALLOW_LOOPBACK=1` |
| 替身不是对接方式 | 替身只证明「协议按本文收发、错误码按本文处理」，真实 HIS 的字段差异必须按本文核对后改配置或改适配 |

## 2. 通用约定

### 2.1 请求头

| 头 | 必填 | 值 | 说明 |
|----|------|----|------|
| `Authorization` | 是 | `Bearer {HIS_API_TOKEN}`（消息中心用 `MESSAGE_CENTER_TOKEN`） | 令牌只从环境变量读 |
| `Content-Type` | 是 | `application/json; charset=utf-8` | 请求体为 UTF-8 JSON |
| `Idempotency-Key` | 是 | 64 位十六进制 sha256（见 §2.3） | HIS 侧应按它去重：同键重投不产生第二张单 |
| `X-HIS-Client` | 是 | `inpatient-fee-explain` | 供 HIS 侧统计调用量 |

### 2.2 回执信封

所有端点回执统一为：

```json
{
  "code": "0",
  "message": "ok",
  "receiptNo": "HIS-TK-20260312000001",
  "data": { "accepted": 1, "total": 1 },
  "failedRows": []
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `code` | string | 是 | `"0"` = 全部受理；`"PARTIAL"` = 部分成功；其余为业务错误码（见 §6） |
| `message` | string | 否 | 人读说明，原样记入回执台账 |
| `receiptNo` | string | 受理成功时必填 | 业务回执号，界面与解释单上显示这个号 |
| `data.accepted` | int | 否 | 受理成功条数（也认 `acceptedCount` / `successCount`） |
| `data.total` | int | 否 | 本次条目总数（也认 `totalCount` / `count`） |
| `failedRows` | array | 否 | 逐条失败：`{"rowNo" 或 "feeLineId", "code", "message"}` |

**部分成功不整包丢弃**：`code=PARTIAL` 时，成功条目已在 `data.accepted` 里，
失败条目在 `failedRows` 里逐条列出 —— 退费是动钱的，丢掉的行就是家属没退成的钱。

缺 `code` 字段的响应一律按「不是接口回执」处理（多半是网关拦截页），报 `SCHEMA_ERROR`
并提示核对接口地址与网络策略。

### 2.3 幂等键语义

| 端点 | 幂等键组成 |
|------|-----------|
| 退费申请 | `sha256(住院号哈希 | 逐条 sha256(住院号哈希|费用行号|依据指纹)，按费用行号排序后合并)` |
| 解释单归档 | `sha256(住院号哈希 | "explanation_archive" | 解释单号 | 逐条「费用行号:依据指纹」，排序后合并)` |
| 收费备注回写 | `sha256(住院号哈希 | "charge_remark" | 解释单号 | 退费回执号 | sha256(备注正文) | 逐条条目段)` |
| 院内消息推送 | `sha256(住院号哈希 | "message_notify" | 接收人 | 业务号 | sha256(正文) | 逐条条目段)` |

三条硬规矩：

1. **住院号进键的是加盐 HMAC，不是明文** —— 键会随请求头发到 HIS，明文不该出现在头里；
2. **条目排序后再合并** —— 收费员勾选顺序不该影响键，否则同一件事换个顺序就成了两笔；
3. **依据指纹变了 = 另一件事** —— 依据指纹是选定候选医嘱内容的 sha256（`binding.ambiguity.basis_fingerprint`）。
   依据变了就重算键，拿旧键重投会把新单子吞掉。

重投策略：可重试错误按指数退避（默认最多 3 次，基数 0.5 秒、上限 8 秒，`FEE_REFUND_MAX_ATTEMPTS` /
`FEE_REFUND_BACKOFF_BASE` / `FEE_REFUND_BACKOFF_CAP` 可调）；超次置 `pending_writeback`
进待办队列，界面标红，**绝不静默丢弃**。

### 2.4 超时与重试

| 项 | 值 |
|----|----|
| 单请求超时 | 默认 10 秒（`FEE_OUTBOUND_TIMEOUT`） |
| 可重试 | 408 / 425 / 429 / 5xx、连接超时、连接中断、HIS 回执码 E2004 / E2006 |
| 不可重试 | 401 / 403、404、其余 4xx、E2001 / E2002 / E2003 / E2005 / E2007、未知回执码 |

**未知回执码不猜语义**：按不可重试的 HIS 业务错误处理，原码透出，提示信息科对着 HIS 文档补码表。

## 3. 退费申请 · `POST /api/v1/fee/refund/apply`

**这一步动钱**：只有收费员逐条勾选、收费组长授权之后才会出站；未经确认的条目不进载荷，
客户端在构造载荷**之前**校验，缺确认直接抛错、一次都不发。

### 3.1 请求体

| 字段 | 类型 | 必填 | 值域 | 说明 |
|------|------|------|------|------|
| `admissionNo` | string | 是 | 1–64，格式以岗位策略表 `admission_no_pattern` 为准 | 住院号（HIS 侧凭它落单） |
| `reason` | string | 是 | 1–200 字 | 退费原因（收费员填写，如「重复收费」） |
| `items` | array | 是 | ≥1 条，条数 ≤ 岗位策略 `max_results` | 退费条目，见 §3.2 |
| `operator` | string | 否 | ≤64 | 收费员 |
| `approver` | string | 否 | ≤64 | 授权组长 |
| `explanationNo` | string | 否 | ≤64 | 关联的解释单号 |
| `remark` | string | 否 | ≤500 | 附加说明 |

### 3.2 `items[]` 字段

| 字段 | 类型 | 必填 | 值域 | 说明 |
|------|------|------|------|------|
| `feeLineId` | string | 是 | 1–64 | HIS 费用行号 |
| `basisFingerprint` | string | 是 | 64 位十六进制 | 依据指纹（选定候选医嘱内容的 sha256） |
| `itemCode` | string | 否 | ≤32 | 项目码 |
| `itemName` | string | 否 | ≤200 | 项目名 |
| `sourceRowRef` | string | 否 | ≤120 | 出处行号，如 `费用明细!2` |
| `amount` | string | 否 | 两位小数字符串，>0 | 退费金额；不传表示按原金额退 |

缺 `feeLineId` 或 `basisFingerprint` 的条目在出站前被拒：没有依据指纹就没有幂等键，
重投可能重复退费。

### 3.3 请求示例

```json
{
  "admissionNo": "ZY20260312001",
  "reason": "重复收费",
  "items": [
    {
      "feeLineId": "F001",
      "basisFingerprint": "b1c0a1e6f2d34c8b9a7e5d3f1c2b4a6d8e0f1a3b5c7d9e1f2a4b6c8d0e1f3a5b",
      "itemCode": "0301001",
      "itemName": "静脉输液（含药物配置）",
      "sourceRowRef": "费用明细!2",
      "amount": "12.50"
    }
  ],
  "operator": "收费员张三",
  "approver": "组长李四",
  "explanationNo": "JSD-20260312-8f3a1c2b-01"
}
```

### 3.4 回执

成功：

```json
{ "code": "0", "message": "ok", "receiptNo": "HIS-TK-20260312000001",
  "data": { "accepted": 1, "total": 1 }, "failedRows": [] }
```

部分成功：

```json
{ "code": "PARTIAL", "message": "1 条不受理", "receiptNo": "HIS-TK-20260312000002",
  "data": { "accepted": 1, "total": 2 },
  "failedRows": [ { "rowNo": "F009", "code": "E2002", "message": "该费用行已退费" } ] }
```

## 4. 解释单归档 · `POST /api/v1/fee/explanation/archive`

把《住院费用解释单》回写 HIS 收费域，供财务 / 医保办事后复核。不改变资金状态，
**收费员勾选（复核）即可出站**，不需要组长授权。

### 4.1 请求体

| 字段 | 类型 | 必填 | 值域 | 说明 |
|------|------|------|------|------|
| `admissionNo` | string | 是 | 1–64 | 住院号 |
| `explanationNo` | string | 是 | 1–64 | 解释单号；同一次归档重投必须用同一个号（幂等键含它） |
| `items` | array | 是 | ≥1 | 归档条目，见 §4.2 |
| `operator` | string | 否 | ≤64 | 复核人 |
| `archiveRemark` | string | 否 | ≤500 | 归档说明 |
| `generatedAt` | string | 否 | ISO 8601 带时区 | 解释单生成时刻，如 `2026-03-12T09:30:00+08:00` |

### 4.2 `items[]` 字段

| 字段 | 类型 | 必填 | 值域 | 说明 |
|------|------|------|------|------|
| `feeLineId` | string | 是 | 1–64 | 费用行号 |
| `itemCode` | string | 否 | ≤32 | 项目码 |
| `itemName` | string | 否 | ≤200 | 项目名 |
| `amount` | string | 否 | 两位小数 | 金额 |
| `occurredAt` | string | 否 | ISO 8601 | 费用发生时间 |
| `chargeType` | string | 否 | ≤16 | 计费方式（推断值也照传，界面另有「推断」标记） |
| `sourceRowRef` | string | 否 | ≤120 | 出处行号 |

### 4.3 回执

与 §3.4 同构；`receiptNo` 为归档回执号，落回执台账并在界面逐处显示。

## 5. 收费备注回写 · `POST /api/v1/fee/remark`

把解释结论写进住院收费备注，给下一个接手的人看。不改变资金状态，收费员复核即可出站。

| 字段 | 类型 | 必填 | 值域 | 说明 |
|------|------|------|------|------|
| `admissionNo` | string | 是 | 1–64 | 住院号 |
| `remark` | string | 是 | 1–500 | 备注正文（解释结论摘要） |
| `operator` | string | 否 | ≤64 | 操作人 |
| `explanationNo` | string | 否 | ≤64 | 关联解释单号 |
| `refundReceiptNo` | string | 否 | ≤64 | 关联退费回执号 |
| `feeLineIds` | array<string> | 否 | 每项 1–64 | 涉及的费用行号 |

**一处失败不回滚另一处**：退费已进 HIS 审批流之后，备注回写失败只记一条失败结果，
不会反过来把退费撤掉（源头实现的工具异常处理就是这么定的，见 `outbound/writeback.py` 模块说明）。

## 6. 院内消息推送 · `POST {MESSAGE_CENTER_BASE_URL}/api/v1/notify`

给收费员 / 组长推一条待办提醒（webhook）。走**院内消息中心**通道，凭据位与 HIS 分开。

| 字段 | 类型 | 必填 | 值域 | 说明 |
|------|------|------|------|------|
| `receiver` | string | 是 | ≤64 | 接收人（工号或姓名，按院内消息中心口径） |
| `title` | string | 是 | 1–100 | 标题，如「退费待办：1 条未提交成功」 |
| `body` | string | 是 | 1–1000 | 正文，含住院号掩码与费用行号 |
| `bizType` | string | 否 | ≤32 | 业务类型，建议 `fee_writeback_pending` |
| `bizId` | string | 否 | ≤64 | 业务号（待办 ID 或会话号） |
| `level` | string | 否 | `info` / `warn` / `danger` | 提醒级别 |
| `feeLineIds` | array<string> | 否 | 每项 1–64 | 涉及的费用行号 |

回执同 §2.2 信封；消息中心不通只影响提醒，不影响退费与归档。

## 7. 错误码

### 7.1 HIS 回执业务码（`code` 字段）

| 码 | 本产品错误码 | 可重试 | 处置提示 |
|----|--------------|--------|----------|
| `E2001` | `NOT_FOUND` | 否 | 核对住院号是否输错、是否已归档到历史库 |
| `E2002` | `HIS_BUSINESS_ERROR` | 否 | 该费用行已退费或不可退，核对是否重复提交 |
| `E2003` | `AUTH_FAILED` | 否 | 令牌无效或未开通写回权限，请信息科重签并核对授权范围 |
| `E2004` | `DATA_SOURCE_UNAVAILABLE` | 是 | HIS 写回服务繁忙，等几秒重试；持续失败看前置机负载 |
| `E2005` | `SCHEMA_ERROR` | 否 | 请求字段不合规，按本文核对载荷 |
| `E2006` | `TIMEOUT_RETRYABLE` | 是 | 处理超时，等几秒重试（同键重投不重复退费） |
| `E2007` | `HIS_BUSINESS_ERROR` | 否 | 退费未获授权，确认组长已在院内审批里授权 |
| 其他 | 原码透出 | 否 | **不猜语义**，请信息科对照 HIS 文档补码表 |

### 7.2 HTTP 状态码

| 状态码 | 本产品错误码 | 可重试 | 说明 |
|--------|--------------|--------|------|
| 401 / 403 | `AUTH_FAILED` | 否 | 令牌过期或未开通写回权限 |
| 404 | `NOT_FOUND` | 否 | 端点不存在，核对路径与 HIS 版本 |
| 408 / 425 / 429 | `TIMEOUT_RETRYABLE` | 是 | 限流或排队超时 |
| 5xx | `DATA_SOURCE_UNAVAILABLE` | 是 | 对端服务端错误 |
| 其余 4xx | `HIS_BUSINESS_ERROR` | 否 | 请求本身不对，重试没用 |

### 7.3 出站前的本地拒绝（一个请求都没发）

| 场景 | 错误码 | 说明 |
|------|--------|------|
| 缺凭据位 | `OUTBOUND_MISCONFIGURED` | 明说缺 `HIS_API_BASE_URL` / `HIS_API_TOKEN` 里的哪一项 |
| 地址指向回环 | `OUTBOUND_MISCONFIGURED` | 替身只允许在测试层 |
| 条目未勾选 / 未授权 / 依据指纹变了 | `WRITEBACK_NOT_ALLOWED` | 补齐人工确认后重试才有意义 |
| 载荷缺必填字段 | `SCHEMA_ERROR` | 按 §3–§6 核对 |

## 8. 契约测试

| 测试 | 守住什么 |
|------|----------|
| `tests/test_outbound_client.py` | 请求头、幂等键、超时、回执解析、部分成功、错误码映射 |
| `tests/test_writeback.py` | 三处写回字段规范与 `config/outbound.py` 端点表不漂移；未确认不出站 |
| `tests/test_refund_idempotent.py` | 同键重投不产生第二张单；退避与待办队列 |
| `tests/fake_his_writeback.py` | 替身按本文收发，只用于测试装配 |

改字段的顺序：先改本文 → 改 `config/outbound.py` 端点表 → 改载荷构造 → 跑上述测试。
反过来（先改代码再补文档）会让信息科拿到一份对不上的规范。
