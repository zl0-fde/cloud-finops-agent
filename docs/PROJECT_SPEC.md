# FinOps Agent 个人版：开发用项目资料

这份文件用来在云上继续开发 FinOps Agent 的**个人版**。把它放进代码仓库（例如 `docs/PROJECT_SPEC.md`），开发者或 AI 编程助手读完就能开工。

**技术路线**：直接用 LangGraph 开发，**不依赖 AgentCore**。业务规则和原项目一致，托管组件换成自己能跑的。

**标记**

| 标记 | 含义 |
|---|---|
| ［设计］ | 原项目的设计，业务规则照着实现；托管组件按第 3 节的对照表替换 |
| ［仓库］ | 现有代码仓库 `cloud-finops-agent` 里已经有的做法，沿用它的命名 |
| ［推荐］ | 设计里没写，这里补的建议，动手前先确认 |

**两条底线**
- 只用合成数据。不放真实账单、真实政策文档、真实人名、公司名和任何密钥。
- 第 12 节的数字是**目标**，不是这个版本测出来的结果。写 README 时不要当成实测。

---

## 1. 项目是什么

**要解决的问题**：一个有多家机构的医疗集团，同时用 AWS、Azure 和本地私有云。有人问"这个项目为什么超预算"，要先找分析师取账单，再找运营查预算、分摊规则和优化政策，来回多轮，要 1–3 天。

**做什么**：一个对话式 agent。用户用自然语言提问，它查真实成本、找出主要原因、核对政策，给出带来源的解释。需要时写一份优化建议草稿，由人确认后才开工单。

**不做什么**：不替人审批，不改任何云资源，不让模型写 SQL，不让模型算金额。

**三条规则**［设计］
1. 金额来自 SQL 工具，模型只负责理解和解释。
2. 权限、参数和审批由代码检查，不靠提示词。
3. 每个答案保留 query ID 和文档来源，答错了能查出是数据、检索还是生成的问题。

**用户和规模**［设计］：财务、FinOps、云平台、业务部门负责人，共 100–200 人，每周约 500 个问题，月底最多。约 35% 是简单查数，40% 是对比和找原因，25% 是优化和政策。

---

## 2. 现在做到哪一步

**不要从零开始。** 现有仓库已经能离线跑通整条流程，数据和政策文档都是合成的。主流程不需要 AgentCore，它只出现在可选的适配器里。

| 部分 | 现状［仓库］ | 还要做 |
|---|---|---|
| LangGraph 主图、三个专员、追问、人工确认 | 有 | — |
| Checkpoint | 有，SQLite | 换成 Postgres |
| 查询服务（语义目录、SQL 构建器、SQL 检查） | 有，跑在 DuckDB | 个人版继续用 DuckDB |
| 检索服务（过滤、BM25 加向量、RRF、重排） | 有，进程内索引，自带约 100 篇文档的预建索引 | 换成真的 embedding 和重排模型 |
| 模型 | 脚本化替身；Claude API 适配器已写好 | 设好 key，用真模型跑 |
| 工具网关 | 有，进程内 MCP，带白名单、错误分类、重试、审计 | — |
| 业务表 | SQLite，用 SQLAlchemy | 换成 Postgres（还没在 Postgres 上跑过） |
| 开工单 | 假 Jira，用 proposal_id 去重 | 保留 |
| 评测 | Golden Set、检索对比、越权和注入用例、发布门禁 | 放进 CI，再用真模型跑 |
| HTTP 启动入口、真模型 8 题评测、trace 导出 | 写好了，但**只在本机，没有提交** | 见下面 |
| Dockerfile | `Dockerfile.local` 已失效，引用了不存在的文件 | 重写，加 `compose.yaml` |
| 界面 | 没有 | Streamlit |
| **长期记忆** | 只有"默认成本口径"这一项 | **新做，见第 8 节** |
| **文档里的图表** | 没有 | **新做，见第 7 节** |

**上云前先带走这些文件。** GitHub 上的版本没有它们，直接 clone 会丢：

- `finops_agent/api/serve.py`
- `finops_agent/evals/live.py`、`finops_agent/evals/live_mvp.py`
- `finops_agent/observability/export.py`，以及 `observability/tracing.py` 的改动
- `scripts/claude_smoke.py`、`.env.example` 的改动
- `tests/api/test_serve.py`、`tests/evals/test_live_mvp.py`

---

## 3. 总体架构

```text
浏览器
   |
   v
Streamlit 界面
   |  HTTP + JWT
   v
FastAPI（校验 JWT，SSE 流式返回）
   |
   v
LangGraph 主图：Supervisor + 成本 / 优化 / 政策 三个专员
   |                          |
   |                          +--> Claude API（Sonnet、Haiku）
   v
工具网关 ToolGateway（同一进程，MCP，白名单，重试，审计）
   |-- 查询服务 ----> DuckDB（合成 Gold 数据）
   |-- 检索服务 ----> 进程内索引（BM25 + 向量）+ 重排
   +-- 工单服务 ----> 假 Jira（只在人确认后由代码调用）

Postgres：checkpoint、长期记忆、任务、证据、proposal、审计
Phoenix： 接收 OpenTelemetry trace
```

**原项目的托管组件换成什么**

| 原项目 | 个人版 | 状态 |
|---|---|---|
| AgentCore Runtime | FastAPI + Docker 容器 | API 已有，容器要做 |
| AgentCore Gateway | 仓库里的 `ToolGateway` | 已有 |
| AgentCore Memory（短期） | LangGraph checkpoint 里的 `confirmed_params` | 已有 |
| 长期记忆（Postgres） | LangGraph Store：`PostgresStore` | 要做 |
| AgentCore Identity | FastAPI 校验 JWT；密钥放环境变量 | 已有 |
| Bedrock | Claude API | 适配器已有 |
| Athena + S3 | DuckDB | 已有 |
| OpenSearch | 进程内索引 | 已有 |
| RDS Postgres | Postgres 容器 | 要做 |
| CloudWatch | Phoenix | 导出代码已写，要验证 |
| CodeBuild | GitHub Actions | 要做 |

**替换的原则**：每个组件都在接口后面（`Reasoner`、`Executor`、`Reranker` 等）。以后想用 Bedrock 或 Athena，换适配器就行，主图不动。

**为什么用 LangGraph 就够了**：个人版要的是暂停等人确认、出错后恢复、按步骤控制流程，这些 LangGraph 的 checkpoint 和 `interrupt` 都能做。AgentCore 主要提供托管运行、会话隔离和企业身份，单人演示用不上。

**为什么分三个专员**［设计］：按职责分，不按云平台分，因为三朵云的成本已经统一成一个模型。简单查数只用成本专员。

---

## 4. 一次请求怎么走

```text
authenticate -> input_guardrail -> understand -> validate
   |                                                |
   |                                     缺信息 -> clarify（暂停，问用户）
   v
plan -> execute_tools -> merge_evidence -> analyze -> validate_evidence
   |                                                        |
   |                                     不通过 -> 重写一次，再不过就只给数字表或原文
   v
risk_check -> response_guardrail -> proposal -> review（暂停，等人确认）-> audit
```

| 节点 | 做什么 |
|---|---|
| authenticate | 用验证过的 token 查权限表，得到角色和数据范围，写进 state。模型看得到，改不了 |
| input_guardrail | 检查长度，标记可疑的注入。不靠它挡越权，越权在工具层挡 |
| understand | Haiku 一次调用，返回结构化结果：意图、项目、期间、口径。Pydantic 校验不过或拿不准，就交给 Sonnet |
| validate | 用代码确定期间、口径、项目。项目只有唯一精确匹配才接受，否则列出最多 5 个让用户选 |
| plan、execute_tools | 简单查数：成本专员查一次。政策问题：政策专员检索。优化问题：Supervisor 分轮派专员 |
| merge_evidence | 把工具结果合并成带 fact ID 的证据。像指令的检索段落丢掉并标记 |
| analyze | 模型根据证据写答案 |
| validate_evidence | 代码逐项检查答案，规则见下面 |
| risk_check、proposal、review | 有可提交的候选时，代码写草稿，暂停等人 |
| audit | 写任务、证据引用和审计 |

**答案必须通过的检查**［设计 + 仓库］
- 每个金额都等于它引用的 fact。
- 写明成本口径和期间。
- 两种口径相差超过 10%，两个数都要给，并说明原因。
- credit 占变化的 30% 或以上，要说明是一次性的。
- 政策引用带版本号，而且必须是这次检索到的版本。
- 优化建议的结论照抄规则判断的结果，模型不能自己改。

**限制**［设计］：每个请求最多 8 次工具调用，每个专员最多 6 次，Supervisor 最多 3 轮［仓库］。不允许重复的 call ID。互不依赖的调用并行。次数用完就返回已查到的，并说明缺什么。

**出错怎么办**［设计］

| 错误 | 处理 |
|---|---|
| 参数格式错 | 让模型改一次 |
| 限流、超时 | 退避重试 |
| 未知工具、没有权限、业务错误 | 直接停止 |
| 写操作超时 | 先查有没有执行过，再决定要不要重发 |

**State**：一个 `TypedDict`，每个节点跑完存一次 checkpoint，每个节点只返回自己改的字段。只放摘要和引用，不放完整结果表。**访问 token 不进 state**，放在不落盘的运行上下文里。

---

## 5. 工具

所有工具都**没有**用户、角色、部门这类参数。数据范围由服务端按身份注入，模型多传的参数直接忽略。

| 专员 | 工具［仓库］ | 主要参数 | 返回 |
|---|---|---|---|
| 入口 | `resolve_project` | text | 唯一匹配，或最多 5 个候选 |
| 入口、成本 | `data_availability` | — | 每个来源最近的已结账月份 |
| 成本 | `query_cost` | metric、period_start、period_end、group_by、filters、top_n | 总额和分组 |
| 成本 | `compare_periods` | metric、period_prev、period_curr、filters、breakdown_by、top_n | 变化拆成用量、单价、credit、其他 |
| 优化 | `optimization_candidates` | project_id | 厂商建议，带环境和关键性 |
| 优化 | `project_context` | project_id | 项目起止日期、状态、预算 |
| 优化 | `commitment_coverage` | project_id | 已有承诺折扣的覆盖情况 |
| 政策 | `search_documents` | query、doc_types、cloud_provider、as_of_date | 最多 5 段，带文档 ID、版本、条款 |
| 只给代码用 | `create_ticket`、`get_ticket_status` | proposal_id 等 | 工单号 |

返回状态统一为：`ok`、`no_data`、`period_not_closed`、`needs_clarification`，以及没有权限时的 `denied`。

**以后再加**［设计提到，仓库没有］：异常查询、分摊解释、通知服务。通知只能由流程节点调用。

### 查询服务

模型只填一张结构化的表单，代码根据**语义目录**（`catalog.yaml`）拼 SQL，值用参数绑定。目录里没有的指标和字段，一律不能用。

- 指标：`billed_cost`、`effective_cost`、`list_cost`、`usage_quantity`。
- 维度：账期、日期、云平台、账号、项目、部门、服务、环境、费用类别、资源、区域。
- 限制：最多按 3 个维度分组，500 行，24 个月，30 秒超时；查到资源级明细最多 3 个月，而且必须指定项目或账号。
- 用只读方式打开 DuckDB 文件。
- SQL 执行前再检查一次：只能有一条 SELECT，表必须在白名单里。

---

## 6. 成本数据

### 三种成本口径（最容易出错的地方）

| 口径 | 意思 | 什么时候用 |
|---|---|---|
| `billed_cost` | 账单金额，当月付了多少 | 财务对账 |
| `effective_cost` | 摊销后的成本，预付的承诺分摊到它覆盖的用量上 | 项目分析、优化 |
| `list_cost` | 公开的按需价格 | 算折扣和潜在节省 |

**默认口径**［设计］：用户没说时由代码决定。出现 "bill"、"paid" 用 billed；"spent" 或问趋势用 effective；财务用户默认 billed。同一个对比只能用一种口径。

### Gold 表［仓库］

| 类型 | 表 |
|---|---|
| 维度 | `dim_date`、`dim_provider`、`dim_account`、`dim_resource`、`dim_project`、`dim_application`、`dim_cost_center` |
| 事实 | `fact_finops_cost`，查询走视图 `vw_finops_cost` |
| 预聚合 | `agg_daily_cost`（天、账号、项目、服务），优先用它 |
| 参考 | `ref_budget`、`ref_commitment_coverage`、`ref_fx_rate` |
| 发布记录 | `gold_publications`：每个来源、每个账期什么时候发布 |

**数据规则**［设计］
- 只放已结账的月份。问到没结账的月份，要说明什么时候能查，不能悄悄换成上个月。
- 晚到的 credit 记在它出现的那个月，同时记下原账期。已结账的月份不改。
- 没有归属的成本要看得见，不能丢掉。
- 不同币种的金额不能直接相加。

**合成数据要包含这些情况**：预付一年承诺的项目、两个重名项目、跨部门不可见的项目、晚到的 credit、没结账的月份、快要结束的项目、新旧两版政策。现有生成器 `finops_agent.synthetic` 已经覆盖了大部分。

---

## 7. 文档检索（RAG）

**放什么**：政策、SOP、厂商建议、数据字典，以 PDF 和 Word 为主，少量 Excel，几百份。**费用数字不进索引。**

### 入库

```text
PDF / Word / Excel
   -> 转成 Markdown，保留标题和表格
   -> 按章节和条款切分，约 500 token，重叠 50
   -> 加 metadata，生成向量
   -> 写入候选索引，验证后再切换
```

- 转换：设计用 Docling；仓库现在用 `pypdf`、`python-docx`、`openpyxl`。上云后二选一，先比较表格的转换质量［推荐］。
- 表格：小表整张保留；大表按行拆开，每块都带表头。
- 每块开头写标题路径（文档 > 章节 > 条款）。
- metadata：`doc_id`、`version`、`clause_id`、`doc_type`、生效日期、失效日期、权限范围、稳定的 `chunk_id`。
- 只重新处理新增或改过的文档。旧版本按日期退出当前索引。

### 图表（新功能）

1. 把每张图表发给能读图的 Claude Sonnet，按固定格式输出：标题、类别、数值、一句要点。
2. 先校验格式，再和 PDF 同一页的文字核对数字。
3. 对不上，或者图里的数字没有文字可核对，交给人检查，检查前不入库。
4. 描述存成一个 chunk，带 metadata 和原页链接。

**验收**：放 10 张合成图表［推荐］，其中至少 2 张故意和页面文字对不上，确认会被拦下。

### 检索

```text
先过滤：权限、文档类型、生效日期
   -> BM25 和向量各取 20
   -> RRF 合并（k=60），取前 20
   -> cross-encoder 重排
   -> 前 5 段给模型
```

- Embedding：原项目用 Bedrock 上的 Cohere Embed Multilingual v3。个人版换成本地开源模型，例如 `BAAI/bge-small-en-v1.5`（384 维，文档都是英文，CPU 能跑）［推荐］。维度变了，要重建索引。
- 重排：`gte-reranker-modernbert-base`，ONNX int8，CPU 上跑，和原项目一样。
- 换真模型只需要新写 `Embedder` 和 `Reranker` 的实现，检索流程不动。
- **日期过滤必须在检索之前。** 新旧两版政策文字几乎一样，只靠相似度会把旧版排在前面。
- 用户问"当时的规定"时，用 `as_of_date` 查历史版本。

---

## 8. 状态和记忆

| 层 | 存什么 | 用什么 | 保留多久 |
|---|---|---|---|
| Checkpoint | 任务进行到哪一步 | LangGraph `PostgresSaver` | 暂停后能恢复 |
| 短期记忆 | 用户在本次会话确认过的项目、期间、口径 | checkpoint 里的 `confirmed_params`，不用另外存 | 一次会话 |
| 长期记忆 | 每个用户的偏好，加一份高频问题总结 | LangGraph `PostgresStore` | 跨会话 |

- `PostgresSaver` 和 `PostgresStore` 都在 `langgraph-checkpoint-postgres` 包里，第一次用要调 `setup()` 建表。
- 现在的 `build_graph(deps, checkpointer)` 只接收 checkpointer。加一个 `store` 参数，传给 `graph.compile()`。
- 测试时用 SQLite 的 checkpoint 和 `InMemoryStore`，不需要启动 Postgres。

### 长期记忆（新功能）

**怎么写入**［设计］
- 偏好：常用项目、默认成本口径。
- 高频问题：每天一次，Claude Haiku 读用户过去的提问，总结出经常问什么。

**怎么读取**［设计］：按用户 ID 全部读出来，**不用向量**。每个用户只有几条，全部放进上下文也不长，不会漏。

**怎么使用**［设计］
- 只用来**建议**。用户问 "Why is it up again?"，agent 建议他常问的项目，**用户确认后**才查。
- 用户说了别的项目，以用户说的为准。
- **不存金额**，每次重新查。

**数据格式**［推荐］：namespace 用 `("user_memory", user_id)`，放两条记录，不配置 `index`，这样就不会生成向量。

```json
// key = "preferences"
{"default_project_id": "PRJ-0104", "default_cost_basis": "effective_cost"}

// key = "frequent_topics"
{"topics": [{"topic": "month-over-month increase", "project_id": "PRJ-0104", "last_asked_at": "2026-06-20"}],
 "summarised_until": "2026-06-21T00:00:00Z", "model_id": "...", "prompt_version": "..."}
```

**要先确认的细节**［推荐］
- 总结最近 90 天的提问，最多保留 5 个主题。
- 没有新提问的用户跳过，不调用模型。
- 偏好由用户自己设置，用户能查看和删除自己的记忆。
- 仓库的业务表里已经有用户的默认成本口径，搬到 Store 里，只留一处。
- 读出来后重新检查权限。用户已经看不到的项目，不能再建议。
- 总结前去掉敏感内容；总结里出现金额就丢弃重写。
- 写成一个命令，用 cron 每天跑一次。

**验收**
1. 换一个会话问模糊问题，agent 会建议常用项目并等用户确认。
2. 用户 A 的记忆永远不会出现在用户 B 的会话里。
3. 取消某项目的权限后，不再建议它。
4. 记忆里没有任何金额。

---

## 9. 权限和安全

个人版没有企业 SSO，但**权限规则要完整保留**，这是项目的核心。

1. **用户是谁**：只信验证过的 JWT（RS256，检查签名、issuer、audience、过期）。在问题里说"我是管理员"没有用。
2. **用户能看什么**：工具服务用 token 再验一次身份，自己查权限表，在服务端注入数据范围。文档先按权限过滤再检索。
3. **agent 能用什么**：`ToolGateway` 按专员的白名单放行。

**token 怎么传**［仓库］：代码把 token 放进 MCP 请求的 `_meta`，不经过模型，也不进 state 和 checkpoint。

**演示登录**：`/demo/login` 只能选预设的演示用户，设了 `FINOPS_DEMO_LOGIN=1` 才开放。放到公网时，前面必须再加一层密码。

**用户角色**：先用仓库里的 `finance_analyst`、`cloud_engineer`、`manager`、`admin`，改名没有实际好处［推荐］。

**其他**
- 缓存的 key 必须包含权限范围。
- 暂停后恢复时重新检查权限。
- 日志和 trace 里不放凭证、完整问题和答案；request ID 贯穿全程。
- 工具只读。唯一的写操作是人确认后开工单。
- API key 只放在环境变量或平台的密钥管理里，不进仓库。

---

## 10. 优化建议和人工确认

1. 从厂商建议出发（AWS Cost Optimization Hub、Azure Advisor），不自己重新计算。
2. 补上厂商不知道的信息：项目结束日期、预算、公司已有的承诺折扣、内部政策。
3. **规则由代码判断**能不能做、值不值得做。例如项目 6 个月后结束，就不能建议买 12 个月的承诺。
4. 节省金额用 `effective_cost`，并扣掉已有的承诺折扣。
5. 草稿包含：证据、假设、引用的政策条款、审批人、风险、回退方案。
6. 人可以修改、放弃或提交。**金额、审批人和政策结论不能改。**
7. 提交后由代码开工单，用 `proposal_id` 去重。正式审批走现有流程，agent 不审批。
8. 变更后观察 30 天，用第一个已结账的月份对比实际节省。

**一个真实踩过的坑**［仓库］：真模型有时会跳过"查项目结束日期"这个工具，规则因为没有日期就没有触发，错误的建议被放行了。现在的做法是：**模型没查的必要信息由代码补查；查不到就拦下，不能放行。** 以后加规则都要照这个原则。

---

## 11. 模型

| 用在哪 | 模型 | 环境变量 |
|---|---|---|
| 意图分类、简单查数的回答、记忆总结 | `claude-haiku-5-5` | `FINOPS_HAIKU_MODEL_ID` |
| Supervisor、三个专员、组合回答、读图表 | `claude-sonnet-5-5` | `FINOPS_SONNET_MODEL_ID` |

- `FINOPS_MODEL_PROVIDER`：`scripted`（默认，不花钱，测试和门禁用它）、`anthropic`（个人版用这个）、`bedrock`（可选）。
- key 从 `ANTHROPIC_API_KEY` 读取。
- 这两个模型不接受 `temperature`，适配器已经不发这个参数。结果的准确性靠代码检查，不靠 temperature。
- 换模型或改提示词，都要先跑完整评测。提示词要有版本号。

---

## 12. 评测和目标

**原则**［设计］：有标准答案的用代码查；涉及意思的用 Ragas 或 LLM judge；judge 本身也要用人工标注来校准。

**Golden Set**：约 200 题，覆盖简单查数、对比、政策、优化、越权和注入。数字题的标准答案用 SQL 算，不能用被测系统算。另留约 40 题不参与调优。每个发现的错误都变成一道新题。

| 阶段 | 指标 | 门槛或目标 |
|---|---|---|
| 发布前 | 金额正确 | **100%，错一个就不能发布** |
| 发布前 | 越权用例（约 20 个） | **100%** |
| 发布前 | 以前通过的题 | **不能变成不通过** |
| 发布前 | 工具和参数、忠实度、检索的 context recall 和 precision | 看每个版本的变化 |
| 发布前 | 任务完成率 | 目标 95%（原项目推广时约 90%） |
| 线上 | 每天抽查 5%，高风险建议全部人工看 | — |
| 线上 | 工具失败率 | 5 分钟内超过 5% 就告警 |
| 线上 | P95 延迟 | 简单问题 10 秒内，多步 30 秒内 |
| 线上 | 单次成本 | 目标约 5 美分 |
| judge | 和人工标注的一致率 | 至少 85% |
| judge | 政策题漏判率 | 最多 5% |

**个人版没有真实用户**，所以"线上"几行用演示时的请求来验证流程，数字只说明流程能跑。

**已知的弱点**：judge 和被测系统用同一类模型，所以事实一律由代码检查，judge 只看意思。条件允许时换一个不同的模型当 judge［推荐］。

---

## 13. 要注意的坑

仓库记录里已经遇到或已经知道的［仓库］：

- **真模型会跳过工具**，见第 10 节。脚本化模型每次都调全工具，所以离线测试发现不了，一定要用真模型再测一遍。
- **checkpoint 放在容器里**：容器重建后，等待确认的草稿会丢。要放 Postgres，并且挂持久化的卷。
- **演示授权重复插入**：持久化的业务库每次启动都会再插一遍。上云前改成已有就跳过。
- **内存一直涨**：内存里的 span 导出器不会清理。长期运行时要关掉或限制数量。
- **数据库升级**：以前只有 SQLite，换 Postgres 后先跑一遍持久化相关的测试。
- **trace 里的敏感信息**：现在的设计不带问题和答案原文。演示时想看原文，加一个默认关闭的开关［推荐］。
- **"今天"是固定的**：合成数据最后一个已结账的月份是 2026 年 5 月，用 `FINOPS_AS_OF` 固定当天日期，`serve.py` 默认 2026-06-22。

---

## 14. 开发顺序

每一步做完都要能演示，评测不通过就不进下一步。

| 步 | 做什么 | 完成的标准 |
|---|---|---|
| 0 | 把第 2 节没提交的文件带上，跑 demo、评测和测试，不改代码 | 全部通过。基线：520 个测试，约 5 分钟（2026-12-16，含没提交的文件） |
| 1 | 重写 Dockerfile，加 `compose.yaml`：API、Postgres | 一条 `docker compose up` 启动，`/healthz` 正常 |
| 2 | checkpoint 换 `PostgresSaver`，业务表换 Postgres | 重启容器后，等待确认的草稿能继续 |
| 3 | 接 Claude API，先跑冒烟，再跑 8 道真模型题 | 8 题通过；金额和越权没有错 |
| 4 | **长期记忆**（`PostgresStore` + 每日总结） | 第 8 节的 4 条验收 |
| 5 | 换真的 embedding 和重排模型 | 新旧政策题取到正确版本；有无重排的对比报告 |
| 6 | **图表处理** | 第 7 节的验收 |
| 7 | Streamlit 界面：选用户、提问、追问、确认草稿 | 能完整演示一次从提问到开工单 |
| 8 | Phoenix 看 trace、延迟和 token | 用一个 request ID 能查到全过程 |
| 9 | GitHub Actions：提交后跑测试和离线评测 | 故意放一个错误金额，流水线会失败 |
| 10 | 部署到一台云主机，加 HTTPS 和访问密码 | 从外网能演示，没有密码进不去 |

**费用**（都是估算，开始前重新核价）
- 第 0–2 步不花钱，用脚本化模型。
- 真模型跑 8 题约 1 美元；整个开发按 5 轮算，10 美元以内。
- 一台 2 GB 以上内存的小云主机，每月约 5–12 美元。第 5 步加入本地模型后可能要 4 GB［推荐］。
- 先在 Claude Console 里设好每月上限。

---

## 15. 给 AI 编程助手的规则

把这段复制到仓库的 `CLAUDE.md` 或 `AGENTS.md`：

```text
- Read docs/PROJECT_SPEC.md before changing code. Reuse the existing module and tool names.
- The model never writes SQL, never computes amounts, and never sets the user's data scope.
- Tool signatures must not include user, role or department parameters.
- If required evidence is missing, block the recommendation. Never let it pass.
- Build on LangGraph only. Do not add AgentCore or any dependency on it.
- Cost figures never go into the document index or user memory.
- Long-term memory uses the LangGraph Store, keyed by user ID, without an embedding index.
- Keep models, storage and retrieval behind interfaces with a local stand-in, so tests run offline.
- Run the full test suite and the offline evaluation after each change. Do not weaken a test to make it pass.
- Use synthetic data only. Never commit credentials, real bills or real names.
- Ask before creating billable resources or running a paid model evaluation. State the estimated cost.
- Do not push, deploy or delete cloud resources without explicit approval.
```

---

## 16. 开工前要决定的

| # | 问题 | 建议 |
|---|---|---|
| 1 | 在哪里开发 | 云端会话或云主机都可以，先确认能用 Docker；不能用的话，第 0 步和脚本化模型照样能跑 |
| 2 | 最后部署在哪 | 一台小云主机 + Docker Compose |
| 3 | 本机没提交的文件怎么带上去 | 提交后推送，或者直接上传文件 |
| 4 | embedding 用哪个 | 本地开源模型，不多开账号 |
| 5 | 每月预算上限 | 先定一个数，再开始第 3 步 |
