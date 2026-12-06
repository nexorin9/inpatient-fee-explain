# 步骤事件流（SSE）协议

界面靠这条流实时刷新依据卡：**归因跑到哪一步，界面就显示到哪一步**，不用轮询。

- 端点：`GET /api/v1/attribution/{session_id}/events`
- 媒体类型：`text/event-stream`
- 响应头：`Cache-Control: no-cache, no-transform`、`Connection: keep-alive`、`X-Accel-Buffering: no`（反向代理别缓冲，否则事件攒着一起到，界面就不是实时的了）

## 一、帧格式

每条事件一帧，三行加一个空行：

```
id: 12
event: step
data: {"id":12,"event":"step","session_id":"attr-…","step":"绑定","status":"succeeded","payload":{…},"ts":"2026-12-04T10:21:33+08:00"}
```

| 字段 | 含义 |
|------|------|
| `id` | 事件序号，会话内**单调递增**。客户端记住最后一个，重连时带回来 |
| `event` | `step`（某一步的状态变化）/ `error`（某一步出错）/ `session`（会话终态） |
| `step` | 五步之一：绑定 / 执行匹配 / 片段召回 / 勾稽内涵 / 退费建议 |
| `status` | `running` / `succeeded` / `failed`；`session` 事件上是 `completed` / `partial` / `failed` |
| `payload` | 该步的摘要、条数、耗时、降级标记等（不含患者明细文本） |
| `ts` | 事件时刻，Asia/Shanghai 带时区 |

流开头还有一帧 `retry: 3000` —— 告诉浏览器断线后 3 秒自动重连，并带上 `Last-Event-ID`。

## 二、五步的事件序列

一次归因正常跑完是 10 条 `step` 事件 + 1 条 `session` 事件：

```
绑定 running → 绑定 succeeded → 执行匹配 running → 执行匹配 succeeded → … → 退费建议 succeeded → session completed
```

## 三、异常语义：转 error 事件，**流不断**

某一步出错时推一条 `error` 事件，**后续步骤照常推**，最后仍有会话终态事件：

```
event: error
data: {"event":"error","step":"执行匹配","status":"failed","payload":{"error_type":"RuntimeError","message":"护理执行记录取不到","retryable":false}}
```

- `payload.error_type` —— 错误类型（适配层错误取错误码，其余取异常类名）
- `payload.message` —— 人能看懂的错误说明
- `payload.retryable` —— 是否可重试，界面据此提示「可重试」还是「要人工处理」

依据卡宁可少一项，也不能整张出不来 —— 这是「单步失败不中断整条归因」的对外表现。

## 四、断线续传

事件**同时落 SQLite**，客户端断线后带 `Last-Event-ID` 回来：

```http
GET /api/v1/attribution/attr-xxxx/events
Last-Event-ID: 12
```

- 只补发 `id > 12` 的事件，**不重跑归因**，也不重复推已经收过的；
- 等价写法：`?last_event_id=12`（头优先于查询参数）；
- `Last-Event-ID` 不是整数 → **明确 400**，不猜（猜错会静默漏事件或重复推）；
- 会话号不存在 → **明确 404**（常驻服务挂 `session_lookup` 后生效），不让人对着空流干等。

## 五、客户端断了会怎样

客户端断开时服务端安静收尾：退订、不抛异常、不刷错误日志。连接不会一直挂着占资源。
