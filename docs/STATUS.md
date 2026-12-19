# 个人版进度（对照 docs/PROJECT_SPEC.md）

更新：2026-12-16，分支 `claude/personal-edition`。所有数字都在合成数据和脚本化模型上测得，不代表真模型的效果。

当前基线：579 个测试全部通过（含 Postgres 上的持久化测试），离线评测 Golden Set 150/150、安全用例 28/28，和已提交的基线相比没有任何题从通过变成不通过。前端 6 个组件测试通过。

## 开发顺序（第 14 节）

| 步 | 内容 | 状态 | 怎么验证的 |
|---|---|---|---|
| 0 | 带上本机没提交的文件，跑通测试和评测 | 部分完成 | 那几个文件只在原来那台电脑上。`serve.py`、`export.py`、真模型评测和冒烟脚本已按规格重写（`api/serve.py`、`observability/export.py`、`evals/live.py`、`scripts/claude_smoke.py`）。如果原来的版本更好，从那台电脑推上来替换即可 |
| 1 | Dockerfile + `compose.yaml` | 已完成，待 CI 验证 | 旧的 `Dockerfile.local` 不在仓库里，已重写：多阶段构建（Node 构建前端，Python 运行，非 root）。开发环境拉 Docker Hub 镜像被限流（429），所以没在本地 `docker compose up`；CI 的 `container` 任务会启动整套服务、访问 `/healthz`、问一个问题，并检查 API 容器重启后草稿还在 |
| 2 | checkpoint 和业务表换 Postgres | 已完成 | 一个 `FINOPS_STORE_URL=postgresql://…` 同时管业务表、`PostgresSaver` 和 `PostgresStore`。在真 Postgres 16 上测过：重启后等待确认的草稿能提交并开出工单；追问能继续；记忆能读出来 |
| 3 | 接 Claude API，冒烟 + 8 道真模型题 | 代码就绪，没跑 | 要你的 API key，并且会产生费用（8 题约 1 美元）。命令见下方 |
| 4 | 长期记忆 | 已完成 | 第 8 节的 4 条验收都有端到端测试，见 `tests/memory/test_memory_acceptance.py` |
| 5 | 真 embedding 和重排模型 | 适配器完成，真模型没跑 | 新增 bge-small-en-v1.5（fastembed）和 gte-reranker-modernbert-base（ONNX int8），用环境变量切换。模型要从 huggingface.co 下载，开发环境的网络不允许，所以只用假模型测了接口。对比报告命令：`python -m finops_agent.evals.compare_retrieval` |
| 6 | 图表处理 | 已完成 | 10 张合成图表放进真实生成的 PDF。7 张数字和页面文字一致，进入索引；3 张故意对不上或页面没有数字，被拦下等人审核。审核通过后才入库，拒绝的永不入库 |
| 7 | 前端 | 已完成（按要求改用 React + TypeScript，不用 Streamlit） | `web/`。Vitest 6 个组件测试；在 Chromium 里实测了一遍从提问到开工单，以及点候选项回答追问，控制台没有错误 |
| 8 | Phoenix 看 trace | 已完成，Phoenix 本身没起 | OTLP 导出到一个本地收集器测过：用一个 request ID 能找到整个请求的所有 span，带 token 数；不含 token、问题和答案原文。`docker compose --profile observability up` 启动 Phoenix |
| 9 | GitHub Actions | 已完成 | CI 增加：前端检查、Postgres 服务、容器冒烟，以及"故意放一个错误金额，流水线必须失败"。本地验证过：正常评测退出码 0；放了错误金额的评测退出码 1，被标出的题是 `story-credit` |
| 10 | 部署到云主机 + HTTPS + 密码 | 配置完成，没部署 | `deploy/`：Caddy 自动申请 HTTPS 证书，除 `/healthz` 外所有路径都要密码，API 端口不再对外开放。真正部署需要你的服务器和域名 |

## 第 13 节的坑

| 坑 | 处理 |
|---|---|
| 真模型会跳过工具 | 原有：代码补查必要信息，查不到就拦下。没改动 |
| checkpoint 放在容器里 | 放到 Postgres 的持久卷里 |
| 演示授权重复插入 | 授权写入改成幂等，重复启动不会再多插 |
| 内存一直涨 | span 缓存改成有上限（默认 5000，`FINOPS_TRACE_BUFFER`） |
| 数据库升级 | 持久化测试在 Postgres 上跑；旧库会自动补上新列，旧的默认口径表会迁移到记忆里 |
| trace 里的敏感信息 | 加了默认关闭的开关 `FINOPS_TRACE_CONTENT=1`，打开后只放脱敏后的问题和答案 |
| "今天"是固定的 | `serve.py` 默认 2026-06-22，`FINOPS_AS_OF=system` 改用真实日期 |

## 需要你来做的

1. **真模型（第 3 步）**：先在 Claude Console 设月度上限，然后：
   ```bash
   FINOPS_MODEL_PROVIDER=anthropic ANTHROPIC_API_KEY=... python scripts/claude_smoke.py
   ```
   ```bash
   FINOPS_MODEL_PROVIDER=anthropic ANTHROPIC_API_KEY=... python -m finops_agent.evals.live --yes
   ```
2. **真 embedding / 重排（第 5 步）**：在能访问 huggingface.co 的机器上：
   ```bash
   pip install -e ".[models]"
   ```
   ```bash
   python -m finops_agent.retrieval_service.prebuilt embed --model BAAI/bge-small-en-v1.5
   ```
   ```bash
   FINOPS_EMBEDDING_MODEL=BAAI/bge-small-en-v1.5 FINOPS_RERANK_MODEL=gte-reranker-modernbert-base python -m finops_agent.evals.compare_retrieval
   ```
3. **部署（第 10 步）**：按 `deploy/README.md` 操作。
4. **原来电脑上没提交的文件**：如果还要用原来的版本，推上来之后对照这里重写的版本取舍。

## 生产化（在资料之外补的）

| 项 | 做了什么 | 怎么验证的 |
|---|---|---|
| 身份认证 | 可以接组织的 OpenID Connect 身份提供方（Entra ID、Okta、Keycloak 等）：API 用提供方公布的公钥（JWKS）验证 token，支持轮换密钥，并限制重新拉取的频率；前端用授权码 + PKCE 登录。演示模式的签名密钥存在持久卷的文件里（权限 0600），重启或多进程都不会让已发的 token 失效 | 本地起一个模拟身份提供方测试轮换、伪造密钥、错误 issuer/audience；CI 检查容器重启后旧 token 仍可用 |
| 运维接口 | `/readyz` 逐项检查数据库、checkpoint、记忆、成本数据、文档索引；`/metrics` 输出 Prometheus 指标；每个响应带 `X-Request-ID`，JSON 日志带请求 ID，不含问题、答案、金额和 token；请求体超过 64 KiB 拒绝 | 测试 |
| 防滥用 | 每个用户每分钟请求数（默认 30）和每天模型 token 预算（默认 100 万，存在数据库里，多进程共享），超出返回 429 和 `Retry-After`，不调用模型和工具 | 测试，包括"被拒的请求没有调用任何模型" |
| 数据库迁移 | Alembic 管理表结构，启动时自动升级；Postgres 上用 advisory lock 防止多进程同时升级；旧库能识别并带数据升级 | 测试会在迁移和代码里的表定义不一致时失败；Postgres 上也测了 |
| 告警 | Prometheus 规则：工具失败率 5 分钟超 5%、简单问题 P95 超 10 秒、多步问题 P95 超 30 秒、模型回复失败、请求失败率、API 宕机 | promtool 校验 + 单元测试（CI 里跑） |
| 备份 | 每晚 `pg_dump`，确认能列出内容才算成功，保留 14 天 | 在 Postgres 上备份后恢复到另一个库，数据一致 |
| 线上抽查 | 每天稳定抽 5% 的回答，加上所有高风险建议（生产环境，或关键性为 high/critical），进入人工审核队列；管理员在界面上评判；判错的可以导出，作为新评测题的素材 | 测试 |
| 安全扫描 | CI 里跑 pip-audit、npm audit、Trivy 镜像扫描，高危和严重漏洞（有修复版本的）会让 CI 失败；Dependabot 每周提依赖更新 PR | 本地 pip-audit 和 npm audit 都没有发现已知漏洞 |

### 第二轮补的（2026-12-17）

| 项 | 做了什么 | 怎么验证的 |
|---|---|---|
| 节省兑现跟踪 | 资料第 10 节第 8 条：工单完成后，比较变更前最后一个完整月和变更后第一个满 30 天的完整月（两个月都已结账），按天折算成月，对比估计节省；资源被删除的按 0 计；币种不同不给比例。金额来自查询服务，带 fact ID。管理员在 `/v1/admin/savings` 查看 | 测试，包括合成数据上的端到端运行 |
| 数据新鲜度 | 各来源已发布的最新月份对比发布截止日（默认次月 25 日）；逾期在 `/readyz`、`/metrics` 显示，6 小时后告警。不会让服务变成未就绪 | 测试 + promtool |
| Golden Set | 198 题（新增 48 道"为什么变化"题，标准答案由独立 SQL 算出），留出 41 题；基线已更新 | 198/198 通过 |
| 登录续期 | 接身份提供方时，过期前一分钟用 refresh token 续期；退出时同时退出身份提供方 | 前端测试 |
| 全局限流 | 配了 `FINOPS_REDIS_URL` 时每分钟限流在 Redis 里，所有进程共享；Redis 不可用时放行并计数 | 用真实 Redis 7 测过 |
| Jira | 真实 Jira 适配器（Cloud 和 Data Center），按 proposal 标签去重，节省跟踪读取 Jira 的解决状态 | 用内存模拟 Jira 测试，包括长时间故障和一次限流后恢复 |
| 审计防篡改和数据保留 | 审计日志哈希链（改、删、插都能发现）；保留策略：问题原文 180 天后清空，任务 400 天后删除，审计保留 7 年 | 测试，包括 Postgres 上 4 个进程并发写 |
| 发布流程 | CI 通过后发布镜像到 GHCR，附 SBOM 和构建来源证明，用 cosign 签名；服务器可以直接拉签名镜像 | actionlint 检查通过；要合并到 main 后才会真正运行 |
| 压测 | 压测和成本测量工具；发现单进程上限约 5 请求/秒，加了多进程设置；还发现并修复了多进程首次启动时 LangGraph 建表的竞争问题 | 4 进程 + Postgres + Redis：10.75 请求/秒，8 并发 P95 1.6 秒，0 错误 |

### 第三轮补的（2026-12-19，资料里"以后再加"的功能）

| 项 | 做了什么 | 怎么验证的 |
|---|---|---|
| 成本异常检测 | 每个项目、每个服务、每个币种，最近一个已结账月比前 3 个月中位数高出至少 20% 且至少 1000（可配置）就记为异常；只看上涨；用 `compare_periods` 拆成用量、单价、一次性调整，拆分加起来等于涨幅。结果存表，界面上"Anomalies"页可确认；只能看到自己范围内的项目 | 合成数据上找到 PRJ-0105（一次性调整）和 PRJ-1008（用量增长），没有误报下降和平稳增长的项目；测试 |
| 分摊解释（POL-FIN-007） | 新工具 `explain_allocation`：共享池（`PRJ-SHARED-*`、未打标签、`UNKNOWN`）按各项目直接摊销成本占比分摊，给出直接成本、共享池、占比、分摊额、全口径成本和共享池构成，每个数都有 fact ID。问题里出现 fully loaded / shared cost / allocation 时，由代码（不是模型）路由到这个工具，答案注明政策和摊销口径 | 测试的期望值用独立 SQL 算；越权、未结账月份、共享项目本身都被拒绝；端到端测试 |
| 通知服务 | 发件箱表（去重、最多重试 5 次），渠道：日志、Slack/Teams webhook（只允许 https）、SMTP 邮件（按部门路由）。新异常、数据逾期、工单创建都会通知 | 测试 |
| 小完善 | `/v1/me`（前端用它判断管理员）；Alertmanager 配置模板（monitoring profile 一起启动，接收方留给你填，密钥放在 git 忽略的文件里）；备份上传到 S3 或兼容存储（`backup-upload`） | amtool / promtool 校验（CI 里也跑）；上传脚本用假 aws 命令试过参数 |

### 第四轮补的（2026-12-19，接真实账单的准备）

| 项 | 做了什么 | 怎么验证的 |
|---|---|---|
| 账单接入 | `python -m finops_agent.ingestion load`：读 FOCUS 格式的导出（CSV 或 Parquet，AWS 和 Azure 都能导出这种格式），检查必填列、账期、金额、日期、费用类别、汇率（不合格就不导入），标签缺失、项目不在登记表、重复行作为警告报告；金额先精确求和再四舍五入到分，舍入差额放进该账户最大的一行，保证总额等于发票；在副本上处理，最后原子替换文件。运行中的服务不用重启就能看到新月份 | 把合成数据的一个月导出成 FOCUS 再导回，每个项目的金额完全不变；Parquet 和 MAP 类型标签；新币种需要汇率 |
| 对账 | 每个计费账户、每个币种的 BilledCost 合计要和发票一致（默认误差 0.01）；缺发票、发票没有对应账单、金额不符，都不发布这个月份，原文件不变，并发通知；对账结果存在 `gold_reconciliation` | 测试：不平、缺发票、多出的发票都会拦住，文件字节不变 |
| 参考数据 | `init` 建空的 Gold 文件，`register` 从 CSV 导入部门、项目和预算（检查重复、部门不存在、日期、币种）；项目从登记表移除后，它的成本归到 UNKNOWN | 测试：从空文件开始 → 登记 → 导入一个月 → 智能体回答直接成本和全口径成本 |
| 防止误删真实数据 | 启动时以前发现版本不对会删掉 Gold 文件重建合成数据；现在含有真实账单的文件永远不会被删除，`FINOPS_GOLD_SYNTHETIC=0` 时文件不存在就报错，不会生成合成数据 | 测试 |
| 部署 | compose 新增 `ingest` 任务；真实 Gold 放在持久卷上，API 和各个任务共用；备份时一起备份 Gold 文件并上传；输入文件模板在 `deploy/ingest-templates/` | compose 配置校验；备份脚本用假命令试过 |

### 第五轮补的（2026-12-19，运维）

| 项 | 做了什么 | 怎么验证的 |
|---|---|---|
| 备份恢复演练 | 每周把最新备份恢复到临时库，检查：所有表都在、迁移能跑、审计哈希链完整、备份里最后一条审计记录在线上的链里（证明是本系统的真实备份）、有数据；Gold 备份和线上同一快照的月份金额一致；备份超过 26 小时算失败；失败发通知；最后删除临时库 | 测试：被改过的备份、别的系统的备份、空备份、缺表、Gold 金额不同都会失败；在真实 Postgres 上跑了恢复 → 检查 → 删除的完整流程 |
| 运维手册 | `docs/runbook.md`：服务目标（SLO）、每条告警的含义和处理步骤、账单导入失败和恢复演练失败的处理、恢复备份、回滚、换密钥、限流；每条告警带手册链接 | promtool 测试 |
| 单次成本告警 | 资料里的目标约 5 美分一次：一小时内模型花费超过每次 5 美分就告警 | promtool 测试 |

### 还没做的

- **真模型、真 embedding、真实账单数据和部署**：同上面"需要你来做的"。导入工具已经有了，需要你提供 FOCUS 导出、发票汇总和部门/项目登记表。
- **厂商优化建议和承诺折扣覆盖率的导入**：优化类问题需要这两类数据，目前只有合成数据。
- **Alertmanager 接收方和备份存储桶**：模板和脚本都在，需要你提供接收方地址和存储桶、凭证。
- **用人工标注校准的 LLM 评审**：需要真实的人工标注数据。
