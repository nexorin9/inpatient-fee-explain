# 真实运行截图（docs/screenshots/）

本目录只放**真实运行画面**：真实终端会话输出、真实界面渲染、真实导出报告片段。

- 采集方式：`python3 scripts/capture_screenshots.py --out docs/screenshots`（Playwright 真起服务、真开 Chromium、真点一遍主屏）；
- 采集前置：全量回归必须全绿（`logs/task43-full-regression.log`：811 passed），否则截到的是没跑通的界面；
- **禁止**用概念图、设计稿或「事后效果图」冒充实测截图；概念侧在 `docs/concepts/`（本环境无图像生成能力，只有结构化视觉目标卡，不伪造概念图）。

## 截图清单

| 文件 | 说明 | 怎么来的 |
|------|------|----------|
| `01-main-ready-1440.png` | 主屏满数据：费用队列 + 依据卡四项 + 五步进度（1440 档） | 真起服务，输住院号、点一笔费用 |
| `02-loading.png` | 加载态：骨架屏 + 五步进度条 | 把归因响应压慢 2 秒后截取 |
| `03-empty-idle.png` | 空态：刚打开页面，未查询 | 页面首次加载 |
| `04-error-datasource.png` | 错态：数据源不可用（真实降级，不出结论） | 投递目录不存在，真走降级路径 |
| `05-submit-success.png` | 提交成功：带 HIS 回执号 | 勾选一条、填授权、提交 |
| `06-pending-red.png` | 提交失败：待办队列标红（pending_writeback） | HIS 一直 401，真失败真标红 |
| `07-width-1440.png` / `07-width-1024.png` / `07-width-768.png` / `07-width-390.png` | 四档宽度整页，均断言无横向溢出 | 同一次会话换视口宽度 |
| `08-terminal-replay.png` | 真实终端会话：`cli replay` 的实际输出 | 真跑命令，把实际输出按等宽字体渲染成图 |
| `09-explanation-sheet.png` | 《住院费用解释单》真实导出片段（住院号掩码） | 真跑 `render_explanation.py` 产出 HTML 后截图 |

机器可读清单：`screenshots-manifest.json`（逐张：文件名 / 说明 / 字节数）；
界面六态的采集细节与断言结果见 `capture-report.json`（`ok=true`、`console_errors=[]`、四档溢出 0）。

README 的「概念 / 实测对照」小节逐张引用本目录下的截图。
