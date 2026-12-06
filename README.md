# 住院费用解释系统

> 家属在窗口问「这笔钱是什么」时，收费员输入住院号、点一笔费用，3 秒内拿到「对应医嘱 + 执行时间 + 执行人 + 病历片段」四项依据，每项都带 HIS 行号出处；勾掉需退费的条目，提交后 HIS 退费单返回回执号，重复点击不再产生第二张单。

住院收费明细只给项目名和金额，家属当场拿不出依据，收费员就得翻三四个界面、查旧账、问同事，一轮 8–15 分钟，还常被追问一句「你这依据是哪儿来的」。本系统把这一段接过来：把 HIS 的费用行、医嘱、护理执行、病历文书接成一条链，逐条回溯，每条结论都落到具体行号上；家属要的《住院费用解释单》顺手产出，需退费的条目走正式流程推进。

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|------|------------|----------|
| 住院收费处收费员 | 家属当面质疑一笔费用，窗口上等着 | 一张四项依据卡：对应医嘱、执行时间、执行人、病历片段，每项带 HIS 行号；可打印的解释单 |
| 住院收费处组长 | 收费员勾选了需退费的条目 | 授权后的退费申请已提交，带回执号；重复提交不产生第二张单 |
| 财务科 / 医保办 | 争议升级或飞检举证，要一份能复核的说明 | 同一份解释单与依据卡，出处可逐条点回原文行 |
| 信息科 | 服务异常、接口视图改名 | 自检命令指出错在哪一环（凭据、视图列名、投递目录、数据库可写性） |

## 能力要点

- **一笔费用，三秒出依据**：不用翻界面，输入住院号点一下，费用行逐条给出对应医嘱、执行时间、执行人、病历片段；端到端（输入住院号到依据卡出现）实测 P95 约 0.16 秒。
- **每条依据都带出处**：结论里写明费用行、医嘱、执行记录分别在哪一行 HIS 数据上，家属与领导都能当场复核，不是「系统说的」。
- **解不出来就拒判**：同一笔费用命中多条医嘱时，系统列出候选交人工指定，绝不自动取第一条——依据卡带错出处比没有出处更糟。
- **脏数据不悄悄混进去**：金额为空、必填列缺值的行单独隔离并报行号，重复表头、缺列、生僻字按真实导出处理，不报错也不乱猜。
- **解释单顺手产出**：《住院费用解释单》按字段拼装、每句话对应一个字段，收费员复核后打印给家属，不用另写一份。
- **退费走正式流程**：收费员逐条勾选、组长授权后才提交到 HIS 退费流程，重复点击不再产生第二张单；提交失败进待办队列并标红，不静默丢弃。

## 快速开始

### 依赖

- Python ≥ 3.10（开发与验证环境为 CPython 3.10）
- 运行期依赖：`click`、`fastapi`、`uvicorn`、`httpx`、`openpyxl`、`pydantic`、`rich`（见 `requirements.txt`）
- 不需要数据库服务、不需要模型服务、不联网即可跑通竖切主路径
- 可选：`playwright` + Chromium（真实截图与 PDF 导出用；缺它时 PDF 导出明确报 `PDF_RENDERER_UNAVAILABLE`）

### 安装

```bash
cd inpatient-fee-explain
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install -e .            # 以可编辑方式装上包，命令才能直接用
```

### 配置

```bash
cp .env.example .env        # 十项凭据位，真实值由信息科填写；仓库里只留空值
```

最小可跑配置：收费科投递目录（`FEE_DROP_DIR`）指向放 xlsx 的目录即可；
要连 HIS 只读视图 / 正式接口 / 退费写回，再按 `.env.example` 补齐对应凭据位。
配了哪个形态由 `FEE_DATA_SOURCE` 决定（默认 `auto`：按配了哪组凭据自动挑）。

### 构建与验证

```bash
# 1) 重建投递样例（可重复执行，结果一致）
python tests/fixtures/build_fixture.py

# 2) 跑测试（当前 811 passed）
python -m pytest tests/ -q

# 3) 部署前自检：凭据位 / 视图列名 / 投递目录 / 数据库可写性
python -m inpatient_fee_explain.cli doctor
```

### 主命令速查

```bash
# 起常驻服务，浏览器打开 http://127.0.0.1:8848 就是主屏
python -m inpatient_fee_explain.serve

# 离线回放一份投递文件，产出带出处的归因结论
python -m inpatient_fee_explain.cli replay --sample tests/fixtures/

# 把投递文件写进索引（默认增量，脏行只进台账）
python -m inpatient_fee_explain.cli index --source tests/fixtures/

# 导出审计台账 / 退费单据 / 待办（掩码 CSV；未授权科室直接拒）
python -m inpatient_fee_explain.cli export --what all --department 财务科 --out-dir out/export
```

## 命令 / API / 配置说明

### 关键配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `FEE_DATA_SOURCE` | `auto` | 取数形态：`auto` / `dropfile` / `oracle` / `his_api`；`auto` 按配了哪组凭据挑 |
| `FEE_DROP_DIR` | 未设置 | 收费科投递目录（xlsx / csv）；投递文件形态的输入 |
| `FEE_DATA_DIR` | `data` | 本地库与导出物目录（索引、会话、审计、退费单据） |
| `FEE_INDEX_SALT` | 开发态默认盐 | 住院号 → 加盐 HMAC 关联键的盐。**生产必须覆盖**，否则关联键可被猜出 |
| `FEE_POLICY_FILE` | 未设置 | 岗位策略文件；缺文件时按安全默认拒绝全部查询（不是放行） |
| `HIS_DB_DSN` / `HIS_DB_USER` / `HIS_DB_PASSWORD` | 未设置 | HIS Oracle 只读视图凭据（取数形态二） |
| `HIS_API_BASE_URL` / `HIS_API_TOKEN` | 未设置 | HIS 正式接口基址与令牌（取数形态三 + 三处写回） |
| `MESSAGE_CENTER_BASE_URL` / `MESSAGE_CENTER_TOKEN` | 未设置 | 院内消息推送 webhook 凭据（可选） |
| `ALLOWED_ORIGINS` | 空 | 跨域白名单，默认空 = 不放开；不写死通配符 |

> 凭据一律从环境变量读，不写进代码、不写进仓库；`.env.example` 是十项凭据位的完整清单，
> `python3 scripts/check_env_example.py` 会校验「十项齐全且无真实值」。

### CLI 子命令 / 接口端点

| 命令或路径 | 用途 | 关键参数 |
|------------|------|----------|
| `cli serve` | 起常驻服务（日常业务入口） | `--host` / `--port` / `--data-dir` / `--drop-dir`；`--preflight` 先自检，不通过就不起服务 |
| `cli doctor` | 环境与数据源自检；**有不通过项即非 0 退出** | `--drop-dir` / `--db-path` / `--probe`（真连视图比列名）/ `--json` |
| `cli index` | 投递文件写索引（增量 upsert，脏行进台账） | `--source` / `--db` / `--rebuild` / `--dirty-csv` |
| `cli replay` | 离线回放投递文件，跑归因主路径并落盘结论 | `--sample` / `--out` |
| `cli export` | 导出审计 / 退费 / 待办（掩码 CSV，先授权再导出） | `--what audit\|refund\|pending\|all` / `--department` / `--out-dir` |
| `GET /healthcheck` | 健康检查 | 返回 `{"healthcheck": "HEALTHCHECK STATUS: EVERYTHING OK!"}` |
| `POST /api/v1/attribution` | 发起一次归因（取数 → 策略闸门 → 后台五步） | 体：`admission_no` / `role` / `actor` / `stay_days_mode` |
| `GET /api/v1/attribution/{id}/events` | 五步步骤事件流（SSE，支持断线续传） | `Last-Event-ID` 头或 `?last_event_id=` |
| `GET /api/v1/attribution/{id}/evidence` | 依据卡 + 主屏视图模型（队列 / 五步 / 可否勾选） | 界面据此刷新 |
| `POST /api/v1/attribution/{id}/selection` | 勾选条目提交退费（未勾选 / 未授权直接拒） | 体：`items[]` / `reason` / `operator` / `approver` |
| `GET /api/v1/attribution/{id}/explanation` | 导出《住院费用解释单》（掩码） | `format=html\|csv\|pdf` |

出站端点（HIS 正式接口）的字段规范、错误码与幂等键语义见 `docs/api-spec.md`。

### 错误与降级

| 场景 | 表现 | 处理方式 |
|------|------|----------|
| 投递文件缺必需列 | 明确报错，指出哪个 sheet 缺哪些列 | 不静默补空，不进索引；补齐列后重投 |
| 费用行金额为空 / 必填列缺值 | 该行隔离到脏数据区 | 带 HIS 行号与原因留档，不进索引、不参与归因 |
| 重复表头（分页导出） | 自动识别并跳过 | 记一条结构说明，跳过的行号可查 |
| 时间列三种写法 | Excel 日期单元格、文本、日期序列号 | 三种都认，统一按 Asia/Shanghai 带时区处理 |
| 项目名含生僻字 | 不抛异常 | GB18030 收录、GBK 不收录的字符照样读得出 |
| 命中多条医嘱 | 判「歧义·待人工指定」 | 列出候选及各自行号，交人工指定，**不自动取第一条** |
| 找不到对应医嘱 | 判「未找到依据」 | 只标「无依据」，**不判违规** |
| 数据源不可用 | 会话标「数据源不可用」，不出结论 | 不拿旧缓存冒充新数据；界面给重试与处置提示 |
| 某路召回失败 | 依据卡标「本次融合基于 2/3 路」 | 按剩余路数重算惩罚，绝不静默当三路用 |
| 退费提交超时 / 失败 | 指数退避 3 次，超次进 `pending_writeback` | 待办队列标红，收费员可重投；同键重投不重复退费 |
| 住院号出现在落盘产物里 | 一律不落盘 | 只写加盐 HMAC 关联键；导出物掩码 |
| 服务重启 | 会话与五步状态从 SQLite 恢复 | 重启后按会话号接着看依据卡，不用重查 |

### 对接现有系统

- **入站（读）**：收费科离线投递的 xlsx / csv、HIS Oracle 只读视图、HIS 正式接口三形态，归一到同一套内部结构，并有逐字段一致性测试（同一份样例走三条路，结果逐字段相等）。
- **出站（写）**：`POST {HIS_API_BASE_URL}/api/v1/fee/refund/apply`（退费申请）、`/api/v1/fee/explanation/archive`（解释单归档）、`/api/v1/fee/remark`（收费备注）+ `POST {MESSAGE_CENTER_BASE_URL}/api/v1/notify`（院内消息推送）。字段规范落 `docs/api-spec.md`。
- **凭据**：全部来自环境变量；出站请求带 `Idempotency-Key` 头，重复投递不产生第二张单。
- **替身与真实接口的边界**：协议兼容测试用本地替身验证，替身只在测试层装配；默认启动路径不允许指向回环地址（`FEE_ALLOW_LOOPBACK=1` 仅供联调）。

## 典型场景

### 场景 1：收费员在窗口当场解释一笔费用

家属指着屏幕问「这 150 块是什么」，收费员打开工作台，输住院号，点开这笔费用：

1. 系统按 HIS 行号回溯：对应哪条医嘱、什么时候执行、谁执行、病历哪一段；
2. 收费员把四项依据念给家属听，每项都能点回原文行；
3. 打印《住院费用解释单》交给家属。

```bash
python -m inpatient_fee_explain.cli replay --sample tests/fixtures/ --out out/verdicts.jsonl
```

### 场景 2：家属对跨夜执行的那笔护理费有疑问

护理医嘱 22:50 开立、00:20 执行，家属以为多收了一次。系统给出对应医嘱与执行记录，并标出「跨自然日执行」，收费员按实际执行时间解释。

```bash
python -m inpatient_fee_explain.cli replay --sample tests/fixtures/ | grep 跨自然日
```

### 场景 3：财务科要一份能复核的争议说明

争议升级到财务科，需要一份带出处的说明，而不是口头结论。系统导出同一份解释单与依据卡（住院号掩码），每条依据标着 HIS 行号，供飞检时逐条复核。

```bash
python -m inpatient_fee_explain.cli export --what audit --department 财务科 --out-dir out/export
```

## 输出样例

### 终端回显（`cli replay`）

```text
投递文件 admission_A.xlsx
  载入：费用行 10 条 / 医嘱 11 条 / 执行记录 9 条 / 文书片段 0 条 / 脏数据 2 行
  结构说明 费用明细：重复表头已跳过（第 5 行与表头一致，按分页导出处理）
  脏数据隔离 费用明细!13：金额为空
  脏数据隔离 费用明细!14：缺列：项目名称
费用逐项归因 共 10 条费用行
 1. 费用明细!2  静脉输液（含药物配置）  12.50 元  已绑定
    医嘱 O20260312001（医嘱!2）  执行 E20260312001（护理执行!2）
 9. 费用明细!11  导尿管留置  30.00 元  歧义·待人工指定
    候选  医嘱 O20260312008（医嘱!10）  /  医嘱 O20260312009（医嘱!11）
归因完成 已绑定 9 条 / 歧义待指定 1 条 / 未找到依据 0 条；结论已写入 out/verdicts.jsonl
```

### 结论文件（`out/verdicts.jsonl`，每行一条）

```json
{"fee_line_id": "F001", "source_row_ref": "费用明细!2", "admission_hash": "01fcf273a6640b4b", "item_name": "静脉输液（含药物配置）", "amount": "12.50", "charge_type": "按次", "charge_type_inferred": false, "occurred_at": "2026-03-12T09:20:00+08:00", "category_14": "11", "verdict": "bound", "order_no": "O20260312001", "execution_no": "E20260312001", "order_source_row_ref": "医嘱!2", "execution_source_row_ref": "护理执行!2", "matched_layers": ["精确键:医嘱号", "时间窗", "计费方式", "执行人"], "cross_day": false, "candidate_count": 1}
```

`source_row_ref` 形如「费用明细!2」，指 HIS 交付的这份费用明细工作表第 2 行；医嘱与执行记录各自带自己的行号出处。

### 样例数据

`tests/fixtures/admission_A.xlsx` 是**合成样例**（非院内真实数据），带真实导出常见的毛病：分页重复表头、金额为空的脏行、必填列缺值的脏行、GB18030 生僻字、跨自然日执行、同项目多医嘱导致的多解、计费方式为空需按项目码目录推断。

## 概念 / 实测对照

### 视觉目标

`docs/concepts/visual-target.md` 是结构化视觉目标卡（本环境无图像生成能力，**不伪造概念图**）：一屏一个主角 = 当前这笔费用的依据卡；冷灰底 + 靛蓝主色 + 语义四色；依据卡 > 归因结论 > 队列行的信息层级；数值列 `tabular-nums`；图标用内联 SVG 不用 emoji；令牌真源 `design-system/default/tokens.css`。

### 实测证据

以下都是 `python3 scripts/capture_screenshots.py` 真跑出来的画面（真起服务、真开 Chromium、真点主屏；终端图是 `cli replay` 的实际输出）：

![主屏满数据](docs/screenshots/01-main-ready-1440.png)
![加载态](docs/screenshots/02-loading.png)
![空态](docs/screenshots/03-empty-idle.png)
![错态·数据源不可用](docs/screenshots/04-error-datasource.png)
![提交成功带回执号](docs/screenshots/05-submit-success.png)
![提交失败·待办标红](docs/screenshots/06-pending-red.png)
![1440 档](docs/screenshots/07-width-1440.png)
![1024 档](docs/screenshots/07-width-1024.png)
![768 档](docs/screenshots/07-width-768.png)
![390 档](docs/screenshots/07-width-390.png)
![真实终端会话](docs/screenshots/08-terminal-replay.png)
![解释单导出片段](docs/screenshots/09-explanation-sheet.png)

> **诚实标注**：上面「视觉目标」是设计意图，「实测证据」是真实运行画面。两者在视觉细节上必然有差距——设计骨架先于业务实现落地，实测以最终实现为准；截图清单与机器可读明细见 `docs/screenshots/README.md` 与 `screenshots-manifest.json`。

## 架构与数据流

```
   收费科投递文件 (xlsx/csv)          HIS Oracle 只读视图          HIS 正式接口
            │                                │                          │
            └──────────► 取数适配层（三形态归一到同一内部结构）◄─────────┘
                                     │
                       ┌─────────────┴─────────────┐
                       │  FeeLine / OrderRef /      │
                       │  ExecutionRef / NoteSnippet│
                       └─────────────┬─────────────┘
                                     │
                        脏数据隔离区（带行号与原因，不进索引）
                                     │
                       ┌─────────────┴─────────────┐
                       │ 三路召回（精确键 / BM25 /  │
                       │ 内涵类别）→ RRF 融合 → 栅栏│
                       └─────────────┬─────────────┘
                                     │
                       ┌─────────────┴─────────────┐
                       │  四要素绑定：精确键 → 时间窗│
                       │  → 计费方式 → 执行人       │
                       │  （多解 → 歧义，拒判）     │
                       └─────────────┬─────────────┘
                                     │
             ┌───────────────────────┼───────────────────────┐
             ▼                       ▼                       ▼
      四项依据卡              《住院费用解释单》         退费申请（幂等写回）
      （每项带 HIS 行号）      （掩码导出 / 打印）      （回执号 / 待办队列）
                                     │
                       ┌─────────────┴─────────────┐
                       ▼                           ▼
                 审计台账（被拒绝的访问也记）   院内消息 webhook
```

### 关键不变量

- **住院号不落盘**：明文只在单次请求内存活，落盘的只有加盐 HMAC 关联键；导出物掩码。
- **多解不自动取第一条**：四要素匹配后仍有并列候选 → 判「歧义」，列候选交人工指定。
- **脏行不进索引**：金额为空、必填列缺值的行隔离留档并报行号，不参与归因。
- **写回要凭据与授权**：退费必须收费员逐条勾选、组长授权后才出站；未勾选或未授权的条目不出现在出站载荷里。
- **幂等**：同一笔退费重复提交不产生第二张单（幂等键 = 住院号哈希 + 费用行号 + 依据指纹）。
- **失败不静默**：数据源不可用时不出结论，不用旧缓存冒充新数据；写回失败进待办队列，不丢弃。
- **归档不丢数据**：滚动归档只搬不移除，按住院号分片搬进归档库，搬完仍可按主键与全文检索到。

## 安全与合规边界

- 只做**费用解释与凭据回溯**：陈述「项目名 + 金额 + 医嘱 / 执行 / 文书出处 + 归集口径」，**不给诊断与治疗建议**，不代签、不自动签字。
- 《住院费用解释单》每句话对应一个字段，由模板拼装，收费员人工复核后生效。
- 费用明细不得违规外流：导出统一掩码，访问与拒绝事件进审计台账；导出科室须在授权名单内。

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 全量回归 | `python -m pytest tests/ -q` | 退出码 0：811 passed |
| 竖切主路径可复现 | `python -m inpatient_fee_explain.cli replay --sample tests/fixtures/` | 已绑定 9 / 歧义待指定 1 / 未找到依据 0；`out/verdicts.jsonl` 10 行 |
| 明文住院号不落盘 | `grep -c 'ZY20260312001' out/verdicts.jsonl` | 0（只有 `admission_hash`） |
| 金标准指标 | `python3 scripts/eval_binding.py` | precision 0.955 / recall 1.000 / 拒判率 0.488，三门槛达标 |
| 算子指标 | `python3 scripts/eval_operators.py` | 算子 precision 1.000 / recall 1.000 |
| 端到端耗时 | `python3 scripts/bench_attribution.py` | 浏览器实测 P95 约 0.16 秒（门槛 3 秒），产出 `reports/benchmark.md` |
| 容量与归档 | `python3 scripts/bench_capacity.py` | ≥3000 费用行规模查询 P95 约 1.4 ms；归档后仍可查；产出 `reports/capacity.md` |
| 分片归档测试 | `python -m pytest tests/test_capacity_archive.py -q` | 14 passed（分片路由 / 归档可查 / 当前库变小） |
| 跨重启恢复 | `python3 scripts/check_restart_recovery.py` | 六项断言全 true，退出码 0 |
| 落地文件自检 | `python3 scripts/check_env_example.py` | 十项凭据位齐全且无真实值，退出码 0 |
| 令牌自检 | `python3 scripts/check_tokens.py` | 142 令牌 / 49 必备齐全，退出码 0 |
| UI 机检 | `python3 cf_ui_ref.py --audit inpatient-fee-explain/` | 全部通过（0 error / 0 warn） |

## 项目结构

```
inpatient-fee-explain/
├── README.md                     # 产品说明（本文件，面向医院岗位人员）
├── .env.example                  # 十项凭据位清单（无真实值）
├── requirements.txt / pyproject.toml  # 依赖与打包入口（fee-explain 命令）
├── qrcode.jpg                    # 公众号二维码（关注区块引用）
├── design-system/default/        # 设计令牌：tokens.css / tokens.json / MASTER.md
├── docs/
│   ├── DESIGN.md                 # 令牌清单、七态对照、图标与表格规范
│   ├── api-spec.md               # 出站字段规范：4 个端点、错误码、幂等键语义
│   ├── DEPLOY.md                 # 院内单机部署：systemd、权限、升级回滚
│   ├── rule-basis.md             # 规则依据清单（脚本生成，逐条可追溯）
│   ├── gold-standard.md          # 金标准口径：谁标的、门槛、防泄漏
│   ├── concepts/                 # 结构化视觉目标卡
│   └── screenshots/              # 12 张真实运行截图 + 机器可读清单
├── src/inpatient_fee_explain/
│   ├── models.py                 # 四类统一实体与边界强校验（FeeLine / OrderRef / ExecutionRef / NoteSnippet）
│   ├── adapters/                 # 取数三形态：投递文件（xlsx/csv）、Oracle 只读视图、HIS 正式接口
│   ├── index/                    # FTS5 倒排、中文 BM25、类别召回、RRF 融合、栅栏降级、分片归档
│   ├── binding/                  # 四要素绑定、歧义拒判、内涵矩阵、判定算子 R1–R11
│   ├── workflow/                 # 五步会话状态机、工具目录、步骤事件流
│   ├── outbound/                 # 出站客户端、幂等写回、解释单拼装与掩码导出
│   ├── audit/                    # 岗位策略闸门、审计台账、HMAC 与掩码
│   ├── serve.py                  # FastAPI 应用：/healthcheck、归因/依据卡/SSE/提交/导出
│   ├── cli.py                    # 运维通道：serve / doctor / index / replay / export
│   └── web/                      # 主屏：index.html / styles.css / app.js（无构建、不连 CDN）
├── scripts/                      # 评测、基准、容量、截图、自检脚本
├── reports/                      # 金标准矩阵、规则矩阵、benchmark、capacity（实测证据）
├── templates/explanation.html    # 解释单打印版式
└── tests/                        # 811 条测试 + 金标准 + 合成语料 + 协议替身
```

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)