# 住院费用解释系统 · 设计系统

> 本文件是界面实现的**硬约束**：颜色、字号、间距、圆角、阴影、动效时长一律走
> `design-system/default/tokens.css` 里的令牌；业务样式文件里除 `0`、`1px`、`100%`
> 外不出现裸值。与 `uis/UI_BASELINE.md`（医院信息系统视觉基线 v1）冲突时以基线为准。

- 令牌真源：`design-system/default/tokens.css`（CSS 变量）与 `design-system/default/tokens.json`（DTCG）
- 通用规则与组件说明：`design-system/default/MASTER.md`
- 体检命令：`python3 cf_ui_ref.py --audit .`
- 令牌自检命令：`python3 scripts/check_tokens.py`

---

## 一、视觉北极星

> **品类里最好的团队会怎么做**：Linear 的克制——一屏一个主角，颜色只用来标状态，
> 层级靠留白与字重而不是色块。**本产品自己的那一下**：像医院纸质交班本那样，
> 每一条结论都**带出处行号**，依据卡是主角，队列是配角。

| 项 | 取值 | 说明 |
|---|---|---|
| 底色 | `--color-bg-page` `#F7F8F8` | 比纯白柔和，长时间看不刺眼 |
| 卡片 | `--color-bg-surface` `#FFFFFF` | 靠 hairline 与轻阴影分层，不靠大色块 |
| 主色 | `--color-primary` `#2F5AA8` | 深靛蓝，只用于主按钮、选中态、关键数据 |
| 语义四色 | success `#067647` / warning `#B54708` / danger `#B42318` / info `#175CD3` | 状态专用，不作装饰 |
| 字体 | `--font-sans` 中文系统栈 | 院内网出不去，**不引任何联网字体** |
| 数字列 | `--font-mono` + `tabular-nums` | 金额右对齐，不跳字 |
| 留白 | 偏紧（`--space-2` / `--space-4` 为主） | 核查类产品，密度优先 |

---

## 二、一屏一个主角

主屏只有一个主角：**当前这笔费用的依据卡**。左右两侧与底部区域都是配角，
一旦出现两个同权重按钮或三块同等大小的卡片区，先合并或降级。

```
┌──────────────┬─────────────────────────────────────┬──────────────┐
│ 住院号检索   │  依据卡（主角）                      │ 解释单抽屉   │
│ + 待解释队列 │  ① 对应医嘱（带 HIS 行号）           │ （按需滑出） │
│  240px       │  ② 执行记录（时间 / 执行人）          │  打印 / 导出 │
│              │  ③ 病历片段（原文摘句）              │              │
│              │  ④ 归因结论（可解释 / 疑点 / 不可判定）│             │
├──────────────┴─────────────────────────────────────┴──────────────┤
│ 勾选区：逐条勾选需退费条目 + 组长授权位 + 提交（唯一 primary 按钮）  │
└────────────────────────────────────────────────────────────────────┘
```

规则：

1. 每屏 **一个** primary 按钮（提交退费申请）；其余一律次级或文字按钮。
2. 依据卡内部四段用 `--text-lg` / `--text-base` / `--text-sm` 三级字号区分，
   不靠四种颜色区分。
3. 队列行是配角：`--text-sm` 正文、`--text-xs` 次要信息、金额走 `--text-sm` + `tabular-nums`。
4. 不可判定、待人工指定这类状态走 `--color-text-secondary` + 图标 + 文字，
   **不新增第五种语义色**。

---

## 三、令牌清单

### 3.1 色彩

语义层只引用原始色板；具体色值只允许出现在 `tokens.css` 的原始色板段。

| 令牌 | 值 | 用途 |
|---|---|---|
| `--color-bg-page` | `#F7F8F8` | 页面底 |
| `--color-bg-surface` | `#FFFFFF` | 卡片、抽屉、弹窗 |
| `--color-bg-muted` | `#F1F4F5` | 表头、次级区块底 |
| `--color-bg-hover` | `#F4F6F7` | 表格行悬停 |
| `--color-bg-selected` | `#EDF2FA` | 选中行 / 选中依据项 |
| `--color-text` | `#1A1F24` | 主文字（不用纯黑） |
| `--color-text-secondary` | `#5B6670` | 说明、时间、来源、不可判定 |
| `--color-text-tertiary` | `#98A2AC` | placeholder、禁用态 |
| `--color-border` | `#E3E7EA` | 1px 分隔线（hairline） |
| `--color-primary` | `#2F5AA8` | 主按钮、选中态、关键数据 |
| `--color-primary-hover` / `-active` | `#26498C` / `#1E3C74` | 悬停 / 按下 |
| `--color-success` | `#067647` | 已闭环、可解释、绑定成功 |
| `--color-warning` | `#B54708` | 待确认、歧义待指定、临界 |
| `--color-danger` | `#B42318` | 违规疑点、失败、必须处理 |
| `--color-info` | `#175CD3` | 提示、说明、不可判定提示 |
| `--color-ring` | `#1E3C74` | 焦点环（与主色不同档） |

### 3.2 字体与字号

字号阶梯用 `rem`（Web 端不用 px 字号）：`--text-2xs` 0.6875rem / `--text-xs` 0.75rem /
`--text-sm` 0.8125rem / `--text-base` 0.875rem / `--text-lg` 1rem / `--text-xl` 1.25rem /
`--text-2xl` 1.625rem / `--text-3xl` 2rem。字重只用 `--weight-regular` 400 /
`--weight-medium` 500 / `--weight-semibold` 600。正文不小于 12px。

### 3.3 间距与栅格

`--space-1` 4px → `--space-10` 40px，以 8px 为主格；表格行高 `--size-row-default` 36px /
`--size-row-compact` 32px / `--size-row-clickable` 44px，表头 `--size-header` 40px；
侧边栏 `--layout-sidebar` 240px，内容最大宽 `--layout-content-max` 1280px。

### 3.4 圆角与阴影

`--radius-sm` 4px / `--radius-md` 6px / `--radius-lg` 10px；
`--shadow-1` 卡片 / `--shadow-2` 浮层抽屉 / `--shadow-3` 模态，**只有三级**。

### 3.5 动效

| 令牌 | 时长 | 只允许用在 |
|---|---|---|
| `--dur-1` | 120ms | 按钮按下、勾选、开关 |
| `--dur-2` | 180ms | 悬停、展开、tooltip |
| `--dur-3` | 240ms | 面板、抽屉、弹窗进出 |
| `--dur-4` | 320ms | 路由切换、视图过渡 |

缓动：`--ease-in` 入场 / `--ease-out` 出场 / `--ease-in-out` 位移。
动效只允许三处，超出即视为装饰。`@media (prefers-reduced-motion: reduce)` 已落在
`tokens.css`，降级后时长归零、只保留透明度变化。

---

## 四、七态对照表

每个可交互元素都要实现全部七态；只做默认态等于只做了演示。

| 元素 | 默认 | 悬停 | 按下 | 焦点可见 | 禁用 | 加载 | 空 / 错 |
|---|---|---|---|---|---|---|---|
| 主按钮（提交退费） | `--color-primary` 底 + 白字 | `--color-primary-hover` | `--color-primary-active` + 位移 1px + 阴影收紧 | `:focus-visible` 2px `--color-ring` 环 + 2px 偏移 | 50% 透明 + `cursor:not-allowed` | 文案换成「提交中…」+ 转圈 | 失败用 `--color-danger` 提示条 |
| 次级按钮（导出 / 打印） | 白底 + `--color-border` 描边 | `--color-bg-hover` 底 | 位移 1px | 同上 | 文字 `--color-text-tertiary` | — | — |
| 输入框（住院号） | 白底 + hairline | 描边转 `--color-border-strong` | — | 焦点环 + 描边转 `--color-primary` | 灰底 + 占位文字 | 查询中右侧转圈 | 住院号格式错：红框 + 「住院号应为 8–12 位数字」 |
| 表格行 | 白底 | `--color-bg-hover` 底 | — | 行内首个可点元素有焦点环 | 不可选行降为 `--color-text-tertiary` | 骨架屏行 | 空态给「本住院暂无费用行」+ 下一步动作 |
| 状态标签（可解释 / 疑点 / 不可判定） | 对应语义色文字 + 语义浅底 | — | — | — | — | — | 每种状态必带文字，不靠颜色单独承载含义 |
| 抽屉（解释单） | `--shadow-2` | — | — | 打开后焦点进抽屉，关闭后焦点回触发按钮 | — | 拼装中骨架 | 拼装失败给错误码与重试按钮 |

---

## 五、图标规范

- 图标一律用 **Lucide 风格的内联 SVG**（`stroke="currentColor"`，`stroke-width="2"`，
  `width/height` 取 `--size-icon-sm/md/lg`），随包提供，**不连 CDN**。
- **禁止把 emoji 当图标**——这是「像 demo」的最强信号，体检脚本按正则扫描。
- 图标与文字并排留 `--space-1` 4px；纯图标按钮必须带 `aria-label` 与 `title`。
- 本产品用到的图标清单：搜索（search）、文件（file-text）、时钟（clock）、
  护士/人员（user）、病历（clipboard-list）、告警（alert-triangle）、
  勾选（check）、叉（x）、打印（printer）、下载（download）、刷新（refresh-cw）、
  外链（external-link）、加载（loader）。

```html
<!-- 内联 SVG 写法：尺寸走令牌，颜色继承 currentColor -->
<svg class="icon" width="16" height="16" viewBox="0 0 24 24" fill="none"
     stroke="currentColor" stroke-width="2" stroke-linecap="round"
     stroke-linejoin="round" aria-hidden="true">
  <circle cx="11" cy="11" r="8"></circle>
  <path d="m21 21-4.3-4.3"></path>
</svg>
```

---

## 六、表格规范（核查类产品的核心组件）

- 表头 **粘性固定**（`position: sticky`），表头底 `--color-bg-muted`。
- 行悬停 `--color-bg-hover`，选中行 `--color-bg-selected`，两者可区分。
- 数值列（金额、天数、计数）右对齐 + `tabular-nums`（`.num` 类已内置）。
- 长文本（病历片段）截断加 `title` 或展开，**不换行撑破行高**。
- 行高 `--size-row-default` 36px；可点击行 44px。
- 超过 200 行的表格分页或虚拟滚动，不一次渲染。
- 空态给文案 + 下一步动作，不给一张空白页。

---

## 七、无障碍与降级

| 项 | 要求 |
|---|---|
| 焦点可见 | 每个可交互元素 `:focus-visible` 2px `--color-ring` + 2px 偏移；禁止 `outline: none` 了事 |
| 不靠颜色 | 状态同时带文字或图标（WCAG 1.4.1） |
| 对比度 | 正文 4.5:1；18px 以上文字与图形 3:1；焦点环与相邻色 3:1（WCAG 1.4.3 / 1.4.11） |
| 动效降级 | `prefers-reduced-motion: reduce` 时时长归零，只保留透明度 |
| 文本间距 | 不给含文字的元素设固定高度，正文行高 1.5、段距 2em（WCAG 1.4.12） |
| 中文排版 | 日期时间统一 `YYYY-MM-DD HH:mm`；金额千分位、两位小数 |

---

## 八、主屏骨架落地说明（任务 3）

本节记录灰度骨架实际落地时定下的决策，供任务 13（常驻服务）与任务 37（接业务）沿用。

### 8.1 令牌不复制两份

页面在 `src/inpatient_fee_explain/web/index.html`，令牌真源仍是
`design-system/default/tokens.css`。页面用相对路径 `../../../design-system/default/tokens.css`
引它，两条部署路径都落到同一份文件：

| 部署方式 | 解析结果 |
|---|---|
| 本地直开 `file://…/web/index.html` | 向上三级 → 项目内 `design-system/default/tokens.css` |
| 常驻服务挂 `web/` 到 `/`、`design-system/` 到 `/design-system` | `..` 收敛到根 → `/design-system/default/tokens.css` |

因此**常驻服务必须同时挂载 `design-system` 目录**，否则页面会没有令牌（样式全丢）。
`inpatient_fee_explain.web.tokens_path()` 已提供该路径的解析与缺失检查。

### 8.2 四区与主角

| 区域 | 角色 | 权重 |
|---|---|---|
| 待解释费用队列（左） | 配角 | 240px 侧栏，两列（项目·状态 / 金额） |
| 依据卡（中） | **主角** | 占满剩余宽度，四段依据各带 HIS 行号 |
| 解释单抽屉（右） | 配角 | 380px，≥1440 常驻、以下浮层滑出 |
| 勾选区（下） | 配角 | 整条底栏，唯一 primary 是「提交退费申请」 |

### 8.3 队列为什么做成两列

240px 侧栏塞不下「时间 / 项目 / 金额 / 状态」四列（实测会把金额与状态挤出视口）。
因此改为 **两列**：项目名一行，状态徽标 + 发生时间一行；时间在住院内年份固定，
显示 `MM-DD HH:mm`，完整值放 `title`。这是密度优先的取舍，不是省略信息。

### 8.4 七态落点

| 态 | 落点 |
|---|---|
| 默认 / 悬停 / 按下 | `.btn`（primary / secondary / ghost）、`.icon-btn`、`.viewswitch__btn`、`.rowref`、`.fee-row` |
| 焦点可见 | 所有可交互元素 `:focus-visible` → 2px `--color-ring` + 2px 偏移 |
| 禁用 | `.btn:disabled`（透明度令牌）；**提交按钮在加载 / 空态 / 错态下真的禁用**，不是只做样式 |
| 加载 | `.btn.is-loading`（文案换「提交中…」）、`.field.is-loading`（右侧转圈）、骨架屏 `.skeleton` |
| 空 | `.state--empty` + 下一步动作（重新拉取 / 回到队列） |
| 错 | `.state--error` + 错误码（`DATA_SOURCE_UNAVAILABLE` 等）+ 重试按钮；字段级错误走 `.field__error` 气泡 |

### 8.5 响应式四档

| 视口 | 布局 |
|---|---|
| ≥1440 | 三列：队列 240 / 依据卡 1fr / 解释单 380（常驻） |
| 1024–1439 | 两列 + 解释单浮层；顶栏折行；依据卡拿到全部剩余宽度 |
| 768–1023 | 两列 + 解释单浮层；顶栏折行；勾选区折行 |
| ≤767 | 单列纵向堆叠；解释单全屏滑出；依据事实一列 |
| ≤390 | 再收一档：项目名截断更短、检索框整行 |

### 8.6 动效只此四处

按钮按下 `--dur-1`、悬停 `--dur-2`、抽屉滑出 `--dur-3`、骨架微光 `--dur-skeleton`。
骨架微光属**加载指示**（不是装饰性动效），其余一律静态。
`prefers-reduced-motion` 下时长归零、骨架退化为静态底色。

### 8.7 演示状态机

顶栏「演示状态」四档（满数据 / 加载中 / 空态 / 错态）由 `body[data-view]` 驱动，
每个区域用 `data-when` 声明自己在哪一态可见。这是**界面状态**演示，
不接后端业务逻辑；真实数据流由任务 30 的 SSE 步骤事件驱动。

提交退费按钮在演示模式下**明确提示「未连接 HIS，未产生真实退费单」**，
不做假回执号，避免截图与演示被误读成真实写回。

---

## 九、交付前自检

- [ ] 令牌文件存在，且业务样式文件里没有裸色值 / 裸字号
- [ ] 每个可交互元素七态齐备，焦点环可见
- [ ] Web 端有 `prefers-reduced-motion` 降级块
- [ ] 表格数值列 `tabular-nums`
- [ ] 图标全部为内联 SVG，无 emoji
- [ ] 1440 / 1024 / 768 / 390 四档视口不塌
- [ ] 加载 / 空 / 错误三态都有真实画面（见 `docs/screenshots/`）
- [ ] 机检：`python3 cf_ui_ref.py --audit .` 0 error
