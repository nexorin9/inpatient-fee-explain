# UI 技术选型（Phase 2 研究产出 · 住院费用解释系统）

> 本文件由 `cf_ui_ref.py --brief` 生成骨架后**逐项填实**（Phase 2 产出）。六项决策缺一项，Phase 3 的契约检查报 `UI_UNDECLARED`。
> 硬约束见 `uis/UI_BASELINE.md`；生成产物见 `docs/ui-brief.md`、`design-system/default/`、`docs/DESIGN.md`。
> **交付形态（编排层锁定）**：常驻服务 + 实时界面 → 渲染栈必须落在**浏览器**，不得退回命令行。

## 场景

- **用户与岗位**：住院收费处**收费员**（主办，日频 + 事件驱动，高峰每天数十次，家属当面质疑时触发）；住院收费处**组长**（复核 / 授权退费）；财务科、医保办（只读消费依据卡与解释单）；信息科（运维与排障）。
- **使用设备与屏幕**：收费窗口**台机 / 一体机**，浏览器窗口常见 1280–1440 宽；主用视口 **1440 / 1024**，768 用于窗口收窄时的备用工位，390 为手机端**只读查看**（护士长在病区用手机看欠费口径与依据）。
- **单屏信息量**：左队列 20–40 行（待解释费用，5 列）、右依据区 4 张卡（每卡 4–6 个字段 + 1 个行号链接）、底部解释单预览（12–20 行版式）。**一屏一个主角 = 右侧当前这笔费用的依据卡**。
- **使用时长与频次**：单次 30 秒 – 3 分钟（家属在窗口等着，必须快），日频数十次；**高密度、低动效、无深色模式**。

## 决策一：渲染栈

- **选定**：**本地 Web 工作台** — FastAPI + uvicorn + 静态前端（原生 HTML / CSS / 少量原生 JS，**无构建步骤**）。SSE 推归因步骤事件。
- **备选与否决理由**：
  - **PySide6** 否决 —— 本产品与 HIS 之间是 Oracle 只读视图 + HTTP，**不需要文件系统 / 串口 / 打印驱动深度交互**；《解释单》的打印诉求用浏览器 `@media print` 即可满足。选 Qt 就必须额外维护 `theme.qss`，而 Qt 默认样式正是「像半成品」的最大来源，收益不抵成本。
  - **Electron / Tauri** 否决 —— 需要客户端安装与升级分发，院内窗口工位不具备条件，且交付体积与本问题无关。
  - **纯 CLI** 否决 —— 编排层已锁定「常驻服务 + 实时界面」，且现场是「家属站在窗口等着」，必须有一屏给人实时看。
- **与院内环境的约束**：内网离线部署，**不连任何 CDN**（字体 / 图标全部本地化）；依赖只有 Python + SQLite + 浏览器；服务常驻（`python -m inpatient_fee_explain.serve`），健康检查 `GET /healthcheck`（沿用源仓库路径，不改成 `/healthz`）；CORS 从环境变量 `ALLOWED_ORIGINS` 读（承自源 `sec_filings/.../api/app.py` 的环境变量 CORS 做法）。

## 决策二：组件与样式方案

- **选定（原生 / 轻量库 / 自建令牌层）**：**原生 HTML 元素 + 自建令牌层**。自建组件仅四类：① 依据卡（evidence card）② 勾选区（退款建议逐条勾选）③ 解释单预览抽屉（可打印版式）④ 粘性表头数据表。空 / 错 / 加载态各一组。
- **为什么不引重型 UI 框架**：Element Plus / Ant Design / Bootstrap 的默认皮肤恰恰是模板感的来源；本产品的信息密度与「一屏一个主角」要求靠自定义网格与令牌就能达成，引框架只增加 CSS 体积与皮肤覆盖成本。
- **令牌文件路径**：**`design-system/default/tokens.css`**（CSS 自定义属性；配套 `tokens.json` / `MASTER.md` / `docs/DESIGN.md`）。生成令牌**必须按 `uis/UI_BASELINE.md` 改写 6 处**：
  1. `--color-foreground` / `--color-card-foreground`：`#1E3A8A`（深蓝正文）→ 基线 `#1A1F24`；
  2. `--font-heading` / `--font-body`：`"Fira Code"` / `"Fira Sans"` → 中文系统栈（见决策三）；
  3. 语义四色：`destructive #DC2626` → 基线 `danger #B42318` / `warning #B54708` / `success #067647` / `info #175CD3`；
  4. `--color-background`：`#F8FAFC` → 基线 `#F7F8F8`；`--color-border`：`#DBEAFE` → 基线 `#E3E7EA`；
  5. 补齐基线字号阶梯 `--text-2xs:11px` → `--text-3xl:32px`（基数 **14** 而非 16）与行高（标题 1.25 / 正文 1.5 / 表格 1.35）；
  6. 补齐 `--space-1…--space-10`（4 基数 / 8 主格）、`--radius-*`、`--shadow-*`、`--duration-*` 三组令牌。

## 决策三：图标与字体

- **图标库（Lucide / Phosphor / Material Symbols），版本与打包方式**：**Lucide**，**内联 SVG**随包分发（不引 CDN、不引字体图标文件），保证离线可用。**emoji 不得作图标**——所有状态用图标 + 文字双编码（WCAG 1.4.1：不得用颜色单独承载含义）。
- **字体栈（中文四选一落地）**：
  `--font-sans: -apple-system, BlinkMacSystemFont, "PingFang SC", "HarmonyOS Sans SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif;`
  `--font-mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;`
  **不联网加载中文字体**（院内网通常出不去）。Windows 落到微软雅黑 / 等线，Mac 落到苹方。
- **数字对齐策略（tabular-nums 适用范围）**：**所有金额、计数、序号、行号、HIS 流水号**——即依据卡里的「HIS 行号」、解释单里的金额列、队列里的笔数——一律 `font-variant-numeric: tabular-nums`；正文中文不用。

## 决策四：动效

- **时长令牌（120 / 180 / 240 / 320）**：`--duration-1: 120ms` / `--duration-2: 180ms` / `--duration-3: 240ms` / `--duration-4: 320ms`。
- **用在哪三处（不要超过三处）**：
  1. **120ms** —— 按钮按下位移 1px（`transform: translateY(1px)`，只用 transform / opacity，走合成层）；
  2. **240ms** —— 依据卡逐条进场（stagger 40ms，只做 opacity + 轻微 translateY）；
  3. **320ms** —— 解释单预览抽屉进出。
  其余一律静态（hover 只改边框色 / 背景色，180ms）。
- **reduced-motion 降级方式**：`@media (prefers-reduced-motion: reduce)` 下全部动效降到 `0.01ms`、取消 stagger 与位移动画，SSE 推来的新证据卡直接替换内容不做进场动画。

## 决策五：数据可视化

- **图表库**：**不引图表库**。本产品一屏一个主角是「当前这笔费用的依据卡」，不是仪表盘；唯一的可视化是 **14 类费用归集占比条**（纯 CSS 宽度条 + `tabular-nums` 数字 + 图例文字，承载 R10 口径）。引 ECharts / Chart.js 只为一张条形图不值，且会带进模板感。
- **表格实现（粘性表头 / 虚拟滚动 / 导出）**：
  - 粘性表头：`position: sticky` + `top: 0`，表头 40px；标准行高 36px，可点行 44px；
  - 数值列右对齐 + `tabular-nums`；行悬停高亮；
  - **> 200 行分页**（本轮不引虚拟滚动，费用流水按次住院通常 < 200 行）；
  - 导出：队列与解释单支持 CSV / 打印（`@media print` 版式，住院号掩码，见 §安全）；
  - 空态给下一步动作（按钮 + 一句说明），不错态只给报错文案。
- **空态与错态文案**：
  - **空态**：「该住院号下没有费用明细 —— 请确认住院号是否正确，或检查 HIS 收费视图是否已同步」；
  - **错态四类**（与 §2.6 失败模式一一对应，不共用一句）：
    ① 「HIS 收费只读视图连不上（超时 / 账号无权限）—— 归因未执行，未使用缓存数据」；
    ② 「视图列名已变更，取数脚本需要更新 —— 已中止本次归因以免产出错误依据」；
    ③ 「投递文件编码不是 UTF-8 / GB18030，已隔离 N 行到脏数据区」；
    ④ 「HIS 退费接口超时，该笔已转入待提交队列，未重复提交」。

## 决策六：视觉验收方式

- **截图工具与视口（1440 / 1024 / 768 / 390）**：**Playwright**（`playwright install chromium`），截图脚本随仓库交付（`scripts/capture_screenshots.py`）；视口四档 **1440 / 1024 / 768 / 390**，桌面为主、390 覆盖病区手机只读场景。
- **必备状态截图（空 / 错 / 加载 / 满数据）**：≥ 4 张 —— ① 满数据（左侧队列有 20+ 行、右侧四张依据卡齐全）；② 空态（住院号无费用）；③ 错态（视图列名变更 / 接口超时）；④ 加载态（五步归因进行中，SSE 推事件、步骤条在走）。**截图前金标准回归必须全绿**。
- **评审依据（`uis/oil-ui/references/visual-review.md`）**：按该评审协议逐项过；机检 `python3 cf_ui_ref.py --audit <项目目录>` 必须 **0 error**（禁裸色值、禁裸字号、禁 emoji 图标、`:focus-visible` 齐备、`prefers-reduced-motion` 降级齐备）。

## 依据

- **参考仓库与条目（逐条给出 `uis/...` 路径）**：
  - `uis/UI_BASELINE.md` —— 硬约束（三条不可谈判、字号阶梯、间距栅格、语义四色、动效时长、验收清单）；
  - `uis/INDEX.md` —— 按场景取用路线（「要写一个核查工作台界面」「要定动效」「要做视觉验收」）；
  - `uis/modern-web-guidance/skills/modern-web-guidance/guides/visual-design/typography.md` —— 中文排版与行高；
  - `uis/oil-ui/references/design-direction.md` —— 「先删减，锁定主角与主动作」（一屏一个主角）；
  - `uis/oil-ui/references/visual-review.md` —— 截图评审协议；
  - `uis/material-web/tokens/` + `uis/ant-design/DESIGN.md` —— 4dp 栅格与 12–14–16–20–24–30–38 字号阶梯的对照依据。
- **取用命令（已实跑）**：
  ```bash
  python3 cf_ui_ref.py --brief "住院收费处费用解释工作台：检索一笔住院费用的医嘱/执行/病历依据，实时刷新归因步骤，生成可打印解释单" --stack web --out .
  python3 cf_ui_ref.py --design-system -p "住院费用解释系统" --query "fee attribution traceable evidence workbench dense table" --stack web --out .
  ```
  产出：`docs/ui-brief.md`、`design-system/default/{MASTER.md,tokens.css,tokens.json}`、`docs/DESIGN.md`。
- **与 `uis/UI_BASELINE.md` 的偏离项及理由**：**无偏离**。生成器给出的 `Claymorphism` 风格候选（软阴影 / 3D / 弹跳动效）已明确**禁用**——基线把 `serious/medical` 列为禁用场景，本产品属医疗核查类；采用 `Data-Dense Dashboard`（密度优先，grid-gap 8px、card-padding 12px、table-row-height 36px）+ `Flat Design`（无渐变无重阴影）的组合，配色取 `Analytics Dashboard` 候选并**按基线第四节改写为基线语义四色**。

---

*Phase 2 产出，随 `research.md` §8 一同作为 Phase 3 选型与设计令牌任务的输入。*

---

## 附：Phase 4 令牌落地对照（任务 2 实跑记录）

上表决策已全部落到 `design-system/default/tokens.css`（唯一令牌真源）与 `design-system/default/tokens.json`（DTCG 同值副本），令牌自检 `python3 scripts/check_tokens.py` 退出码 0。

| 决策要求 | 实际落地令牌名 | 状态 |
|---|---|---|
| 基线语义四色 | `--color-success` / `--color-warning` / `--color-danger` / `--color-info`（各带 `-subtle` 浅底） | 已落，取基线原值 |
| 中文字体栈 | `--font-sans` / `--font-mono` | 已落，无联网字体 |
| 字号阶梯 11→32 | `--text-2xs` … `--text-3xl`（**rem**）+ `--leading-tight/heading/body/table` | 已落，Web 端不用 px 字号 |
| 间距 4 基数 / 8 主格 | `--space-1` … `--space-10` + `--size-row-default/compact/clickable` + `--size-header` | 已落 |
| 圆角 / 阴影三级 | `--radius-sm/md/lg/pill` + `--shadow-1/2/3` | 已落，阴影只有三级 |
| 动效四档 | `--dur-1` … `--dur-4` + `--ease-in/out/inout` | 已落，**命名为 `--dur-*`（基线 §6 原名）**，非 `--duration-*` |
| 焦点环 | `--color-ring` + `--ring-width/--ring-offset` + `:focus-visible` 规则 | 已落，主色再深一档 |
| 降级与数字对齐 | `@media (prefers-reduced-motion: reduce)` 块 + `.tabular/.num` 规则 | 已落 |
| 主色 | `--color-primary` `#2F5AA8`（饱和度 57%，配白字 6.67:1） | 与 Phase 1 视觉目标卡一致 |

> 上文决策二第 6 条写的「`--duration-*`」按基线 §6 实际命名为 `--dur-1`…`--dur-4`，其余名称与决策一致。
