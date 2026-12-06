# 院内单机部署说明（docs/DEPLOY.md）

目标环境：医院内网一台 Linux 服务器（或信息科指定的内网虚机），只对本机 / 科室内网
提供 Web 工作台，数据落在本机盘上，不上外网、不依赖外部数据库服务、不需要模型服务。

文中以 `fee-explain` 作为运行账号、`/opt/fee-explain` 作为安装目录、`/var/lib/fee-explain`
作为数据目录；实际路径按院内规范替换，替换后同步改 systemd unit 与 `FEE_DATA_DIR`。

## 1. 前置条件

| 项 | 要求 | 说明 |
|----|------|------|
| 操作系统 | 主流 Linux（内核 4.x 以上） | 院内常见发行版均可；macOS / Windows 只用于开发验证 |
| Python | ≥ 3.10（开发与验证环境为 CPython 3.10） | 系统源版本过低时用院内软件源或 pyenv 装 3.10 |
| 磁盘 | ≥ 20 GB 可用 | 索引 + 审计 + 退费单据；数千行规模索引库约 24 MB，按年增长预留 |
| 内存 | ≥ 2 GB | 单进程 + SQLite，无外部服务 |
| 网络 | 到 HIS 只读视图 / HIS 接口网关可达 | 未开通写回权限时退费提交会如实报缺凭据 / 无权限 |
| 端口 | 默认 `127.0.0.1:8848` | 只监听本机；科室内网访问建议经院内反向代理 |

## 2. 安装

```bash
# 1) 建运行账号与目录
sudo useradd --system --home /opt/fee-explain --shell /usr/sbin/nologin fee-explain
sudo mkdir -p /opt/fee-explain /var/lib/fee-explain /srv/fee-explain/drop
sudo chown -R fee-explain:fee-explain /opt/fee-explain /var/lib/fee-explain /srv/fee-explain

# 2) 放代码（git clone 或院内制品包解压到 /opt/fee-explain）
sudo -u fee-explain git clone <院内制品仓库地址> /opt/fee-explain
#    或用制品包：sudo tar -xzf fee-explain-<version>.tar.gz -C /opt/fee-explain --strip-components=1

# 3) 建虚拟环境并装依赖
cd /opt/fee-explain
sudo -u fee-explain python3.10 -m venv .venv
sudo -u fee-explain .venv/bin/pip install --upgrade pip
sudo -u fee-explain .venv/bin/pip install -r requirements.txt
sudo -u fee-explain .venv/bin/pip install -e .

# 4) 凭据位：从 .env.example 复制后由信息科填写（不得提交到仓库）
sudo -u fee-explain cp .env.example /etc/fee-explain.env
sudo chmod 600 /etc/fee-explain.env
sudo editor /etc/fee-explain.env

# 5) 部署前自检：凭据位、视图列名、投递目录、数据库可写性
sudo -u fee-explain env $(grep -v '^#' /etc/fee-explain.env | xargs) \
  .venv/bin/fee-explain doctor
```

`doctor` 有任何一项不通过就不许起服务（systemd unit 里带 `--preflight`，见 §3）。
缺凭据时它会逐项点名缺哪一项，不会给一个「看起来能跑」的默认值。

## 3. systemd unit

写入 `/etc/systemd/system/fee-explain.service`：

```ini
[Unit]
Description=住院费用解释系统（本地 Web 工作台）
Documentation=file:///opt/fee-explain/README.md
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=fee-explain
Group=fee-explain
WorkingDirectory=/opt/fee-explain
EnvironmentFile=/etc/fee-explain.env
Environment=FEE_DATA_DIR=/var/lib/fee-explain
Environment=FEE_DROP_DIR=/srv/fee-explain/drop
ExecStartPre=/opt/fee-explain/.venv/bin/fee-explain doctor
ExecStart=/opt/fee-explain/.venv/bin/fee-explain serve --preflight --host 127.0.0.1 --port 8848
Restart=on-failure
RestartSec=5
TimeoutStopSec=30

# 只读系统、可写数据目录；不放开任何多余能力
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/fee-explain /srv/fee-explain/drop
UMask=0077

[Install]
WantedBy=multi-user.target
```

启用与开机自启：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now fee-explain
systemctl status fee-explain --no-pager
curl -sS http://127.0.0.1:8848/healthcheck
# 期望：{"healthcheck": "HEALTHCHECK STATUS: EVERYTHING OK!"}
```

> `ExecStartPre` 与 `--preflight` 是双保险：凭据缺失或视图列名漂移时**服务不起**
> （起一个查不出结论的服务，比不起更糟）。确需跳过请临时注释 `ExecStartPre`。

## 4. 目录与权限

| 路径 | 用途 | 权限 |
|------|------|------|
| `/opt/fee-explain` | 代码、虚拟环境、随包配置与设计令牌 | `fee-explain: fee-explain`，755 |
| `/etc/fee-explain.env` | 凭据位（地址 / 令牌 / 盐 / 策略文件路径） | `root: root`，600 |
| `/var/lib/fee-explain` | 索引、会话、审计、退费单据、导出物 | `fee-explain`，700 |
| `/var/lib/fee-explain/index/archive/` | 按住院号分片的归档库 | 同上 |
| `/srv/fee-explain/drop` | 收费科投递目录（xlsx / csv） | `fee-explain` 可读，投递方可写 |
| journald | 运行日志 | 由系统统一轮转 |

**不要**把凭据写进 unit 的 `Environment=` 行（`systemctl cat` 谁都能看到），
一律走 `EnvironmentFile`。数据目录不要挂在会被其他服务写入的共享目录里。

## 5. 日志

| 来源 | 位置 | 查看 |
|------|------|------|
| 服务运行日志 | journald | `journalctl -u fee-explain -f` |
| 自检报告 | 标准输出 | `journalctl -u fee-explain -n 200 \| grep -A20 doctor` |
| 审计台账 | `/var/lib/fee-explain/audit.sqlite3` | `fee-explain export --what audit --department 财务科 --out-dir <目录>` |
| 脏数据台账 | `/var/lib/fee-explain/data/dirty.sqlite3` | `fee-explain index --dirty-csv <CSV 路径>` 导给收费科核对 |

导出必须先过科室授权闸：科室不在 `FEE_EXPORT_DEPARTMENTS` 名单内直接拒绝，**零文件落盘**，
拒绝事件本身记进审计台账。

## 6. 升级

```bash
# 1) 停服务（先让在跑的归因收尾，最多等 30 秒）
sudo systemctl stop fee-explain

# 2) 备份数据与配置
sudo tar -czf /var/backups/fee-explain-$(date +%F).tar.gz \
  -C /var/lib fee-explain -C /etc fee-explain.env

# 3) 换代码（制品包解压覆盖，或 git checkout <tag>）
sudo -u fee-explain git -C /opt/fee-explain fetch --tags
sudo -u fee-explain git -C /opt/fee-explain checkout <tag>

# 4) 装依赖（requirements 有变化时才需要）
sudo -u fee-explain /opt/fee-explain/.venv/bin/pip install -r /opt/fee-explain/requirements.txt
sudo -u fee-explain /opt/fee-explain/.venv/bin/pip install -e /opt/fee-explain

# 5) 先自检再起服务
sudo -u fee-explain bash -c 'set -a; . /etc/fee-explain.env; set +a; \
  /opt/fee-explain/.venv/bin/fee-explain doctor'
sudo systemctl start fee-explain
curl -sS http://127.0.0.1:8848/healthcheck && journalctl -u fee-explain -n 50 --no-pager
```

升级前必读：`docs/api-spec.md` 若有字段变更，先与 HIS 厂商对齐再升；
数据库结构变化由启动时幂等建表脚本处理，不需要手工迁移。

## 7. 回滚

```bash
sudo systemctl stop fee-explain

# 代码回退到上一个版本
sudo -u fee-explain git -C /opt/fee-explain checkout <上一个 tag>
sudo -u fee-explain /opt/fee-explain/.venv/bin/pip install -r /opt/fee-explain/requirements.txt

# 数据回退（仅当新版本改过数据且确认要丢弃新数据时）
sudo tar -xzf /var/backups/fee-explain-<日期>.tar.gz -C /

sudo systemctl start fee-explain
curl -sS http://127.0.0.1:8848/healthcheck
```

回滚的判断口径：只要 `/healthcheck` 不通、`doctor` 不通过、或归因结论与升级前
逐条对不上，就回滚 —— 界面能用但结论不对，比不能用更危险。

## 8. 上线后第一次验收

```bash
# 竖切可复现：读投递样例 → 一条带 HIS 行号出处的绑定结论
sudo -u fee-explain bash -c 'set -a; . /etc/fee-explain.env; set +a; \
  cd /opt/fee-explain && .venv/bin/python -m inpatient_fee_explain.cli replay --sample tests/fixtures/'

# 浏览器打开工作台（本机或经院内反代）
#   http://127.0.0.1:8848 → 选岗位 → 输住院号 → 点「查依据」→ 依据卡四项带出处
```

真实住院号首次查询后，核对三件事：依据卡的四个出处能点回原文行号、
解释单能打印、退费提交拿到 HIS 回执号（未开通写回权限时如实报缺权限，不是假成功）。
