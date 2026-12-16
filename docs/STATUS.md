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
