# Design System Master File

> **LOGIC:** When building a specific page, first check `design-system/pages/[page-name].md`.
> If that file exists, its rules **override** this Master file.
> If not, strictly follow the rules below.

---

**Project:** 住院费用解释系统
**Generated:** 2026-12-04 11:53:20
**Category:** Invoice & Billing Tool
**Token files:** `tokens.json` (W3C Design Tokens Community Group JSON).
**CSS variables:** `tokens.css` (`:root` custom properties).
Token files are master-level only; `--page` overrides do not emit tokens.
**Design Dials:** Variance 5/10 (Balanced / Modern) | Motion 4/10 (Standard) | Density 7/10 (Standard)

> **已按医院视觉基线改写（2026-12-04）**：本文件下方「Global Rules」各表已与
> `tokens.css` / `tokens.json` 对齐。**冲突时以 `tokens.css` 为准**，
> 并以 `uis/UI_BASELINE.md` 为最高约束。通用生成器给出的英文技术感字体
> （Poppins / Open Sans）与通用蓝已被替换：院内网不能联网取字体，
> 中文必须落到系统字体栈。

---

## Global Rules

### Color Palette

| Role | Hex | CSS Variable |
|------|-----|--------------|
| Primary | `#2F5AA8` | `--color-primary` |
| Primary Hover | `#26498C` | `--color-primary-hover` |
| Primary Active | `#1E3C74` | `--color-primary-active` |
| Primary Subtle | `#EDF2FA` | `--color-primary-subtle` |
| On Primary | `#FFFFFF` | `--color-text-on-primary` |
| Background | `#F7F8F8` | `--color-bg-page` |
| Surface / Card | `#FFFFFF` | `--color-bg-surface` |
| Muted Surface | `#F1F4F5` | `--color-bg-muted` |
| Row Hover | `#F4F6F7` | `--color-bg-hover` |
| Selected Row | `#EDF2FA` | `--color-bg-selected` |
| Foreground | `#1A1F24` | `--color-text` |
| Secondary Foreground | `#5B6670` | `--color-text-secondary` |
| Placeholder / Disabled | `#98A2AC` | `--color-text-tertiary` |
| Border | `#E3E7EA` | `--color-border` |
| Success | `#067647` | `--color-success` |
| Warning | `#B54708` | `--color-warning` |
| Danger | `#B42318` | `--color-danger` |
| Info | `#175CD3` | `--color-info` |
| Ring | `#1E3C74` | `--color-ring` |

**Color Notes:** 深靛蓝主色（机构识别色方向，饱和度 57% < 60%，配白字对比度 6.7:1），
与 Phase 1 视觉目标卡一致。语义四色状态专用，不得挪作装饰；状态不靠颜色单独承载，
必须同时带文字或图标。

### Typography

- **Heading Font:** 系统中文栈（`--font-sans`）
- **Body Font:** 系统中文栈（`--font-sans`）
- **Mono Font:** 编码列与数字列（`--font-mono`）
- **Mood:** 克制、密、可核对 —— 核查类工具优先信息密度与出处可读
- **Google Fonts:** 无。院内网出不去，**不引任何联网字体**。

```css
--font-sans: -apple-system, BlinkMacSystemFont, "PingFang SC",
             "HarmonyOS Sans SC", "Source Han Sans SC", "Microsoft YaHei",
             system-ui, sans-serif;
--font-mono: ui-monospace, "SF Mono", Menlo, Consolas, "Courier New", monospace;
```

字号阶梯（**用 rem，不用 px**）：`--text-2xs` 0.6875rem / `--text-xs` 0.75rem /
`--text-sm` 0.8125rem / `--text-base` 0.875rem / `--text-lg` 1rem /
`--text-xl` 1.25rem / `--text-2xl` 1.625rem / `--text-3xl` 2rem。
字重只用 400 / 500 / 600。

### Spacing Variables

*Density: 7/10 — Standard*

| Token | Value | Usage |
|-------|-------|-------|
| `--space-1` | `4px` | 图标与文字间距 |
| `--space-2` | `8px` | 相邻控件、紧凑单元格 |
| `--space-3` | `12px` | 表单行内间距 |
| `--space-4` | `16px` | 卡片内边距、常规区块间距 |
| `--space-5` | `20px` | 宽松卡片内边距 |
| `--space-6` | `24px` | 区块之间 |
| `--space-8` | `32px` | 大区块之间 |
| `--space-10` | `40px` | 页面顶部留白 |

表格行高三档：`--size-row-default` 36px / `--size-row-compact` 32px /
`--size-row-clickable` 44px；表头 `--size-header` 40px。

### Shadow Depths

| Level | Value | Usage |
|-------|-------|-------|
| `--shadow-1` | `0 1px 2px rgba(26,31,36,0.06)` | 卡片 |
| `--shadow-2` | `0 4px 12px rgba(26,31,36,0.10)` | 浮层 / 抽屉 |
| `--shadow-3` | `0 12px 32px rgba(26,31,36,0.14)` | 模态 |

阴影只有三级，靠 hairline（1px `--color-border`）而不是大色块做分层。

---

## Component Specs

> 下列片段**全部走令牌**，可直接作为任务 3 主屏骨架的实现底稿。
> 一律不出现裸色值、裸字号；焦点态用 `:focus-visible` + `--color-ring`。

### Buttons

```css
/* 主按钮：每屏只允许一个 */
.btn-primary {
  height: var(--size-control-md);
  padding: 0 var(--space-4);
  border: 1px solid transparent;
  border-radius: var(--radius-md);
  background: var(--color-primary);
  color: var(--color-text-on-primary);
  font-size: var(--text-base);
  font-weight: var(--weight-medium);
  transition: background var(--dur-2) var(--ease-in-out),
              transform var(--dur-1) var(--ease-in-out);
  cursor: pointer;
}

.btn-primary:hover { background: var(--color-primary-hover); }
.btn-primary:active {
  background: var(--color-primary-active);
  transform: var(--motion-press);   /* 位移 1px + 收紧阴影 */
  box-shadow: var(--shadow-1);
}
.btn-primary:disabled {
  opacity: 0.5;
  cursor: not-allowed;
  transform: none;
}

/* 次级按钮：白底 hairline */
.btn-secondary {
  height: var(--size-control-md);
  padding: 0 var(--space-4);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-bg-surface);
  color: var(--color-text);
  font-size: var(--text-base);
  transition: background var(--dur-2) var(--ease-in-out);
  cursor: pointer;
}

.btn-secondary:hover { background: var(--color-bg-hover); }
```

### Cards

```css
.card {
  background: var(--color-bg-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-1);
  padding: var(--space-4);
}

/* 依据卡 = 本产品的主角，卡内分区用 hairline 分隔而不是重阴影 */
.card__section + .card__section {
  border-top: 1px solid var(--color-border);
  margin-top: var(--space-3);
  padding-top: var(--space-3);
}
```

### Inputs

```css
.input {
  height: var(--size-control-md);
  padding: 0 var(--space-3);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-bg-surface);
  color: var(--color-text);
  font-size: var(--text-base);
  transition: border-color var(--dur-2) var(--ease-in-out);
}

.input:hover { border-color: var(--color-border-strong); }

.input:focus-visible {
  border-color: var(--color-primary);
  outline: var(--ring-width) solid var(--color-ring);
  outline-offset: var(--ring-offset);
}

.input[aria-invalid="true"] {
  border-color: var(--color-danger);
}
/* 错误提示就近显示在字段下方，写清错在哪、怎么改 */
.field__error {
  color: var(--color-danger);
  font-size: var(--text-xs);
  margin-top: var(--space-1);
}
```

### Tables

```css
.table { width: 100%; border-collapse: collapse; font-size: var(--text-sm); }

.table thead th {
  position: sticky;          /* 表头粘性 */
  top: 0;
  z-index: 1;
  background: var(--color-bg-muted);
  height: var(--size-header);
  font-size: var(--text-xs);
  font-weight: var(--weight-medium);
  color: var(--color-text-secondary);
  text-align: left;
}

.table tbody td {
  height: var(--size-row-default);
  border-bottom: 1px solid var(--color-border);
  line-height: var(--leading-table);
}

.table tbody tr:hover { background: var(--color-bg-hover); }
.table tbody tr[aria-selected="true"] { background: var(--color-bg-selected); }

/* 数值列：右对齐 + 等宽数字 */
.table td.num, .table th.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}
```

### Drawer / Modal

```css
.drawer {
  background: var(--color-bg-surface);
  box-shadow: var(--shadow-2);
  border-radius: var(--radius-lg);
  padding: var(--space-5);
  transform: translateX(var(--motion-slide));
  transition: transform var(--dur-3) var(--ease-out);
}

.modal {
  background: var(--color-bg-surface);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-3);
  padding: var(--space-6);
  max-width: 500px;
  width: 90%;
}
```

---

## Style Guidelines

**Style:** 克制、密、可核对（Data-Dense + Flat）

**Keywords:** 单主角、出处可点、hairline 分层、语义色只标状态、零装饰

**Best For:** 核查类中后台（费用核对、医嘱追溯、医保对账）

**Key Effects:** 粘性表头、行悬停、语义状态标签、依据卡逐条带出处

### Page Pattern

**Pattern Name:** 核查工作台（主屏 = 当前这笔费用的依据）

- **主角**：右侧依据卡，占最大视觉权重；左侧队列与底部勾选区是配角
- **区块顺序**：住院号检索 → 待解释费用队列 → 依据卡（医嘱 / 执行 / 病历片段 / 归因结论）→ 勾选区 → 解释单抽屉
- **主动作**：每屏唯一 primary = 「提交退费申请」；导出 / 打印为次级
- **出处**：每条依据右上角一个可点的 HIS 行号链接（回到原始记录行）

---

## Motion

**四档时长，只允许三处使用**（按钮按下 / 悬停展开 / 面板抽屉与路由切换）：

| 令牌 | 时长 | 用在哪 |
|---|---|---|
| `--dur-1` | 120ms | 按钮按下、勾选、开关 |
| `--dur-2` | 180ms | 悬停、展开、tooltip |
| `--dur-3` | 240ms | 抽屉 / 面板 / 弹窗进出 |
| `--dur-4` | 320ms | 路由切换、视图过渡 |

- 缓动：入场 `--ease-in` / 出场 `--ease-out` / 位移 `--ease-in-out`
- 位移幅度不超过 `--motion-slide`（16px，上限 24px），配合透明度 0→1
- **不引动画库**：原生 CSS transition 足够，GSAP / anime 一类不进场
- 动效只改 `transform` 与 `opacity`，不动 `width` / `height` / `top` / `left`
- `@media (prefers-reduced-motion: reduce)` 已在 `tokens.css` 落地：时长归零、只保留透明度

- [TIP] 归因五步进度用 `--dur-2` 的透明度渐变，不做逐条弹跳（核查场景下动效会让人以为是加载假象）
- [NO] 密集数据表上不要用回弹缓动，过冲在信息型界面上读起来不专业
- [NO] 不要用动效掩盖取数慢 —— 慢要用骨架屏与步骤进度条如实表达

---

## Anti-Patterns (Do NOT Use)

- [NO] Excessive decoration
- [NO] Complex shadows
- [NO] 3D effects

### Additional Forbidden Patterns

- [NO] **Emojis as icons** — Use SVG icons (Heroicons, Lucide, Simple Icons)
- [NO] **Missing cursor:pointer** — All clickable elements must have cursor:pointer
- [NO] **Layout-shifting hovers** — Avoid scale transforms that shift layout
- [NO] **Low contrast text** — Maintain 4.5:1 minimum contrast ratio
- [NO] **Instant state changes** — Always use transitions (150-300ms)
- [NO] **Invisible focus states** — Focus states must be visible for a11y

---

## Pre-Delivery Checklist

Before delivering any UI code, verify:

- [ ] No emojis used as icons (use SVG instead)
- [ ] All icons from consistent icon set (Lucide inline SVG)
- [ ] `cursor: pointer` on all clickable elements
- [ ] Hover states with smooth transitions (`--dur-1` / `--dur-2`)
- [ ] Light mode: text contrast 4.5:1 minimum
- [ ] Focus states visible for keyboard navigation (`:focus-visible` + `--color-ring`)
- [ ] `prefers-reduced-motion` respected
- [ ] Responsive: 1440 / 1024 / 768 / 390
- [ ] No content hidden behind fixed navbars
- [ ] No horizontal scroll on mobile

---

## 医院场景覆盖（`uis/UI_BASELINE.md` 优先，覆盖上方通用建议）

> **状态：已于 2026-12-04（任务 2）逐条改写完毕。** 通用生成稿的英文技术感字体、
> 通用蓝、px 字号、GSAP 动效与 emoji 列表标记均已清除；
> 真值以 `design-system/default/tokens.css` 为准，本表记录改写依据。

### 必须改写的项

| 项 | 通用生成 | 本项目取值 | 落地令牌 |
|---|---|---|---|
| 主色 | 常为 `#2563EB` 这类通用蓝 | 取机构识别色；饱和度控制在 60% 以下；主色只用于主按钮、选中态、关键数据 | `--color-primary` `#2F5AA8` |
| 强调色 | 常为亮橙 `#EA580C` | 至多保留一个，且不得用于装饰；告警一律走语义四色 | 取消强调色，状态全走语义四色 |
| 背景 | `#F8FAFC` 冷白 | `#F7F8F8`；卡片 `#FFFFFF`，靠 hairline + 轻阴影分层 | `--color-bg-page` / `--color-bg-surface` |
| 正文色 | `#1E293B` | `#1A1F24`；次要文字 `#5B6670`；占位 `#98A2AC` | `--color-text` 系列 |
| 字体 | 常见 Fira Code 等技术感字体 | 中文落到 PingFang SC / HarmonyOS Sans / Source Han Sans / Microsoft YaHei；等宽只用于编码与数字列 | `--font-sans` / `--font-mono` |
| 语义色 | 单一 destructive | 四色齐全：danger `#B42318`、warning `#B54708`、success `#067647`、info `#175CD3` | `--color-danger/warning/success/info` |
| 字号 | 常见 16px 起 | 界面基数 14px；阶梯 11/12/13/14/16/20/26/32；正文不小于 12px | `--text-2xs` … `--text-3xl`（**rem**） |
| 间距 | 4/8/16/24 | 保留，但表格行高按 36/32/44 三档 | `--space-1` … `--space-10` + `--size-row-*` |

### 必须补齐的令牌（通用生成常为空）

- `--font-mono`：表格数字列与编码列 [OK]
- `--radius-sm/md/lg`：4 / 6 / 10 [OK]
- `--shadow-1/2/3`：卡片、弹层、模态三级，禁止超过三级 [OK]
- `--dur-1..4` 与 `--ease-in/out/inout`：120/180/240/320ms [OK]
- `--ring`：焦点环颜色，与主色不同或加深一档 [OK]（`--color-ring` `#1E3C74`，与主色 `#2F5AA8` 不同档）

### 三条红线

1. 代码里除 `0`、`1px`、`100%` 外不得出现裸值，一律走令牌。
2. 每个可交互元素必须有焦点可见样式，`outline: none` 后必须补替代方案。
3. Web 端必须有 `prefers-reduced-motion` 降级；Qt 端必须有 `theme.qss` 覆盖十类以上控件。

### 验收

```bash
python3 cf_ui_ref.py --audit <项目根>
```

未通过项逐条修，不通过的交付视为未完成。
