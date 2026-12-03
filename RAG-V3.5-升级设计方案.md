# RAG V3.5 升级设计方案

**起点**　GitHub `feature/pgvector-migration` 分支。现有技术栈为 FastAPI、LangChain、自定义编排、PostgreSQL + pgvector、进程内 BM25、进程内会话和本地文件。

**目标**　把简历列出的 LangGraph、Milvus、Elasticsearch、Neo4j、Redis、Kafka 和 MinIO 接入实际业务链路。PostgreSQL 继续保存父子块、文档版本、索引任务与发布状态。现有 RRF、CrossEncoder、父块回填、引用和 SSE 在升级过程中继续使用。本文是实施设计。

[现有架构](https://github.com/WangChaodemo3324/RAG-Knowledge-Base-System/blob/feature/pgvector-migration/docs/ARCHITECTURE.md) · [V3.5 升级 PR](https://github.com/WangChaodemo3324/RAG-Knowledge-Base-System/pull/1)

## 一、把什么改成什么

| 改造项 | 当前 V3.5 | 升级后 | 直接要改的地方 |
| --- | --- | --- | --- |
| 向量检索 | PostgreSQL + pgvector 查子块 | Milvus 查子块 | 替换 `KnowledgeBase` 的向量搜索实现，沿用 BGE-M3 和子块 ID |
| 关键词检索 | jieba + 进程内 BM25 | Elasticsearch 中文全文检索 | 替换 `KeywordSearchService` 的语料加载和打分实现 |
| 双路召回 | 向量、关键词依次查询 | 两路并发，各自超时 | 改 `HybridSearchService` 的执行方式，合并候选后继续走 RRF |
| 文件存储 | 源文件在服务本地目录 | MinIO 保存原文件和解析产物 | 改上传、读取、删除、重试的文件访问入口 |
| 索引任务 | 上传请求等线程池完成增量入库 | Kafka 投递任务，独立 Worker 执行，API 返回任务 ID | 拆分上传入口和索引执行，增加任务查询与重试 |
| 会话记忆 | 进程内近期对话 | Redis 保存近期对话与摘要 | 替换 `ShortTermMemory` 的存储实现，补跨实例续聊和断连续写 |
| 查询与 Agent | 自定义路由；仓库有手写 ReAct，公开 `/agent-chat` 调用自动路由 | LangGraph 编排路由与 ReAct，支持问题改写和子问题拆分 | 替换编排入口，让工具循环实际接入公开问答链路 |
| 图检索 | 检索来源是文档片段及联网结果 | 新增 Neo4j 实体关系检索与原文引用 | 增加图谱构建、图查询工具和图检索路由 |
| 索引发布 | PostgreSQL 内部的蓝绿代次和事务 | PostgreSQL 统一发布 Milvus、Elasticsearch 和 Neo4j 的可见版本 | 将发布条件从库内校验扩展为跨引擎校验 |

## 二、检索迁移：pgvector → Milvus，内存 BM25 → Elasticsearch

1. **定义共享字段。** Milvus 和 Elasticsearch 都写入 `chunk_id`、`parent_id`、`document_id`、`document_version` 和 `generation_id`。Milvus 存子块向量，Elasticsearch 存子块文本及检索字段。PG 保留原文、父块和版本关系。
2. **迁入已有数据。** 从当前 active 版本导出子块、元数据与向量。原向量维度、模型版本和相似度约定兼容时直接复用，遇到不兼容的集合再重新嵌入。Elasticsearch 从同一批子块建索引，对型号和故障码建立可做精确匹配的字段。
3. **接入两套检索实现。** 用配置选择旧实现或新实现。新实现并发查询两个引擎，分别记录延迟和失败。候选核对可见版本后，按统一 `chunk_id` 做 RRF，再走 CrossEncoder、父块回填和引用。单路失败时继续用另一路，是否回答取决于证据判断。
4. **对照后切流。** 先用现有评测集和代表性文档做对照。影子读取阶段核对正确证据、引用、候选遗漏和 P95。新索引补齐切流前的增量后，再开启新检索。

**验收**　型号精确匹配、语义改写、指定文件、无答案和单路超时都跑通。记录切流前后的 Hit Rate、MRR、NDCG 和 P95。故障注入时，未发布数据不能进入回答。

[Milvus 过滤检索](https://milvus.io/docs/filtered-search.md) · [Elasticsearch 写入可见性](https://www.elastic.co/docs/reference/elasticsearch/rest-apis/refresh-parameter)

## 三、入库迁移：本地文件 → MinIO，请求内索引 → Kafka Worker

1. **先换文件入口。** 将文档读写抽成统一入口，先让现有入库管线能从 MinIO 读取。按文档版本生成对象键，批量回填现有源文件并核对 SHA-256。滚动迁移期间允许读取尚未迁入的本地源文件。
2. **上传和索引分开。** API 把原文上传到 MinIO，在同一个 PostgreSQL 事务里登记文档版本、索引任务和待投递事件，返回 `202 Accepted` 与 `task_id`。前端改为查询任务状态，再显示「可检索」或「失败可重试」。
3. **接入投递进程和 Worker。** 投递进程把待发事件送到 Kafka。Worker 认领任务，从 MinIO 读取文件，执行解析、父子分块、嵌入和各引擎写入。任务状态依次经历 `queued → running → validating → published`，可重试错误回到待重试状态，超过上限后标记 `failed`。
4. **处理重复和中断。** 以任务 ID 识别重复消息，以文档版本和稳定子块 ID 幂等写入。认领通过 PostgreSQL 条件更新和租约控制，租约过期后才能重领。完成状态或可重试状态持久化后再确认消费进度。MinIO 上传成功但数据库登记失败时，到期清理未被引用的对象。

**验收**　用同一个任务验证重复投递、Worker 中途退出和重试。写入失败时，任务状态可查，原版本仍能检索。旧文件的删除与重试均可通过新的文件访问入口完成。

## 四、问答迁移：自定义编排与进程内记忆 → LangGraph + Redis

1. **先迁会话存储。** 保持现有 `session_id` 和近期轮次接口，将会话数据写到 Redis。保存近期原始消息、摘要和摘要已覆盖的消息序号。摘要更新用版本校验，同一个会话并发请求时避免相互覆盖。切换时已有进程内会话随进程生命周期结束，新会话从 Redis 延续。
2. **把现有编排拆成图节点。** 按「读取会话 → 按需改写 → 意图识别 → 按需拆分 → 调用检索 → 汇总证据 → 回答或澄清」迁移。路由继续覆盖指定文档、知识库、开放问答和证据不足，新增图检索分支。选定文档时将文件范围贯穿子问题和工具调用。
3. **接入实际 ReAct 工具循环。** 将本地检索、图检索和 Tavily 封装为结构化工具。需要根据已有结果继续查询时由模型选择工具或结束。设置调用次数、每次超时和总时间预算。让公开 Agent 接口调用这条路径，并保留路由原因、工具参数及结果摘要。
4. **接回 SSE。** 沿用来源、生成片段和完成事件。断连时将已生成的部分标为中断并写回 Redis，给同一请求设置稳定 ID，避免重试时重复写入会话。

**验收**　同一个会话在两个 API 实例之间可续聊。测试带指代的追问、多目标拆分、指定文档范围、工具超时、证据不足和 SSE 断连。确认自动编排与 Agent 各自走预期路径。

[LangGraph 工作流状态与持久化](https://docs.langchain.com/oss/python/langgraph/persistence)

## 五、图检索：从文档片段召回扩展到 Neo4j 关系查询

1. **先做一个有原文证据的场景。** 从产品手册整理「产品型号 → 故障码 → 处理步骤」。定义节点类型、关系类型和唯一键，限定首批支持的关系。
2. **给关系挂上来源和版本。** 每条关系记录 `document_id`、`document_version`、`generation_id` 及来源子块 ID。文档更新时构建新版本关系，随对应文档版本发布。
3. **接入图查询工具。** 路由命中实体关系问题时，使用针对该场景的参数化查询。根据结果回填父块，让用户能查看原文。实体缺失或关系证据不足时回到文档检索或请求澄清。

**验收**　用同一型号的多跳问题验证关系查询、原文引用和文档更新。旧关系随旧版本退出可见范围。

## 六、多引擎如何一起切换与回滚

**全量重建**　为新一轮构建生成 `generation_id`。Milvus、Elasticsearch、Neo4j 和 PG 子块都带上该代次。各引擎写完后校验数量、引用关系和查询可见性，全部通过后在 PG 事务中切换 `active_generation`。查询开始时固定一个代次，三个引擎、父块回填和引用都使用该值。切换前失败时旧代次继续服务。

**单文档更新**　在当前代次写入新 `document_version`，成功后只切换该文档的可见版本。查询对两路候选和图证据做一次批量版本核对，复用核对结果做后续排序和回填。扩大候选量以补偿过滤旧版本造成的损失，在评测里检查该方案对召回的影响。删除文档时先撤销可见版本，再按保留策略清理各引擎和 MinIO 数据。

**升级切流与回退**　初次切流前短暂停止文档写入，补齐 pgvector 基准版本之后产生的更新并完成验证，读请求继续走原链路。切换后在回退窗口内保留旧链路，并用同一份文档变更记录维护旧索引。需要回退时先暂停写入，确认旧索引已经追上最后一次发布，再切回旧查询配置。蓝绿代次回滚同样要核对切换后产生的更新，明确哪些需要回放。待窗口结束再清理历史索引。

## 七、分阶段执行清单

按编号推进。每一步写清输入、改动、验证和交接产物。部署与切流步骤以测试环境为起点，阶段验收后再进入下一阶段。

### 阶段 0｜固定源码和回归基线

#### 0.1 锁定改造起点

从升级分支获取源码，记录提交号、依赖文件和评测集版本。实际编码从该提交建工作分支，将现有接口、评测样本和本方案作为回归依据。此次已下载并解包提交 `fed276fc03be8620289d74b357785db54677aeba` 的归档，定位了 `backend`、`frontend`、`migrations`、`tests` 和 `tools`。Python 3.12 已通过后端、工具、测试和数据库迁移脚本的静态编译检查。按仓库 CI 的单测依赖执行原版单元测试，42 项通过，3 条警告来自 jieba 的转义写法。

#### 0.2 启动旧版并保存基线

在独立开发环境用 `docker compose up -d --build` 启动仓库现有 PostgreSQL 和 API。查看 `/health`、`/info`、`/index/versions`，把活跃版本、文档数、父块数、子块数和向量数写进基线记录。抽取一份代表性手册，记录 SHA-256、查询问题、期望证据与实际引用。

用 `python -m pytest tests/unit -q` 验证现有单测。数据库集成测试按仓库 CI 配置使用独立 pgvector 测试库。按照 `tools/baseline_capture.py` 的运行条件执行 `python tools/baseline_capture.py --label v35_before_upgrade`。保存生成的 `tests/golden/v35_before_upgrade_retrieval.json`，另记录已有答案、无答案与 SSE 断连样例。测 P95 时分别记录热启动条件、并发量和样本数。输出是可复跑的基线和已知失败项。

**当前环境**　本机未检测到 Docker，已安装的 PostgreSQL 17 目录未发现 pgvector 扩展文件。容器、真实索引和在线基线仍需验证。

### 阶段 1｜接入 Milvus 和 Elasticsearch

#### 1.1 定义索引和检索接口

在 `backend/knowledge`、`backend/services` 的现有调用边界确定统一候选格式。按第二节定义索引字段，再固定向量维度、相似度、中文分词和型号精确匹配字段。在开发部署里加入两个新引擎及健康检查，先用测试数据验证能够按索引代次和文件过滤。产物是可初始化的索引定义、适配器接口与配置。

#### 1.2 回填数据并验证可见性

从 0.2 记录的活跃代次导出同一份源数据，把子块向量批量写入 Milvus，把同一子块文本批量写入 Elasticsearch。逐项记录写入失败，抽查同一 `chunk_id` 是否在两边都可查，父块是否能从 PostgreSQL 取回。先完成一份手册，再扩展到全量。产物是回填工具、核对结果和可重试的失败记录。

#### 1.3 替换召回并验证降级

在 `KnowledgeBase` 和 `KeywordSearchService` 接入新实现。在 `HybridSearchService` 并发发起两路查询，设置各自超时和整次召回的截止时间。沿用 RRF、精排和父块回填，给结果保留命中来源、耗时和降级状态。分别断开 Milvus、Elasticsearch 验证单路可继续，双路无有效证据时返回无证据。产物是可以通过配置切换的新旧检索链路。

#### 1.4 实现发布并切流

先用旧接口服务线上模拟请求，新链路做影子查询，逐题比对结果、引用和耗时。用一次失败写入验证发布指针未变化，用一次成功重建验证整条请求链固定代次。完成追平、暂停写入和验证后再切流。回退按第六节执行。产物是切流记录、前后评测结果和故障注入记录。

### 阶段 2｜将文件和入库任务迁到 MinIO、Kafka

#### 2.1 迁移文件入口

统一上传、读取、删除和重试的文件接口，接入 MinIO 版本对象键。先迁移一份已上线文档，核对本地与对象存储的哈希，再用原流程从 MinIO 重跑解析。批量回填时输出每份文档的迁移和校验状态。产物是可从新旧来源读取的文件访问层与回填记录。

#### 2.2 分离上传和索引

上传完成后事务写入文档版本、索引任务和待投递事件，API 返回 `202` 和任务 ID。新增任务查询入口，更新前端状态提示。验证上传已返回但任务仍在排队时，用户能看到处理进度，原版本仍可检索。产物是异步上传 API、任务状态契约和前端状态展示。

#### 2.3 接入投递与 Worker

投递服务从 PostgreSQL 读取待发事件，发送到 Kafka；Worker 消费后认领任务、下载对象、解析、分块、嵌入并写入索引。租约用于接管崩溃遗留任务，发布时再核对当前认领身份和目标版本，避免已失去租约的 Worker 或更旧的任务覆盖已发布版本。验证重复消息、写入一半退出和发送成功后状态未更新都能收敛到同一任务结果。产物是 Worker、重试策略和失败恢复记录。

#### 2.4 切换文档入口

先对代表性文档启用新链路，再迁移旧数据和剩余写入入口。覆盖上传成功、重试失败任务、删除文档和对象补偿清理。核对三个状态点的结果一致，即前端任务状态、PG 可见版本、检索返回的引用。产物是端到端演示和恢复操作记录。

### 阶段 3｜将问答迁到 LangGraph、Redis

#### 3.1 先迁会话存储

保持公开请求的 `session_id` 和历史窗口行为，替换会话存储实现。补上消息序号、摘要覆盖位置和并发写入校验。用实例 A 写入、实例 B 读取，再模拟两个请求同时结束。产物是 Redis 会话适配器和可复现的跨实例测试。

#### 3.2 再迁现有路由

先把现有模式、澄清、证据判断和联网兜底逐一映射到 LangGraph 节点，用现有路由评测项核对。通过后加入按需改写、子问题拆分和证据预算。记录改写前后的问题与检索结果。验证含指代追问、多个检索目标和指定文档的范围约束。产物是图编排、路由回归结果和改写样例。

#### 3.3 接入工具和 SSE

将本地检索和 Tavily 接成结构化工具，先验证一次工具调用，再验证根据结果继续调用及提前结束。将 `/agent-chat` 切到真实工具循环，把图中最终生成事件接回原 SSE 接口。模拟工具超时和客户端断开，检查调用次数上限、引用事件以及 Redis 中的部分答案。产物是公开入口调用链和工具轨迹样例。

### 阶段 4｜增加 Neo4j 图检索

#### 4.1 构建一批可追溯关系

挑一份手册，明确型号、故障码、处理步骤的节点和关系。先手工校核首批关系，再实现入库转换。为每条关系保存代次、文档版本和源子块 ID，逐条抽查能回到原文。产物是图模型、首批样例、来源映射和自动校验。

#### 4.2 接入在线图查询

用参数化查询支持首个多跳场景，将图工具接入 LangGraph。图结果通过 PostgreSQL 可见版本核对后回填证据。用图命中、图缺失、关系过时三类样本验证路由和回退。产物是图检索工具、回退规则和端到端问题集。

#### 4.3 把图索引纳入发布门槛

对配置为启用图索引的文档，Neo4j 构建和验证通过后才一起发布；对普通文档按 Milvus 与 Elasticsearch 的条件发布。用文档关系变化和 Neo4j 写入中断各演练一次，检查新关系生效、旧关系退出可见范围以及失败时旧版继续服务。产物是三引擎发布与故障恢复记录。

### 阶段 5｜整体回归和交付

#### 5.1 用同一批样本完成对照

复跑阶段 0 的问题集和接口回归，再补图检索、异步入库、跨实例会话和工具调用的样本。报告区分各检索端点与最终问答，分别列出召回、引用支持、正确拒答、延迟及失败恢复结果。发布前用同一道题演示旧版可查、成功发布后来源变化、构建失败后旧版仍可查。

#### 5.2 更新交付文档和简历口径

更新启动方式、部署依赖、版本回退步骤和已验证范围。简历按验收通过的链路写组件职责，每条准备一个可复现的实例，例如重复消息如何去重，或者 Elasticsearch 写入失败后查询为什么仍使用旧版本。

## 八、本轮执行记录

源码已导入本地 `codex/rag-v35-upgrade` 分支对应的工作区，来源提交为 `fed276fc03be8620289d74b357785db54677aeba`。GitHub Git 传输不可用时，通过该分支的归档获取源码。工作区是归档导入，Git 提交历史尚未导入。

| 步骤 | 状态 | 已完成或待验证 |
| --- | --- | --- |
| 0.1 | 已完成 | 固定源码快照、通过 Python 静态编译、原版 42 项单测通过 |
| 0.2 | 待真实环境验证 | 本地未发现 Docker、pgvector 扩展或可用的索引服务端口，尚未重新采集在线基线 |
| 1.1 | 候选实现已完成 | Milvus 和 Elasticsearch 适配器已实现。索引真实创建需在可达引擎上验证 |
| 1.2 | 回填工具已完成 | 已实现 PostgreSQL 快照按批回填，检查两边能查询到同一批子块 ID。真实数据回填待验证 |
| 1.3 | 候选查询已完成 | 双路并发，从指定 PostgreSQL 代次核对候选、复用 RRF、精排与父块回填。HTTP 模拟覆盖批量失败与单路超时 |
| 1.4 | 未切流 | 待在线对照、真实故障注入和发布验证。现有 API 仍走 V3.5 检索 |
| 2–5 | 待实施 | MinIO、Kafka、Redis、LangGraph、Neo4j 及整体回归按前述顺序推进 |

### 第一阶段候选链路怎么跑

适配器位于 `backend/indexing/external_search.py`，回填和候选查询位于 `backend/knowledge/external_retrieval.py`，命令入口为 `tools/external_retrieval.py`。测试使用原仓库的单测依赖，新增 4 项，总计 46 项通过。修改文件通过 Ruff 检查。

在装有 Docker Compose 的开发环境，运行 `docker compose -f docker-compose.yml -f docker-compose.search.yml up -d --build --wait`，一并启动原版 API、PostgreSQL 和候选检索引擎。新增的搜索服务配置已通过 YAML 解析检查，容器启动仍待验证。Milvus 自用的 MinIO 仅在容器网络内可见，项目文档对象存储在阶段 2 接入。

服务启动后，从 `GET /index/versions` 读取测试版本 ID，再设置以下连接配置。认证已开启时，另外从环境传入 `RAG_MILVUS_TOKEN` 和 `RAG_ELASTICSEARCH_API_KEY`。

```powershell
$env:RAG_MILVUS_URL = 'http://127.0.0.1:19530'
$env:RAG_ELASTICSEARCH_URL = 'http://127.0.0.1:9200'
# 将 1 换成本地 PostgreSQL 的测试版本 ID。
python tools/external_retrieval.py backfill --version-id 1 --run manual_check --file-name '生产环境发布与回滚操作规范.md'
python tools/external_retrieval.py search --version-id 1 --run manual_check --file-name '生产环境发布与回滚操作规范.md' --query '生产环境发布失败后如何回滚？'
```

回填输出 `verified_children` 表示已在两路引擎验证搜索可见的子块数。查询输出 `sources`、`failed_engines` 和耗时。使用新的 `--run` 名称做下一次独立回填，同一轮的回填和查询使用相同名称。当前候选工具用独立的集合和索引名隔离回填结果，并按原版 PostgreSQL 代次和子块 ID 查回权威正文。它用于验证，现网入口的多引擎发布与回退仍是步骤 1.4 的交付内容。

[Milvus REST 检索](https://milvus.io/api-reference/restful/v2.6.x/v2/Vector%20(v2)/Search.md) · [Elasticsearch Bulk 接口](https://www.elastic.co/docs/api/doc/elasticsearch/operation/operation-bulk)

### Windows 环境准备记录

- 已启用 Windows 的虚拟机平台和适用于 Linux 的 Windows 子系统。通过 Microsoft Store 安装 WSL 3.0.1，WSL 显示内核为 6.18.40.1-1。
- 已将 Canonical Ubuntu 24.04.5 镜像及 Docker Engine、CLI、containerd、Buildx、Compose 的 Ubuntu 安装包下载到 `E:\ChatGPT\RAG-Setup`，并核对 SHA-256。Linux 文件系统和容器数据计划存到 E 盘。
- 导入时遇到 `HCS_E_HYPERV_NOT_INSTALLED`。硬件虚拟化已启用，Windows 启动配置中的 `hypervisorlaunchtype` 已从 `Off` 改为 `Auto`，重启后才会加载虚拟机管理程序。
- 重启后先检查 `HypervisorPresent`，再导入 `Ubuntu-RAG` 并执行安装脚本。只有 `docker info` 和 `docker compose version` 成功后，才记为 Docker 环境就绪。

## 九、异步入库、会话与图检索执行记录

| 步骤 | 代码进度 | 当前验收范围 |
| --- | --- | --- |
| 2.1 MinIO 上传 | 上传写入独立对象键，任务保存哈希与来源；Worker 读回时校验 SHA-256 | 单测覆盖对象提交和任务入库；真实 MinIO 待联调 |
| 2.2 任务 API | 单文件和批量上传支持返回任务 ID，前端轮询；失败任务可通过管理 API 重试 | 单测覆盖 `202` 及旧索引入口隔离 |
| 2.3 Kafka Worker | PostgreSQL 任务记录兼作待投递清单；已确认消息才登记投递；过期任务可重新认领 | 单测覆盖发送失败恢复、重复交付、过期认领、过时任务和失败重试；Kafka 真机待联调 |
| 2.4 发布与管理 | 索引替换和任务结果用同一 PostgreSQL 事务提交。重建、重试可从 MinIO 还原原文；删除撤销在途任务 | 离线迁移 SQL 通过；真实 PostgreSQL 和生命周期回归待做。MinIO 无引用对象自动清理待实现 |
| 3.1 Redis 会话 | 共享近期对话、较早问答的摘录摘要、TTL，并发更新用 WATCH 保护 | 两客户端共享与并发写入单测通过；服务实例联调待做 |
| 3.2 LangGraph 知识库 | 按需改写、最多三个子问题、指定文档贯穿、来源去重并统一编号 | 节点回归由本地单测覆盖。完整意图分类迁移及证据 token 预算待做 |
| 3.3 LangGraph Agent | 启用后公开 Agent 接口走有限步 ReAct，识别到内部语境时限定本地，工具错误保留轨迹；知识库 SSE 复用查询图 | 待完成真实模型和 SSE 联调。当前图工具覆盖本地和联网 |
| 4.1–4.3 Neo4j 首个场景 | 从 XX-200 手册故障排查表抽取「型号 → 故障现象 → 建议」，单条保留 PostgreSQL 子块和代次；问答可回填原文。Neo4j 构建失败时取消相关索引事务 | 该场景仅覆盖当前手册的已知故障表。用真实 Neo4j 写入、验证、切换与历史图清理仍待联调 |
| 1.4 / 5 | 搜索候选工具已实现，当前在线检索仍使用 PG 向量和内存 BM25。Kafka Worker 发布到现有 PostgreSQL 检索链路 | Milvus 和 Elasticsearch 在线切流、多引擎统一发布及最终评测保留为后续工作 |

BM25 现在使用 `(active_version_id, content_revision)` 做缓存签名。同名文档更新或删除时在索引事务内递增修订号，解决块数相同却不刷新关键词缓存的问题。跨进程刷新仍受原有检查间隔影响。

### 代码入口与运行顺序

- 数据库迁移是 `migrations/versions/0003_document_ingest.py`。容器入口会执行 Alembic。旧 V3.5 文档的对象键为空，仍从原来的本地目录读取。
- 异步入口是 `backend/services/document_ingest.py` 和 `backend/indexing/ingest_worker.py`。单文件上传 `POST /documents/upload`，查询 `GET /documents/ingest-jobs/{id}`，失败重试 `POST /documents/ingest-jobs/{id}/retry`。管理 API 配了 `RAG_ADMIN_API_KEY` 时需带 `X-API-Key`。
- Redis 和 LangGraph 配置由 `RAG_REDIS_URL`、`RAG_REDIS_SESSION_TTL_SECONDS`、`RAG_LANGGRAPH` 控制。默认不开启，现有 V3.5 API 调用方式可继续使用。
- Neo4j 配置由 `RAG_NEO4J_URI` 启用，启用后先执行一次全量重建，为当前示例手册补图。图读取失败回退到文档检索，图写入失败保留此前的可见文档版本。

先启动基础、入库、会话三个 Compose 配置，验证上传与会话，再加图配置。搜索候选配置可以按第八节独立启动，减少第一次联调时同时依赖的服务数量。

```powershell
$env:RAG_LANGGRAPH = 'true'
docker compose -f docker-compose.yml -f docker-compose.ingest.yml -f docker-compose.memory.yml up -d --build --wait
curl.exe -F "file=@resource data/生产环境发布与回滚操作规范.md" http://127.0.0.1:8012/documents/upload
# 用实际返回的 task_id 查询，状态 published 表示索引事务已提交。
curl.exe http://127.0.0.1:8012/documents/ingest-jobs/1

docker compose -f docker-compose.yml -f docker-compose.ingest.yml -f docker-compose.memory.yml -f docker-compose.graph.yml up -d --build --wait
curl.exe -X POST http://127.0.0.1:8012/knowledge-base/rebuild
```

真实联调顺序依次检查任务状态、重新检索来源、故意停止 Worker 后恢复，最后用「XX-200 的 PWR 灯不亮怎么办」验证图关系能引用产品手册。容器未启动前，测试结果仅代表本地代码及模拟依赖的行为。

本轮本地验证结果为 62 项单测全部通过。Ruff、前端 JavaScript 语法、各 Compose YAML 解析以及 Alembic 升降级 SQL 生成均已检查。PostgreSQL 锁、Kafka 投递、MinIO 和 Neo4j 服务端行为仍需在真实容器环境验收。

## 十、多引擎在线切换执行记录

本轮把 Milvus 和 Elasticsearch 接入正式链路，使用 `RAG_EXTERNAL_SEARCH=true` 开启。数据库迁移 `0004` 为每个 PostgreSQL 索引代次增加 `external_search_ready`。已有代次的标记默认为 false，启用配置后先执行全量重建，成功后新的 active 代次开始走双引擎。

| 场景 | 执行行为 |
| --- | --- |
| 全量重建 | 先构建 PostgreSQL 候选代次，再按批回填 Milvus 和 Elasticsearch，逐批核对子块 ID 可查询性。任一阶段失败则任务标失败，PostgreSQL 保持此前的 active 代次 |
| Kafka 及同步增量写入 | 已就绪代次先将新子块写入并验证两个引擎，再在原有 PostgreSQL 事务里替换旧块并发布。写入中断可能留下未发布的外部候选，查询按 PostgreSQL 可见子块 ID 过滤 |
| 问答和搜索 | 向量和关键词端点分别接入 Milvus 与 Elasticsearch；混合检索并发查询、复用 RRF，之后精排和回填固定代次的父块。有效外部候选为空或服务异常时可回退到 pgvector 与内存 BM25 |
| 索引回滚 | `POST /index/versions/{version_id}/restore` 仅恢复仍保留的 retired 代次。暂停文档提交，确认异步任务结束后恢复。接口重新激活该代次内的索引，较新上传的源文件和任务记录仍各自保留 |

### 真实环境验收顺序

1. 用基础 Compose 启动原版检索路径，采集同一批问题的基线。确保原档本地和 MinIO 可读。
2. 在同一环境将 `docker-compose.search.yml` 和 `docker-compose.external-live.yml` 叠加到基础与入库配置，启动并确认两个检索引擎健康。
3. 执行 `POST /knowledge-base/rebuild`，在 `GET /index/versions` 确认新代次 `external_search_ready=true`。同一问题对照原版与新路径的引用、命中和延迟。
4. 模拟单引擎写入失败，分别在全量重建和单文档更新中确认旧索引可查询。恢复引擎后重试，确认新证据可查询，再验证恢复旧代次。
5. 记录未发布候选、已退休集合和索引占用，基于真实测试制定清理策略。本轮还未自动物理清理外部索引或补齐写入差量回放。

```powershell
docker compose -f docker-compose.yml -f docker-compose.ingest.yml -f docker-compose.search.yml -f docker-compose.external-live.yml up -d --build --wait
curl.exe -X POST http://127.0.0.1:8012/knowledge-base/rebuild
curl.exe http://127.0.0.1:8012/index/versions
```

当前机器仍未加载 Windows 虚拟机管理程序。服务启动、线上回填、真实故障注入与切换对照仍需在重启后的容器环境或另一台已配置的机器验收。

## 十一、检索对照与验收工具

### 11.1 用同一题集保存切换前后的结果

工具 `tools/compare_retrieval.py` 通过 HTTP 调用已启动的 API，覆盖向量、关键词、混合、精排四个入口。它核对语料清单指纹、模型、分块参数、题集和各入口 top-k。采集前后会重读活跃代次和修订号，遇到同时写入时拒绝生成有效报告。

```powershell
# 在仍走 pgvector + BM25 的 API 上保存基线。
python tools/compare_retrieval.py capture --mode legacy --out rag-before.json
# 完成双引擎重建并发布后，对同一套语料采样。
python tools/compare_retrieval.py capture --mode external --out rag-after.json
python tools/compare_retrieval.py compare rag-before.json rag-after.json --out rag-comparison.json
```

报告包含按文档去重的 Hit Rate、MRR、NDCG@K，以及预热后的 P95。无答案题的空候选单独统计，问答拒答需要另外验证。结果携带实际使用的引擎和降级标记。部分有答案请求走回退、发生单路降级或返回空结果时，对照仍写出报告，但返回非零退出码，便于定位这些样本。默认采样两遍。增加次数时需要留意测试环境的 API 限流。

### 11.2 在隔离环境验证真实异步入库

新增 `tests/integration/test_external_ingest_live.py`。测试上传一份带唯一标记的临时文档，等异步任务进入 published，再验证同一子块由 Milvus 和 Elasticsearch 双路命中，最后删除临时索引记录。它会写入测试文档，只在隔离的开发验收环境运行。未配置目标地址时自动跳过。

```powershell
$env:RAG_LIVE_TEST_URL = 'http://127.0.0.1:8012'
python -m pytest tests/integration/test_external_ingest_live.py -q
```

如测试环境启用了管理密钥，将 `RAG_LIVE_TEST_ADMIN_KEY` 设置为对应值。MinIO 对象和外部引擎已失效的物理记录按后续清理策略处理。若任务超时，可通过任务接口确认是否晚于测试完成发布，再清理对应的测试文档。真实故障注入仍按第十节单引擎故障流程执行。

### 11.3 问答证据预算

`RAG_EVIDENCE_TOKEN_BUDGET` 大于零时，普通知识库问答和 SSE 从精排列表中依次添加证据，超限时只保留最后一个来源的可用前缀。返回来源与实际送给模型的证据使用相同编号和内容。配置 `RAG_GENERATION_TOKENIZER_JSON` 可使用本地生成模型 tokenizer 计数，未配置时按 UTF-8 字节保守限制。默认值 0 沿用原证据长度。预算只约束证据正文及引用编号。

## 十二、Kafka 入库优化方案

### 12.1 改造目标

保持一个 `rag-document-ingest` Topic 和原上传接口。上传后仍自动入库，解析、切块与嵌入、索引发布各有独立的进度和可恢复产物。比如 Elasticsearch 写入失败时，下一次处理直接从已验证的切块与向量产物继续发布。

| 项目 | V4.0 当前实现 | 优化后的实现 |
| --- | --- | --- |
| 入库进度 | 只能看到任务排队、运行、发布或失败 | 任务状态继续使用原字段，另加阶段及失败原因，能区分解析、准备索引和发布失败 |
| 阶段产物 | Worker 的临时目录随一轮处理结束而释放 | MinIO 保存解析结果和已准备好的索引数据，PostgreSQL 记录校验值与对象引用 |
| 失败恢复 | 再次读取原文并调用 `prepare_file` | 从最近一个校验通过的阶段继续，按失败阶段累计重试 |
| 多引擎写入 | Milvus 与 Elasticsearch 都验证后，通过 PostgreSQL 事务发布 | 保留现有发布门槛；复用固定子块 ID 重做引擎写入，旧版索引在发布前持续可查 |
| 运行入口 | 上传 → 单条消息 → Worker 自动入库 | 默认流程一致。等需要人工确认或阶段独立扩容，再引入第二个 Topic |

### 12.2 第一步，加任务阶段与失败分类

1. **数据库。** 在 `document_ingest_jobs` 增加 `stage`、`stage_attempts`、`last_error_stage`、`last_error_code`，以及解析、索引准备两类产物清单。任务 `status` 继续表达排队、运行、发布、失败或作废。阶段表达当前断点，依次为 `parse`、`prepare`、`publish`。
2. **兼容旧任务。** 旧的未完成任务从 `parse` 开始。已经发布或作废的任务保持原状态。升级时先暂停旧 Worker，应用兼容迁移后再启动同版本的 Worker。状态查询接口增量返回阶段字段，旧前端仍能读原状态。
3. **区分错误。** 不支持的文件、文件校验不匹配等确定性错误直接记录失败。网络超时、Kafka 投递失败、外部索引不可用等暂时性错误保留重试。文档无正文时返回可读原因。公网响应只显示安全错误码和简要描述，详细异常放服务日志。

**验收**　旧任务可以继续执行。新任务能准确显示当前阶段。故意上传无有效正文的文件，任务可以定位到解析阶段。

### 12.3 第二步，保存解析产物并从解析后恢复

1. **拆开 `IndexPipeline.prepare_file()`。** 先将原文解析成带文本、页码和原始章节位置的文档段落，再把这批段落交给现有分块和嵌入逻辑。默认继续使用现有切块配置。
2. **写入 MinIO。** 用新对象键保存压缩 JSON。清单记录原文 SHA-256、解析器版本、产物格式版本、对象键和产物 SHA-256。对象键包含任务 ID 和尝试标识，避免失去租约的 Worker 覆盖另一轮的产物。
3. **提交解析断点。** 文件写入完成后，Worker 在 PostgreSQL 中核对任务仍处于运行状态、认领令牌匹配且租约有效，再提交产物引用并推进到 `prepare`。如果写完对象后程序退出，下一轮从数据库认可的断点继续，无引用对象进入延迟清理。
4. **恢复。** 重跑时先核对产物格式、原文哈希和对象哈希。校验成功后直接使用解析结果，产物缺失时回到解析并重新生成。解析器版本变更后根据兼容规则重新生成过期产物。

**验收**　解析后杀掉 Worker，重新认领后能从 MinIO 加载已发布的解析产物，解析器调用次数保持一次。

### 12.4 第三步，保存索引准备产物，单独重试发布

1. **固定切块方案与模型。** 记录生效的切块配置、模型名称、模型版本或可验证指纹、向量维度和产物版本。把父块、子块、引用元数据和向量写成可校验的批次，再提交 `publish` 断点。通过结构化格式保存数据，便于验证并按批上传。
2. **发布阶段只读已准备产物。** 检查产物与当前活跃索引的模型、分块和维度约定一致，然后沿用现有 `publish_prepared` 的双引擎写入、可见性验证和 PostgreSQL 提交。如果活跃代次切到了不兼容的配置，从 `prepare` 重新构建。
3. **保留幂等和发布顺序。** Kafka 仍只发任务 ID。重复消息由任务状态和认领令牌拦截。发布时继续检查同名文档是否已有更新任务成功发布。单引擎成功而另一引擎失败时，旧 PostgreSQL 索引仍可见；下一次复用相同 IDs 重试两路写入，简化部分成功的恢复。
4. **按阶段重试。** 指数退避沿用现有调度逻辑，阶段成功后重置该阶段失败计数。Kafka 确认消费前，持久化已发布结果、可重试状态或最终失败状态。人工重试恢复到最近有效断点。阶段状态和产物都依赖认领令牌写入，长任务需要按其运行时间设置和续期租约。

**验收**　模拟 Milvus 成功、Elasticsearch 失败。检查旧索引仍可查。恢复 Elasticsearch 后重试，核对解析、切块和嵌入均未再次执行，新版引用在发布后出现。再测试重复投递及旧 Worker 恢复，确认只有当前认领者可以提交。

### 12.5 第四步，补监控和产物清理

- 任务记录新增每阶段耗时、重试次数和产物复用情况，前端展示当前阶段与失败阶段。先用阶段耗时和队列积压判断具体瓶颈。
- 清理程序先按保留期筛选产物，再核对数据库引用。只处理已过保留窗口且没有引用的对象。保留当前任务断点引用，避免清理正在运行或可重试任务的产物。原文对象的生命周期沿用文档版本策略。
- 正式对照记录三项数据：Elasticsearch 故障恢复后的重复解析次数、重复嵌入次数、从恢复服务到文档可查的耗时。将结果用于判断阶段化是否带来实际收益。

### 12.6 什么时候再拆第二个 Topic

当业务需要管理员确认切块建议时，在解析完成后增加 `awaiting_strategy_confirmation`，用户确认并提交切块方案后，再投递建索引任务。如果瓶颈集中在解析或嵌入，且需要独立扩容，也可以拆分解析与索引消费者。届时保留现有 PostgreSQL 待投递清单、独立阶段任务和幂等提交规则。

**落地优先级**　先做阶段字段和解析产物复用，再做向量产物与发布重试，最后补监控和清理。首个演示只用一份手册和一个故障场景，验证「写索引失败后从准备产物恢复」，并记录这一过程的真实结果。

### 12.7 本地实现记录

迁移 `0005` 新增阶段、阶段尝试次数、失败阶段、错误码、产物清单和发布耗时。Worker 仍消费原来的单 Topic。解析和准备后的内容用压缩 JSON 保存到 MinIO，复用时校验 SHA-256 与产物签名。阶段断点提交和恢复都核对认领令牌，批量嵌入期间按间隔续期。模型文件换版但模型名不变时，先全量重建以避免在同一代次混用向量，并更新 `RAG_INGEST_MODEL_REVISION` 让旧的向量产物重新生成。

生产升级建议先停止旧 Dispatcher 与 Worker，再执行迁移并启动同版本的 API、Dispatcher 与 Worker。Kafka 消息结构和旧任务继续兼容。数据库中已发布或作废的任务保持终态。

清理入口默认预览，搜索范围限定为过期且无数据库引用的阶段产物。原始文档、运行中任务和可重试任务仍引用的产物会保留。

```bash
python -m backend.indexing.ingest_gc --older-hours 24
# 在测试环境核对清单后，明确加 --apply 才执行删除。
python -m backend.indexing.ingest_gc --older-hours 24 --apply
```

本轮的故障用例模拟了发布时 Elasticsearch 不可用，验证重试复用相同索引准备产物；还覆盖了产物损坏后只重做准备阶段、空文档直接失败，以及清理跳过在用对象。Docker、MinIO 和真实 Elasticsearch 的故障联调仍需在测试环境执行。

本地检查：75 项单测通过；1 项真实服务测试因无运行目标而跳过。Ruff、前端语法、Compose YAML 和迁移升降级 SQL 检查通过。

## 十三、对话持久化与缓存升级方案

### 13.1 把什么改成什么

参考 Super Agent 的对话归档、近期原文加长期摘要、会话租约和工作流断点。V4.0 复用现有 PostgreSQL、Redis 与 LangGraph，逐步建立持久化与缓存之间的职责边界。

| 改造点 | V4.0 当前 | 升级目标 |
| --- | --- | --- |
| 对话历史 | Redis 保存近期对话和摘录摘要，默认 24 小时过期 | PostgreSQL 保存完整对话，Redis 加速读取近期上下文。Redis 过期后从 PostgreSQL 恢复 |
| 会话并发 | Redis WATCH 避免保存时互相覆盖 | 给生成请求加限时租约和写入版本号。同一会话并发请求有明确的冲突处理 |
| 较早轮次摘要 | 超出近期窗口后做有界的问答摘录 | PostgreSQL 保存带覆盖序号的滚动摘要，后台分批增量更新 |
| Agent 断点 | LangGraph 执行状态随请求存在 | 接入 PostgreSQL Checkpointer，在工作流节点边界保存状态 |
| 在线性能 | 查询在检索前计算向量 | 先加查询向量缓存，基于评测结果再决定候选缓存 |
| 文档入库 | MinIO 保存解析和索引准备产物，PG 记录断点 | 延用第十二节的设计，入库断点继续独立于问答缓存 |

### 13.2 阶段一｜对话归档与 Redis 回填

1. **增加 PostgreSQL 数据结构。** 建 `conversations`、`conversation_messages` 和 `conversation_requests`。会话用服务端 UUID 标识，消息保存单调递增的序号、角色、正文和引用标识。请求保存请求 ID 与运行状态。消息和请求的唯一约束都包含会话 ID。多用户部署时，会话读取、缓存及恢复按已验证的身份授权。
2. **在现有入口接入归档。** 普通问答和 SSE 共用一套记录接口。生成前登记请求，完成时将用户消息、助手消息、引用和请求终态放进同一 PostgreSQL 事务。客户端断连时，沿用已生成内容的保存动作，标记为 `interrupted`。重复请求 ID 返回已有状态，避免追加重复对话。
3. **改 Redis 读取方式。** 提交 PG 后更新或者失效近期会话缓存。读取时按会话版本核对，缓存失效或 Redis 暂时不可用就从 PG 载入近期窗口。近期缓存只保存授权范围内的会话。已过期的旧 Redis 会话无法回填，升级期间仍可读取尚存的旧会话并按显式迁移流程导入。
4. **接历史分页。** 按消息序号向前翻页，延用现有请求中的会话标识，逐步迁移到服务端生成的 UUID。对有既有公开 `default` 会话的部署，新持久化入口用独立会话 ID 避免多个浏览器写入同一个默认会话。

**验收**　发三轮消息后清理 Redis 缓存，换另一个 API 实例读取，近期窗口与历史分页一致。重复发送同一请求 ID 只保留一次归档。SSE 断连后能查询部分答案与中断状态。

### 13.3 阶段二｜会话并发与长期摘要

1. **给同一会话加生成租约。** 使用 PostgreSQL 会话行锁分配生成权，记录请求 ID、随机持有者令牌和过期时间。续租和归档时再次校验持有者及有效期。租约过期后新请求可接管，迟到结果不能写入历史。实施记录见 13.8。
2. **将摘要移到后台。** 在 `conversation_summaries` 记录摘要正文、`covered_through_seq` 和版本。近期保留原始对话。超过窗口的已完成轮次按批压缩，输入为上一版摘要和新增原文。摘要更新使用覆盖序号比较，迟到的写入不能回滚进度。
3. **保持引用和事实边界。** 摘要用于意图、偏好和代词上下文；知识库事实仍由当前索引和引用支撑。摘要生成失败时继续使用上一版和最近原文，完整对话仍可查询。

**验收**　向同一会话同时发两次生成请求，验证冲突响应与过期接管。让摘要任务乱序完成，覆盖序号保持递增。将 `interrupted` 标记保留到历史页，按规则决定是否进入摘要。

[Redis 锁的持有者校验](https://redis.io/docs/latest/develop/clients/patterns/distributed-locks/)

### 13.4 阶段三｜接 LangGraph 持久化 Checkpoint

1. **接入 PostgreSQL Saver。** 给 `GraphAgentService.workflow` 配置持久化 Checkpointer。核对当前 LangGraph、checkpoint 包与 psycopg 的兼容性，使用测试库演练初始化迁移。Checkpoint 的 `thread_id` 由已授权的会话 ID 和独立的 Agent 执行 ID 派生，同一会话的不同执行可以区分。
2. **定义恢复点。** 在决策完成、工具返回、准备生成等节点保存可序列化的状态。工具调用用执行 ID 加步骤 ID 做幂等键，保存已完成的工具结果。断点后的外部调用如果可能产生副作用，工具侧也需支持对应的幂等 ID。
3. **接恢复入口。** 通过执行 ID 查找断点。恢复前核对所属会话、请求状态与生成租约。默认恢复到最近可用节点。已输出的 SSE 文本从归档读取，恢复后的回答可重新生成该段内容，浏览器显示一次完整的新输出。
4. **设置保留和清理。** 完成或过期执行的工作流状态按保留策略回收，对话归档依照其独立的保留策略处理。删除或重置会话时，清理授权范围内的缓存与工作流状态。

**验收**　让 Worker 在工具结果提交后退出，重启后从断点继续，并检查已完成的工具没有重复调用。验证另一个会话无法读取或恢复此断点。另测模型生成途中断连时，界面能区分已有部分文本和恢复生成的结果。

[LangGraph Checkpointer 与线程状态](https://docs.langchain.com/oss/python/langgraph/persistence)

### 13.5 阶段四｜先做查询向量缓存，再测候选缓存

| 层级 | 缓存键与失效方式 | 上线条件 |
| --- | --- | --- |
| 查询向量 | 查询文本哈希、嵌入模型标识、模型版本、归一化与向量维度。先使用改写后的实际检索查询 | 从所有调用同一查询嵌入函数的入口接入；Redis 读取失败时现场计算。模型或编码参数变化时自动换键 |
| 召回候选 | 查询哈希、库或授权范围、文档过滤、活跃代次、内容修订号、召回参数及检索配置 | 只有压测显示召回仍占主要开销时才接入。只保存候选 ID 和必要分数，读取时按当前版本核对正文与权限 |
| 精排候选 | 在召回键基础上加候选集合指纹、精排模型版本和 top-k | 等精排成为可测瓶颈后再接入，确保候选列表相同才复用排序结果 |

向量缓存先做可配置开关，给键设置 TTL 和容量预算。阶段初期先比较有重复查询与无重复查询两组。记录命中率、嵌入耗时、检索 P95 和缓存错误率。缓存可用性独立于问答接口，禁用缓存时沿用已有检索路径。最终回答仍由当前会话上下文和取回的证据生成。

**验收**　相同查询命中一次向量缓存；改变模型版本后自动重新计算。候选缓存如果进入下一阶段，追加文档更新、恢复旧代次、按文件查询和授权变化用例，验证旧候选失效、查询范围正确。

### 13.6 实施顺序与交付

1. **先合对话归档。** 一个普通问答和一个 SSE 断连场景跑通 PG 写入、Redis 回填、历史分页及请求幂等。
2. **再加租约和摘要。** 验证多实例下的同会话冲突，以及摘要乱序写入。
3. **再接 Agent Checkpoint。** 演练工具节点后的故障恢复，记录实际恢复到哪个节点。
4. **最后加在线向量缓存。** 同一题集分别跑启用前后，记录延迟和命中；候选缓存按结果另行取舍。

优先交付对话归档，这项能直接补齐与 Super Agent 的主要差距。以后展示项目时，可用「跨实例找回会话」、「Agent 从工具节点继续」、「重复查询少一次嵌入」三个演示分别说明效果。

### 13.7 阶段一实施与效果检测

本轮新增迁移 `0006`。启用 `RAG_CONVERSATION_ARCHIVE=true` 后，普通问答、SSE、联网问答和 Agent 接口都走请求级归档。PostgreSQL 在同一事务保存请求终态、完整消息和引用。浏览器使用同一个请求 ID 串联 SSE 与非流式回退，刷新页面后通过历史接口恢复近期消息。历史接口支持使用 `before` 游标分页。

Redis 缓存键包含会话 ID 和 PG 修订号。读缓存前查询 PG 的会话行获取最新修订号。缓存命中时跳过消息表读取。清空 Redis 后，在另一个应用实例上可以读取 PG 并重新回填。原来的清空记忆入口仅重置模型使用的上下文窗口，历史归档还可以分页查看。

验证在独立本地 PostgreSQL 17 上执行，Redis 使用 Fakeredis 模拟两个客户端，模型使用固定输出。实际观测如下。

| 验证场景 | 结果 |
| --- | --- |
| 数据库迁移 | `0005 → 0006 → 0005` 在独立 PostgreSQL 上执行成功 |
| 两个实例处理相同请求 ID | 模型只执行一次。重复请求返回存档结果，改变问题或正在生成时返回 409 |
| 冷读与缓存命中 | 冷读一次消息表，缓存命中零次消息表查询。两条路径都查询会话修订号 |
| 清空或模拟断开 Redis | 能继续从 PostgreSQL 读取，同时保留未截断的原始消息及引用 |
| SSE 客户端断连 | 测试在发送生成分片时模拟断开，服务关闭生成器并保存已生成内容，历史标为 `interrupted` |

本次先交付归档、恢复和请求幂等。生产多用户部署仍需把会话绑定到认证用户。现有临时 Redis 会话没有自动导入流程。会话级串行生成、后台摘要和 Agent Checkpoint 属于后续阶段。真实 Redis、完整容器联调与 P95 数据仍待采集。

启动示例：

```powershell
$env:RAG_CONVERSATION_ARCHIVE = 'true'
docker compose -f docker-compose.yml -f docker-compose.memory.yml up -d --build --wait
```

### 13.8 会话生成租约实施与验收

迁移 `0007` 为 `conversations` 增加 `generation_request_id`、`generation_owner` 和 `generation_expires_at`。启用 `RAG_CONVERSATION_ARCHIVE=true` 并使用会话记忆时，普通问答、SSE、联网问答和 Agent 请求共用这套租约。PostgreSQL 在同一事务内判断生成权和归档结果，Redis 用于读取近期上下文。

1. **申请。** 对会话行加锁后登记请求。持有有效租约时，同一会话的新请求返回 HTTP `409`，已完成的请求仍可按原请求 ID 重放。
2. **续租。** 默认有效期为 120 秒，通过 `RAG_CONVERSATION_LEASE_SECONDS` 配置。生成期间每隔不超过 30 秒续租，PostgreSQL 以数据库时钟判断是否已过期。
3. **接管和归档。** 过期后下一条请求可以取得新租约。归档时校验请求 ID、持有者和有效期，防止旧请求把迟到的结果写入历史。完成、失败或 SSE 断连归档后释放生成权。
4. **部署。** 停止或排空旧版问答实例，执行 Alembic 迁移到 `0007`，再启动新版实例。各实例连接同一个 PostgreSQL 数据库才能协调同一会话。

独立 PostgreSQL 17 的 8 项归档测试通过，覆盖两实例同时尝试给同一新会话申请租约、续租、过期接管、迟到写入和断连后的后续提交。`0005 → 0007 → 0005` 迁移实测通过。完整 Docker 联调待可运行容器的环境验证。
