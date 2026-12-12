# 政务新闻聚合平台

自动抓取全国政务要闻，经三层去重与 AI 解读后，提供新闻流、政策走向分析、管理后台与每轮执行报告，并通过飞书等渠道推送摘要。本机（Mac mini）常驻运行，抓取、解读、报告与兜底守护相互解耦，全程无人值守。

- **覆盖范围**：150 个源配置（149 个启用）——国家部委 27 家、广东省 21 地市及广州 11 区、中国香港/中国澳门/中国台湾地区 4 个官方渠道、广东以外 30 个省级单位、山东与辽宁地市及山东区级源。
- **运行方式**：每日 12:00 / 21:00 两轮自动抓取；解读由独立常驻进程持续消化；09:00 存活心跳、每 30 分钟兜底守护。
- **技术栈**：Python 3.13 · FastAPI · SQLAlchemy · APScheduler · httpx · SQLite · ECharts。

## 仓库结构

```text
.
├── README.md                 # 本文件（仓库入口）
├── docs/                     # 需求文档、技术方案、源探测数据
├── news-app/                 # 主应用：抓取 / 解读 / Web / 调度
│   ├── app/                  # 业务代码（crawler、ai、api、报告等）
│   ├── web/                  # 前端页面（新闻流、趋势看板、后台）
│   ├── scripts/              # 常驻服务与运维脚本
│   ├── tests/                # unittest 测试套件
│   ├── .env.example          # 配置模板（复制为 .env 后填写）
│   └── README.md             # 完整技术与运维文档（首选阅读）
└── publish-app/              # 由脚本生成的线上只读快照，不纳入版本控制
```

## 快速开始

从零部署（首次在新机器上运行）：

```bash
cd news-app
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-crawler.txt
cp .env.example .env
chmod 600 .env
# 编辑 .env：至少填写 ADMIN_PASSWORD、AUTH_SECRET、AI_API_KEY 与通知渠道
.venv/bin/python scripts/run_tests.py          # 运行测试，确认环境正常
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8300
```

- 抓取端依赖 `requirements-crawler.txt` 中的 `quickjs` / `websockets`，部分政务站还需本机 Chrome；发布快照只装 `requirements.txt`，不含抓取能力。
- 项目自带 CPython 3.13（`runtime/`，不进 Git）。本机正式部署由 launchd 托管，安装方式与脚本见 [完整文档](news-app/README.md#快速开始)。

## 页面入口

服务默认监听 `127.0.0.1:8300`，登录口令取自 `.env` 的 `ADMIN_PASSWORD`。

| 地址 | 用途 |
| --- | --- |
| `/` | 新闻流：多级地区筛选、类型/主题/搜索、分页、详情与单篇手动解读 |
| `/trends.html` | 政策走向看板：发布量、主题热度、类型分布、地市排行、政策信号链与热力图 |
| `/admin` | 管理后台：手动触发抓取/解读、源管理、复核队列、执行报告 |
| `/reports/` | 历史执行报告、周报、月报；`latest.html` 恒为最新一轮 |

## 数据流水线

```text
抓取（httpx + curl 兜底，html/rss/json，WAF 挑战求解）
  → 列表/正文清洗（同站过滤、噪音剥离、日期兜底）
  → 三层去重（URL 归一化 → 标题指纹 → SimHash64）
  → SQLite 入库 → AI 解读（分级模型、重试、402 备用通道）
  → JSON API + Web 前端
  → 每轮收尾：数据库热备 → 执行报告（HTML/MD）→ 飞书推送
```

关键机制包括三层去重、创宇盾/EO 挑战求解、无正文链接 30 天豁免、轮次互斥锁与单实例 flock 保护。完整设计与踩坑记录见 [架构与数据流水线](news-app/README.md#架构与数据流水线)。

## 配置

所有运行参数集中在 `news-app/.env`，模板见 [`news-app/.env.example`](news-app/.env.example)。主要分组：

| 分组 | 关键项 |
| --- | --- |
| 认证 | `ADMIN_PASSWORD`、`AUTH_SECRET`（独立签名密钥）、`AUTH_TOKEN_EXPIRE_HOURS` |
| AI | `AI_PROVIDER`、`AI_API_KEY`、`AI_MODEL`、`AI_MODEL_STRONG`、备用通道 |
| 抓取 | `FETCH_CONCURRENCY`、`FETCH_DELAY_SECONDS`、去重阈值、定时时刻 |
| 通知 | `NOTIFY_CHANNEL`、`NOTIFY_WEBHOOK`、`NOTIFY_SECRET`、`REPORT_PUBLIC_URL` |
| 运维 | `DATABASE_URL`、`BACKUP_KEEP_DAYS`、`BACKUP_MIRROR_DIR`、守护与心跳参数 |

AI 模型的 provider、API Key 等也可在后台「AI 模型配置」页在线修改，保存后下一条请求即生效。配置项逐项说明见 [完整文档](news-app/README.md#配置项env)。

## 测试

```bash
cd news-app
.venv/bin/python scripts/run_tests.py
```

标准库 `unittest`，约 120 个用例、0.3 秒。请始终使用上述入口或带 `-t .` 的 discover 命令，避免测试库隔离失效误伤生产数据（原因见 [完整文档](news-app/README.md#测试)）。

## 运维与发布

- **常驻服务**：`~/Library/LaunchAgents/` 下的多个 plist 分别托管 Web 服务、解读守护、09:00 心跳与 30 分钟兜底守护；安装脚本见 `news-app/scripts/`。
- **数据库热备**：每轮以 SQLite `backup()` 生成当天快照，默认保留 14 天，可选异地镜像。
- **在线只读快照**：`news-app/scripts/build_publish.py` 生成 `publish-app/`，以 `PUBLISH_MODE=1` 运行，不抓取、不推送、后台写操作返回 403。
- **云服务器**：需更换强口令与独立 `AUTH_SECRET`、按需切 PostgreSQL、用 systemd + nginx 反代并配置 HTTPS。

## 安全说明

- `.env`、密钥、数据库、日志、备份与 `publish-app/` 均已由 `.gitignore` 排除；**仓库只存代码，不能替代数据备份**。
- 口令与通知凭据仅存本地 `.env`（权限 600），切勿写入仓库。
- 后台登录采用 HMAC 无状态令牌，含按 IP 失败锁定与弱口令拒绝启动；API 文档接口已关闭，报告目录需要鉴权。

## 文档

- [完整技术与运维文档](news-app/README.md) —— 源覆盖、去重/WAF 实现、报告与周月报、守护机制、发布与加固细节
- [需求文档 v1](docs/需求文档-v1.md)
- [技术方案 v1](docs/技术方案-v1.md)

> 项目定位为「精要闻」：每个源只取一个主新闻栏目，稳态日增数十至上百篇，SQLite 足以承载。若转向全量政务信息采集，需评估 PostgreSQL 与多 worker 架构。
