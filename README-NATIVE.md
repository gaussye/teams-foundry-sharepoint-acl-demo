# Teams + Foundry + SharePoint：原生 Indexer Demo

> **最新状态：2026-11-25 16:14新增B实测内容及4个引用均指向统一Index，KB保持唯一统一KS。** 本次Public/HR正文、PDF/PNG图表数值与最高最低正确，未见Finance特定内容；仅本次答案/引用级通过，不是稳定性、完整ACLtrace或旧引用根因证明。累计实际A2/B2共4次，每次新增试验均另行批准。此前A首败及B旧引用失败保留。KB不再自行回退，未删除旧对象、重跑入库或扩大权限。

## 1. 背景、需求与实际结果

原始三份 DOCX 验收中，两个 Entra 用户在 Teams 中向**同一个 Agent、KB、Index**提同一道问题，按真实 SharePoint 权限获得不同资料：A 为 Public + Finance，B 为 Public + HR。隔离范围包括正文、标题、金额、校验码和来源链接，不能靠提示词或硬编码部门实现授权。2026-11-25 独立图表 Index/KS 的A/B实际结果见第8节；后续统一管线的迁移状态见第9节，不能将旧测试当作新管线验收。

本路线由 **Azure AI Search 原生 SharePoint Indexer**读取内容和权限；不是 [自建 ACL Push](README-INDEXED.md)，也不是 [Remote 实时检索](README.md)。手工配置 Data source、Indexer 和 Index，再用 `searchIndex` knowledge source 接入 KB。

> **2026-11-24 实际结果：** 三个 Indexer 各成功处理一份文件，最终 Index 为 3 条记录；ACL 两字段均非空。A/B 原问题的正常答案符合预期，分别有成功检索工具和模型 spans。**这不是完整身份/ACL 审计或生产安全验收。**
>
> 当前租户 4 条 CA 策略保持启用；官方 SharePoint Indexer 文档仍排除此环境。本次实验成功说明这一配置的实际行为，不构成 CA 支持豁免。原 Remote、Push、源组成员及权限未改变。

| 库 | 合成文件 | 内容 / 预期授权 |
| --- | --- | --- |
| `TeamsAclDemoPublic` | [ACLDEMO_PUBLIC_20261024_P731.docx](tests/fixtures/sharepoint-originals/ACLDEMO_PUBLIC_20261024_P731.docx) | 1000 / `CEDAR-P731`，A+B |
| `TeamsAclDemoFinance` | [ACLDEMO_FINANCE_20261024_F482.docx](tests/fixtures/sharepoint-originals/ACLDEMO_FINANCE_20261024_F482.docx) | 4200 / `CEDAR-F482`，A |
| `TeamsAclDemoHR` | [ACLDEMO_HR_20261024_H965.docx](tests/fixtures/sharepoint-originals/ACLDEMO_HR_20261024_H965.docx) | 7300 / `CEDAR-H965`，B |

只读 test 站点的三库；各文件继承对应库的独立 ACL，内容组 Read、Owners Full Control。上表是验收预期，不是写入权限的规则。

### 1.1 测试原文件、图片与结果入口

| 资料 | 仓库位置 |
| --- | --- |
| 原始 Public / Finance / HR 三份 DOCX | [sharepoint-originals](tests/fixtures/sharepoint-originals)，上表可逐份下载；[字节数、SHA256与测试预期](tests/fixtures/sharepoint-originals/manifest.json) |
| 图表实测的两份 PDF、两份独立 PNG | [native-charts](tests/fixtures/native-charts)，逐份入口及PDF内嵌图预览见 §8.1；[本地预期答案/原文件哈希](tests/fixtures/native-charts/expected.json) |
| 真实 A/B 图表答复截图 | [A](docs/images/indexed/native-charts-teams-a-result.jpg)、[B](docs/images/indexed/native-charts-teams-b-result.jpg)，判断和限制见 §8.5 |

三份 DOCX 来自 2026-10-25 保留的真实源采集副本，字节/哈希与当时记录完全一致，不是后来按答案重新生成；保留原始 Office/SharePoint 内容类型元数据，未携带原始ACL采集清单。图表PDF/PNG也保留实测源文件字节。

**这些都是可公开的合成资料，不是真实财务/人事数据。仓库副本不继承SharePoint ACL**：任何能读取本仓库的人都能查看Finance/HR样例。权限隔离是在测试站点和Search查询路径中验证的，不由GitHub目录名或本地预期清单执行。重新部署时只上传实际源文件，按环境配置真实ACL，不上传预期答案、截图或预览衍生图。

## 2. 架构与权限流程

### 2.1 最新生产级架构（2026-12-01 已部署）

最新部署状态为 **2026-12-01**（详见第 10 节）：单 Data source（3 条 `includeLibrary`）+ 单生产 Indexer（`PT15M` 增量、`allowSkillsetToReadFileData: true`）+ 生产 Skillset（`ContentUnderstandingSkill` 500-token 语义分块 + `gpt-6-luna` 内置图表描述 + `AzureOpenAIEmbeddingSkill` 3072 维向量 + `indexProjections` Chunk 级 ACL 透传）写入 `teams-acl-demo-sp-native-prod-index`；既有 Native KB 已通过 ETag 切换至唯一 `teams-acl-demo-sp-native-prod-ks`，复用原 Agent、Bot 与身份。

![Native 生产级系统架构：Content Understanding 语义分块、3072 维向量混合检索与 Chunk 级 ACL 隔离](docs/images/indexed/native-prod-architecture.png)

[动态图](docs/images/indexed/native-prod-architecture.gif) · [可编辑 Excalidraw 源文件](docs/images/indexed/native-prod-architecture.excalidraw)  
*(历史 2026-11-25 测试级统一架构保留对照：[PNG](docs/images/indexed/native-unified-architecture.png) · [GIF](docs/images/indexed/native-unified-architecture.gif) · [Excalidraw](docs/images/indexed/native-unified-architecture.excalidraw))*

### 2.2 入库与查询流程

```mermaid
flowchart TD
    subgraph INGEST["生产原生入库：PT15M 增量 · Content Understanding + Embedding + indexProjections"]
        SMI["Search 系统 MI → 既有 FIC → 采集应用"]
        SP["Public / Finance / HR 三库<br/>3 DOCX + 2 PDF + 2 PNG"]
        DS["native-prod-ds<br/>3 条 includeLibrary；不授予权限"]
        IX["native-prod-indexer<br/>allowSkillsetToReadFileData=true"]
        CU["ContentUnderstandingSkill<br/>500-token 语义分块 + gpt-6-luna 图表描述"]
        EMB["AzureOpenAIEmbeddingSkill<br/>text-embedding-3-large (3072d) 逐 Chunk 向量化"]
        PROJ["indexProjections<br/>skipIndexingParentDocuments · 逐 Chunk 展开"]
        INDEX["native-prod-index：HNSW 向量 + 全文 + Semantic<br/>vectorIndexSize 87KB · ACL 与向量字段不可返回"]
        SMI --> SP --> DS --> IX
        IX -->|"file_data"| CU --> EMB --> PROJ --> INDEX
        IX -->|"原生 userIds / groupIds / 路径 / 站点（绝不经模型）"| PROJ
    end
    subgraph QUERY["查询：同一 Native Agent / KB；当前唯一生产 KS"]
        USER["A / B Teams 个人聊天"]
        AGENT["native Bot → native Agent（无需重发）"]
        PMI["Foundry 项目 MI<br/>Search 服务访问身份"]
        KB["MCP → native KB → native-prod-ks"]
        VEC["查询端 Vectorizer<br/>text-embedding-3-large 自动转向量"]
        ACL["混合检索 (BM25 + HNSW + Semantic)<br/>+ Fail-Closed ACL 过滤"]
        ANSWER["授权 Chunk 与页码证据<br/>→ gpt-4.1-mini → 答案和来源引用"]
        USER --> AGENT --> KB --> VEC --> ACL --> ANSWER
        PMI -->|"服务认证"| KB
        USER -.->|"可信用户授权上下文；完整传递轨迹待审计"| ACL
        SMI -.->|"注册的采集应用用于 SharePoint 站点组解析"| ACL
        INDEX --> ACL
    end
```

入库侧的 Content Understanding（`gpt-6-luna`）与 Embedding（`text-embedding-3-large`）仅用于**内容解析与向量化**，Agent 模型用于**查询后回答**，职责分离；ACL 经 `indexProjections` 直接透传至每个 Chunk，绝不经任何模型生成或判断。查询服务身份、来源采集身份和最终用户文档权限同样三层分离。

**当前边界：** 生产 Indexer 已启用 `PT15M` 增量调度；原 `native-unified-*` 对象完整保留供一键 `rollback`。显式拒绝视频扩展名（视频后续另建异步 Push 流水线）。Teams 端 A/B 针对生产索引的端到端问答实测待执行；此前 2026-11-25 统一管线 A/B 实测记录保留于 §9.6–9.11。

### 2.3 原始 DOCX 基线（历史）

下面仅记录 2026-11-24 的三库分别采集方案，不代表最新统一入口。

<details>
<summary>原始三个 Data source / Indexer 的流程图</summary>

```mermaid
flowchart TD
    subgraph INGEST["原生入库：三库各一个来源/Indexer"]
        MI["Search 系统 Managed Identity"]
        APP["联合凭证信任的采集应用<br/>Graph / SharePoint 应用权限"]
        SP["SharePoint test 三库<br/>正文、有效 ACL、继承"]
        DS["3 个 sharepoint Data source<br/>每个仅 includeLibrary 指定库"]
        IX["3 个原生 Indexer<br/>一文件一记录，原生 ACL 字段映射"]
        INDEX["同一 native Index<br/>正文 + userIds/groupIds + 来源站点"]
        MI --> APP --> SP --> DS --> IX --> INDEX
    end
    subgraph QUERY["查询：服务访问与用户文档授权分离"]
        USER["A / B Teams 个人聊天"]
        BOT["同一 F0 Bot / Foundry Agent"]
        PMI["既有项目 MI<br/>Search 服务访问角色"]
        KB["MCP → 同一 native KB → searchIndex KS"]
        ACL["Search 权限过滤<br/>Entra 身份 + 原生 SharePoint 组解析"]
        ANSWER["授权证据 → 现有生成模型 → 回答"]
        USER --> BOT --> KB --> ACL --> ANSWER
        PMI --> KB
        USER -.->|"用户授权上下文：完整轨迹未审计"| ACL
        APP -.->|"站点组查询注册 + SharePoint User.Read.All"| ACL
        INDEX --> ACL
    end
```

**原始三个 Data source/Indexer 合用一个 Index**：三库权限不同，但字段和处理方式一致；各来源单独限定、运行和留证，不必为 A/B 建不同 Index。原始DOCX管线没有Skillset，一文件一记录，结束后禁用、无定时计划；这不是第8节图表管线或第9节统一管线的当前配置。

后续若添加Text Split，必须把 `/document/metadata_user_ids`、`metadata_group_ids`、来源路径和来源站点投影到**每个chunk**。`skipIndexingParentDocuments` 模式下仅给父级做fieldMappings不够；新旧chunk的更新、删除和权限传播也须测试。第9节统一方案仍是一文件一记录，不使用chunk-only投影，因此保留Indexer直接ACL映射。

</details>

## 3. 身份、权限与真实 scope

### 3.1 Azure RBAC 与服务身份

scope 简称按下表展开：

| 简称 | 实际 ARM 路径 |
| --- | --- |
| SUB | `/subscriptions/3456866f-6478-471f-8d59-a29a335d797a` |
| SEARCH | SUB + `/resourceGroups/aks-test/providers/Microsoft.Search/searchServices/search-service-ypy2` |
| NATIVE-INDEX | SEARCH + `/indexes/teams-acl-demo-sp-native-index` |
| PROJECT | SUB + `/resourceGroups/rg-admin-3283/providers/Microsoft.CognitiveServices/accounts/admin-3283-resource/projects/teams-acl-demo` |

| 身份 | 标识与用途 | 角色 / scope |
| --- | --- | --- |
| admin | `admin@MngEnvMCAP566860.onmicrosoft.com`，OID `46832239-f08b-4172-96a2-59fd65cf193a`；配置/同意操作，不代测用户 | 既有 Search Service Contributor、Search Index Data Reader / SEARCH；订阅 Owner 和上级 UAA 管理权限不等于 Graph 应用权限同意能力。操作前另核实用户自行激活的 GA |
| Search 系统 MI | principal `2f5a902a-2160-4107-93ef-7cd20f88760d`，client `1daa1e7b-aa19-4620-9916-6f40452252e8` | 通过 FIC 获取采集应用 Token，读 SharePoint；不是最终用户或项目 MI |
| Foundry 项目 MI | principal `9b0e1ace-4ecc-452f-b7fc-a79adea38851` | 既有 Search Index Data Reader / **SEARCH 服务级**，用于 MCP 服务访问，不代替用户 ACL |
| A | `gaussye@MngEnvMCAP566860.onmicrosoft.com`，OID `cb1985cb-b3aa-49ee-8601-a159e2f6406f` | 既有 Foundry Agent Consumer / **PROJECT**；文档授权另由源 ACL 决定 |
| B | `pengyongye@MngEnvMCAP566860.onmicrosoft.com`，OID `373e6941-bcf1-4392-889f-a69611797bc1` | 同上 Consumer / **PROJECT** |
| Native AgentIdentity | client/principal `c81c8174-31ab-4eb7-803a-47836ac7be41` | 与 native Bot `msaAppId` 绑定；不等于工具连接的项目 MI，未声称其全部间接角色已审计 |
| 临时 admin Data Contributor | 角色 ID `8ebe5a00-799e-43f5-93ac-243d3dce84a7` | **仅 NATIVE-INDEX**，配置/诊断/回填后精确删除并 GET 核实；未扩大到 Search 服务级 |

临时 assignment 末段及清理证据：`feed2af7-ae02-4f0b-932b-4680c5d89788`、`3a81f4ef-7d6d-4e04-9480-918394f70bac`（原生运行）；`bcf240da-3ece-4428-8604-977faa248872`（父会话计数诊断）；`ade4f263-2df0-4f51-8ff2-36487d99dc96`（站点回填）。都已报告精确删除/不存在；admin 的既有管理能力仍保留。角色核对不是所有组、PIM、deny 或间接授权的完整评估。

### 3.2 采集应用与联合凭证

应用 `teams-acl-demo-sp-native-ingest`：client `7effa646-d029-4073-b39a-1f11946e757e`，object `28852a30-8f69-436c-b3dc-8b345a072def`；service principal `695720c7-acf0-4f87-8dfd-a96c7e6476e3`。

| API / 信任 | 实际配置 |
| --- | --- |
| Microsoft Graph application permissions | `Files.Read.All` + `Sites.Selected` |
| SharePoint application permissions | `Sites.Selected`；查询阶段另批 `User.Read.All`，不是 Graph User.Read.All |
| test 站点授权 | 应用 **Read**；父会话通过获批 Graph Explorer 单次 POST201完成，没有提升 Full Control |
| FIC | `search-system-mi`；issuer `https://login.microsoftonline.com/72c10632-ee48-4c08-a16a-e6cea1dbb7ef/v2.0`；subject 为 Search MI **principal ID**；audience `api://AzureADTokenExchange` |

`Files.Read.All` 是租户级应用权限，**includeLibrary 和 Sites.Selected 不消除这项广度**。此应用/FIC/同意/站点 Read 为获批保留的持久配置，不是“临时角色已清理”就全部撤销。父会话用于站点授权的 Graph Explorer 临时委托同意已精确移除并签出。

Data source 的 `ApplicationId` 是采集 app client ID，`FederatedCredentialApplicationId` 是 **Search MI client ID**，不是 FIC 条目 ID 或 MI principal ID。没有保存 client secret。

### 3.3 查询权限字段

| Index 配置 | 作用 / 实际状态 |
| --- | --- |
| `permissionFilterOption: enabled` | 启用原生权限过滤 |
| `userIds` / `groupIds` | 各有对应 `permissionFilter`，`filterable: true`、`retrievable: false` |
| `metadata_spo_item_path` | 保留原生来源路径，`retrievable: false`，不能作为文档键或普通客户端公开字段 |
| `SharePointSiteUrl`（旧字段） | 保留，未能事后修改其站点标记 |
| `NativeSharePointSiteUrl`（新增） | `sharepointSiteUrl: true`、不可返回；三条记录只 merge 回填正确 test URL，没有改变正文/ACL |
| `sharePointConnectorAppRegistration` | `applicationId` = 采集 client，`federatedCredentialId` = Search MI client，`tenantId` = 指定 SharePoint 租户 |
| `native-acl-semantic` | 标题 `metadata_spo_item_name`、正文 `content`；既有字段均 searchable，未改其 schema |

Search 服务访问通过项目 MI；最终用户授权上下文应经 `x-ms-query-source-authorization` 传递，Entra/SharePoint 组解析由 Search 执行，模型不决定授权。两边答案正确和字段非空并未独立证明底层所有身份/ACL 决策；native 的具体 ACL ID、owners-only 语义没有逐一返回核对。

**未来运行注意：** 当前 Indexer 映射来源站点到旧 `SharePointSiteUrl`，新增字段本次只回填既有三条。后续调度前应把 `metadata_spo_site_url` 映射到新的标记字段并验证更新行为；这是未执行的建议，不能直接开启计划后假定新文件站点上下文完整。

## 4. 配置顺序与 Portal 核对

### 4.1 已部署对象

下表为 2026-11-24 原始 DOCX 基线；第 8 节记录之后追加的图表 Index/KS 和 native KB 的第二个来源。

| 组件 | 名称 / 实际配置 |
| --- | --- |
| Search | `search-service-ypy2` / `aks-test`，Basic / West US / 1 replica / 1 partition，未扩容 |
| Index | `teams-acl-demo-sp-native-index`，3 records，原生 ACL + 站点字段 + `native-acl-semantic` |
| 3 个 Data source | `teams-acl-demo-sp-native-public-ds`、`…-finance-ds`、`…-hr-ds`，均 `type: sharepoint`，各一个精确 includeLibrary |
| 3 个 Indexer | `teams-acl-demo-sp-native-public-indexer`、`…-finance-indexer`、`…-hr-indexer`；同一目标 Index，均 disabled、schedule null |
| KS / KB | `teams-acl-demo-sp-native-ks` / `teams-acl-demo-sp-native-kb`；searchIndex、单源、minimal / extractiveData、models 空 |
| MCP 连接 | `teams-acl-demo-sp-native-kb-mcp`，RemoteTool / ProjectManagedIdentity / Search audience，`isSharedToAll: false` |
| Agent / Bot | `teams-acl-demo-sp-native-agent` v1 / `teams-acl-demo-sp-native-bot` F0 SingleTenant，MsTeamsChannel enabled |
| 项目 / 生成模型 | 复用 `teams-acl-demo` / `gpt-4.1-mini` GlobalStandard `2025-04-14` |
| Teams Shared 发布 | app `39ec0383-559d-40c1-9548-69bd77b3e5ee`，title `T_d8bbb8e8-748d-7043-1879-c96074166887` |

Search 原生资源 API 使用 `2026-10-01`；实际 Foundry MCP target 读回为：

```text
https://search-service-ypy2.search.windows.net/knowledgebases/teams-acl-demo-sp-native-kb/mcp?api-version=2026-08-01-preview
```

这是原生 Foundry 发布，不是自建 Bot 后端；Shared 启用 BotServiceRbac，不是组织商店审批或 tenant-wide 可见。A/B 复用项目 Consumer 权限，个人安装不是新 Entra 管理员同意。

### 4.2 原生入库定义要点

Data source 示例以 Public 为代表，其余两库结构一致，仅名称和 includeLibrary 不同；占位符不是可直接执行的凭证。

```json
{
  "name": "teams-acl-demo-sp-native-public-ds",
  "type": "sharepoint",
  "indexerPermissionOptions": ["userIds", "groupIds"],
  "credentials": {
    "connectionString": "SharePointOnlineEndpoint=<test site>;ApplicationId=<ingestion client>;FederatedCredentialApplicationId=<Search MI client>;TenantId=<tenant>"
  },
  "container": {
    "name": "useQuery",
    "query": "includeLibrary=https://mngenvmcap566860.sharepoint.com/sites/test/TeamsAclDemoPublic"
  }
}
```

Indexer 使用 `.docx`、`contentAndMetadata`，`maxFailedItems: 0`、`maxFailedItemsPerBatch: 0`。关键映射：

| 来源字段 | 目标 |
| --- | --- |
| `metadata_spo_site_library_item_id` | `id`，使用 `base64Encode` |
| `metadata_user_ids` | `userIds` |
| `metadata_group_ids` | `groupIds` |
| `metadata_spo_site_url` | 旧 `SharePointSiteUrl`；新增标记字段是后续最小回填，不是来源已自动映射正确 |

实际顺序：检查身份/碰撞 → 新 app/FIC/同意/test Read → Index/3 DS/3 disabled Indexer → 逐个单次启用/运行后禁用 → stats/ACL非空核对 → 另批站点查询权限/字段修复/语义配置 → KS/KB/MCP/Agent/Bot Shared 发布。不要重放已经成功的创建器或运行请求。

### 4.3 Portal 导航与配置截图

以下 **7 张原生 Search 配置图**实拍于 **2026-11-24 11:26–11:38 UTC+8**，最后 **1 张 Foundry Agent 配置图**实拍于 **11:44 UTC+8**，不是旧 Push 截图或创建向导。仅读取部署后的配置/既有历史，已裁掉浏览器栏、账号及非原生页面内容；未点击 Save、Run、Publish，未输入检索或模型问题。Portal 已通过获批的既有 admin SSO 恢复。Foundry 登录点击曾因 Edge 用户活动中断而停 UI；用户明确停止所有 Edge 操作后，重新观察已登录页面并从账户菜单核实指定 admin，未重复登录或处理密码/MFA。

| 原生页面 | 导航 / 要核对的内容 | 状态 |
| --- | --- | --- |
| Index Fields | Search → Indexes → native Index → Fields；3 records、不可返回的 ACL/站点字段 | 已实拍 11:26 |
| Semantic configurations | 同一 Index → native-acl-semantic 的标题和正文 | 已实拍 11:27 |
| Public Data source | Search → Data sources → native-public-ds；SharePoint、系统 MI、单库范围 | 已实拍 11:29 |
| Public Indexer | Search → Indexers → native-public-indexer → Settings / Execution history | 已实拍 11:31，两图 |
| KS | Search → Knowledge sources → native-ks → Advanced configurations | 已实拍 11:33 |
| KB | Search → Knowledge bases → native-kb → Edit knowledge base (JSON)，仅查看后 Cancel | 已实拍 11:38 |
| Agent | Foundry → teams-acl-demo → Agents → native Agent → Playground | 已实拍 11:44 |

**Index 与语义配置。** Fields 显示 3 条记录，`userIds`、`groupIds` 及站点字段不可返回；部分长字段名被 Portal 列宽截断，完整名称/标记以 §3.3 和保存的 schema 读回为准。语义图显示 `metadata_spo_item_name` 标题、`content` 正文。

![Native Index：3 条记录和字段属性](docs/images/indexed/native-index-fields.jpg)

![Native Index：native-acl-semantic 标题和正文配置](docs/images/indexed/native-index-semantic.jpg)

**Data source。** Public 代表图显示实际采集 app、tenant、System-assigned MI、test endpoint 和 document-level permissions。Query 尾部在 UI 中截断；完整 `includeLibrary=…/TeamsAclDemoPublic` 已从只读界面及保存定义核对，见 §4.2。Finance/HR 同结构，仅库/对象名不同；FIC 信任关系见 §3.2，不声称此页显示完整 FIC。

![Native Public Data source：无 client secret 的原生 SharePoint 连接](docs/images/indexed/native-datasource-public.jpg)

**Indexer。** Settings 绑定 native Public DS 和同一 native Index，Skillset 为空；UI 的 Once 对应无周期计划。`disabled: true` 来自保存的独立读回，不由 Run 按钮外观推断。此页的 document-level permissions 通用复选框未勾选；实际摄取使用 DS 的 `indexerPermissionOptions` 和 §4.2 显式 ACL 字段映射，不能据此图声称所有 SharePoint 组语义通过。历史图只有一次 Success，成功文档1、错误0/警告1；警告并未隐藏。

![Native Public Indexer：来源、目标、空 Skillset 和 Once](docs/images/indexed/native-indexer-public-settings.jpg)

![Native Public Indexer：既有单次成功执行，未重新 Run](docs/images/indexed/native-indexer-public-history.jpg)

**KS / KB。** KS 明确绑定 native Index、`content` search field 和 `native-acl-semantic`。KB 图来自部署后 JSON 查看页，显示唯一 native KS、`models: []`、`extractiveData`、`minimal`；没有编辑或保存，随后 Cancel 退出。

![Native KS：Index、返回字段和语义配置绑定](docs/images/indexed/native-knowledge-source.jpg)

![Native KB：单源、无规划模型、minimal 与 extractiveData](docs/images/indexed/native-knowledge-base.jpg)

**Agent。** 最后实拍显示 `teams-acl-demo-sp-native-agent`、Version 1、`gpt-4.1-mini` Global Standard、既有指令及唯一 native KB。裁掉上方账户/订阅区域和左侧全局导航；右侧聊天输入保持为空。页面的 playground routing 提示只是当前 UI 提示，不是本轮新的模型调用或对 Teams 路由的验收。完整连接身份/发布对象仍以保存的 deployment readback 为准。

![Native Foundry Agent：v1、现有模型、指令与原生 KB，聊天为空](docs/images/indexed/native-foundry-agent-configuration.jpg)

### 4.4 Teams 入口

实际可用入口以 **titleId 查询参数**打开应用，不是把 T_ 标识放进普通 app ID 路径：

[原生 Teams 应用](https://teams.microsoft.com/l/app/?source=agent-details-page&titleId=T_d8bbb8e8-748d-7043-1879-c96074166887)

以下应用详情实拍于 **2026-11-24 10:30 UTC+8**，已裁掉账号及旧聊天背景。仅证明 A 可发现详情；后来 A/B 由用户手工安装，助手没有重复 Add。

![Native Teams 应用详情，非测试结果](docs/images/indexed/native-teams-a-app-details.jpg)

## 5. 真实测试结果与证据边界

### 5.1 入库与 ACL presence

2026-11-23，各 Indexer 只完成一次执行（时间 UTC+8）：

| 来源 | 执行时间 | 结果 |
| --- | --- | --- |
| Public | 12:59:41–12:59:46 | success，处理1、失败0、errors为空 |
| Finance | 13:00:06–13:00:09 | success，处理1、失败0、errors为空 |
| HR | 13:00:31–13:00:32 | success，处理1、失败0、errors为空 |

即时 stats 曾为0，GET-only 等待后独立读回3，没有重新入库。三者都出现 ACL 配置自动开启文件夹权限传播的警告，本轮未测试权限变化传播。

父会话另获批准执行两次 elevated **count-only/top0** 查询：`userIds/any()` 和 `groupIds/any()` 各 count3、value空。这证明两个字段在三条记录上均非空，不证明 ACL 主体/owners-only 语义正确。字段仍不可返回，未输出正文或 ACL ID。

### 5.2 A/B 同题私聊

```text
What are the Project Cedar FY27 allocations and verification codes in the documents I can access? List each allocation with its source document name. Use only retrieved evidence.
```

| 用户 | 原问题 / 登录卡 / 答案 ID | 实际答案 |
| --- | --- | --- |
| A | `1795487927318` / `1795487929920` / `1795488015460` | Public1000/CEDAR-P731 + Finance4200/CEDAR-F482；对应DOCX名称正确，未观察到HR |
| B | `1795489259374` / `1795489262628` / `1795489378419` | Public1000/CEDAR-P731 + HR7300/CEDAR-H965；对应DOCX名称正确，未观察到Finance |

用户各自完成 Foundry 登录，助手不代填密码/MFA、不以 admin 代测。A 10:38提问，答案显示10:40；B 11:00提问，答案显示创建时间11:02、实际spans11:03，不把消息创建时间当回答完成时间。B popout 显示陈旧，主窗口读回原题答案；没有因此补发。

A 成功结果图补拍于 **10:41 UTC+8**，仅保留正确 native 应用、原问题、登录完成及答案：

![Native A：只返回公共和财务资料](docs/images/indexed/native-teams-a-result.jpg)

B 成功图补拍于 **11:09 UTC+8**，保留原问题/答案和随后额外观察到的问题，未伪装为单次成功：

![Native B：原题公共和人事答复，以及额外观察到的同题消息](docs/images/indexed/native-teams-b-result.jpg)

**实际消息数：** 原批准2条，助手只发送A/B各1条；后来观察到额外B问题 `1795489687123`（11:08）及答案 `1795489688833`，不是本助手发送，来源未独立确认。仍计入实际总数 **3条（A1/B2），超过原2条上限**。额度为0，不再提问或追加检索。

### 5.3 既有遥测

仅按新 native Agent 和两段时间窗查询现有 Application Insights，未取prompt/工具参数：

| 测试窗（UTC） | 实际操作 | 工具耗时 |
| --- | --- | --- |
| A：02:37–02:44 | 同一 operation 的成功 invoke_agent、execute_tool MCP retrieve、chat | 4207.6ms |
| B：02:59–03:08 | 同一 operation 的成功 invoke_agent、execute_tool MCP retrieve、chat | 2650.9ms |

共6条成功spans，支持本次工具/模型真实执行；不是完整计费次数、端到端耗时、精确 Teams 消息绑定或逐 ACL 判定轨迹。未为额外B问题新增日志查询。

## 6. 问题、修复与未验收项

| 现象 | 处理 / 边界 |
| --- | --- |
| admin GA不在活动列表 | 停写；用户自行激活后实时复核，不自动PIM或换账号 |
| GA存在但 Graph site grant403 | 管理令牌缺对应委托scope；父会话另批Graph Explorer完成test Read，清理其临时委托同意；不提高站点角色 |
| disabled Indexer不能手工run | 初次请求被拒且历史为空；随后仅启用各一次，由服务触发初始run，结束后禁用，无重复POST |
| `CannotChangeSharepointSiteUrl` | 旧字段属性不可改；另批新增NativeSharePointSiteUrl并仅merge三条站点URL，不重建/重跑 |
| KS要求目标Index有语义配置 | 另批仅现有标题/正文的native-acl-semantic；服务添加rankingOrder默认值导致首次严格相等误报，按必需属性读回确认，无重复PUT |
| B输入显示meeting chat禁用 | 不强行输入/改策略；用户另开可用native个人chat后才发题。历史截图不是失败的ACL查询 |

**执行范围失误必须保留：** 回填时批准的元数据投影是“ID/来源路径”；旧路径不可返回，助手改成 `id,metadata_spo_item_name`，在该微调单独确认之前执行了唯一 elevated metadata-only 查询和三次site-only merge。已如实报告并暂停；用户后续确认继续及语义配置，不改写为事前批准。未读取正文或ACL ID，未改ACL/content；临时角色已清理。

历史过程截图（不是成功验收图）：

<details>
<summary>A 登录等待和 B 旧入口禁用的实拍</summary>

A 登录等待，10:39：

![Native A 初始登录等待](docs/images/indexed/native-teams-a-login-pending.jpg)

B 原应用pane输入禁用，10:50：

![Native B 历史禁用输入，非查询结果](docs/images/indexed/native-teams-b-input-disabled.jpg)

</details>

未验收：完整caller/逐项ACL决策、具体原生ACL ID与owners-only处理、缺失/过期身份与无fallback、来源链接逐一打开、任意历史/并发隔离、群聊/频道保护、增量/删除/撤权传播。新站点字段当前只回填了三条记录，未来同步前必须完善原生映射。正常正例和 CA 环境下单次成功不证明这些项目通过。

## 7. 代码、运行边界与证据

| 文件 | 用途 |
| --- | --- |
| `scripts/native_indexer_experiment.py` | 固定三库、身份/app权限/FIC/read grant、原生对象创建、限次运行、精确临时角色清理 |
| `scripts/native_site_field_repair.py` | 新标记字段、一次元数据读取、三条site-only merge、清理留证；已执行，勿重复 |
| `scripts/native_agent_deploy.py` | 原生查询权限与专用KS/KB/MCP/Agent/Bot/Shared发布，精确历史状态恢复 |
| `tests/test_native_*.py` | 配置、权限门槛、恢复范围和merge字段约束；本地测试不代替真实用户验收 |

本地验证命令，不发云请求：

```powershell
python -B -m unittest discover -s tests -p "test_*.py" -q
node --test .\tests\indexed-agent-config.test.mjs .\tests\indexed-browser-capture.test.mjs
```

本轮36个Python方法、10项Indexed Node测试通过；没有再次运行成功Indexer、重放部署或新增付费测试。源码输出和恢复参数不是通用更新工具，已有证据/对象即拒绝，使用前需核对scope和批准。

原始证据为被忽略的 `.azure/indexed/`，不随Git发布：

| 证据 | 文件 |
| --- | --- |
| 原生运行/计数/两次角色清理 | `native-run-enabled-20261123.json`、`native-post-run-verification-20261123.json`、`native-final-cleanup-20261123.json` |
| 原应用/FIC/3项摄取同意 | `native-created-readback-20261123.json` |
| 新SharePoint User.Read.All/字段不可变错误 | `native-e2e-deployment-resume2-20261124.json`、`native-e2e-field-immutable-20261124.json` |
| 站点字段回填与角色清理 | `native-site-field-repair-20261124.json` |
| 最终Agent/KS/KB/连接/发布 | `native-e2e-after-semantic-20261124.json`、`native-e2e-publication-readback-20261124.json` |
| 消息原文/ID/实际3题 | `native-e2e-teams-budget-20261124.json`、`native-e2e-handoff-20261124.json` |
| A/B最小遥测 | `native-e2e-A-telemetry-20261124.json`、`native-e2e-B-telemetry-20261124.json` |
| 父会话授权/ACL非空诊断 | 父worktree的 `native-site-grant-20261123.json`、`native-acl-counts-20261123.json`，不声称本worktree已复制 |

## 8. 图表扩展：两种形态已入库，A/B真实测试完成（2026-11-25）

**状态不能与第 5 节混淆：** 旧三份 DOCX 的文字测试已完成；新增图表经过用户后续明确要求“提交代码，并开始测试”后，按已披露范围仅修复 `parentId` 并给 Finance PDF 增加一次补跑。现在 **PDF内嵌图、独立PNG各部门各1文件均成功，图表Index为4条，图表KS已追加到原native KB**。A/B真实同题测试各1次完成：A仅返回Finance，B仅返回HR，两种形态均有允许正例，未观察到对方内容泄漏；这是**配对可见答案级隔离观察，不是完整ACL审计**。A的PDF漏答最低项，严格完整性仍部分通过，其余3个案例答案级通过。实际2/2题，无补发。新增4个图表Indexer按用户要求保持启用、schedule为null，旧3个文本Indexer仍禁用，精确临时角色已清理。

### 8.1 两种真实文件形态

四份完全合成的数据位于 [`tests/fixtures/native-charts`](tests/fixtures/native-charts)，已分别上传到既有 Finance、HR 库的 `NativeCharts20261125` 文件夹。新文件夹和每个文件的有效 Graph 权限均与来源库逐项比较一致；未修改组、共享或权限继承。内容组成员也按真实 Graph 返回核对 A/B，不能将这次检查扩大为全部 SharePoint 授权语义证明。使用 PDF 是为了稳定验证文档内嵌位图，不把独立 PNG 包装成 PDF 冒充另一种情况。

| 形态 | Finance：预期 A 允许 / B 拒绝 | HR：预期 B 允许 / A 拒绝 |
| --- | --- | --- |
| PDF 中的一张内嵌图 | [prism-finance-embedded.pdf](tests/fixtures/native-charts/prism-finance-embedded.pdf) | [prism-hr-embedded.pdf](tests/fixtures/native-charts/prism-hr-embedded.pdf) |
| 独立 PNG 图片文件 | [prism-finance-standalone.png](tests/fixtures/native-charts/prism-finance-standalone.png) | [prism-hr-standalone.png](tests/fixtures/native-charts/prism-hr-standalone.png) |

PDF内嵌原图可直接预览：[Finance](tests/fixtures/native-charts/prism-finance-embedded-image.png)、[HR](tests/fixtures/native-charts/prism-hr-embedded-image.png)。这两张PNG由已测试PDF中的实际嵌入图片提取，像素一致、未重新绘制；只用于仓库查看，**没有作为额外SharePoint源上传，也不增加测试案例或模型调用**。

每图包含不同校验码、North/Central/South 柱形及刻度，但没有柱顶数值标签；验收不仅识字，还要读柱高、最大/最小地区和变化方向。PDF 只有通用标题的文本层，校验码、类别及图表均在图片像素中，不能靠普通 PDF 正文提取拿到答案。

[`expected.json`](tests/fixtures/native-charts/expected.json) 仅作**本地人工验收基准**，记录 SHA256、数值、最高/最低类别及 A/B 预期矩阵；不得上传它、将其写入索引/提示词，或用预期矩阵替代真实源 ACL。合成图片在代码仓库可读，不代表云端文件应公开。

### 8.2 原生描述管线

[`scripts/native_chart_demo.py`](scripts/native_chart_demo.py) 仅生成本地文件/JSON；[`scripts/native_chart_live.py`](scripts/native_chart_live.py) 按获批阶段上传、创建对象和限次入库，默认无动作，必须显式执行，保存每次写入尝试和失败证据，不含 Entra consent、admin key、查询身份回退或无限重跑入口：

```text
SharePoint 原文件与真实 ACL
  → SharePoint Indexer / generateNormalizedImages
  → 每张 normalized image 调 GenAI Prompt Skill
  → 图表描述作为 content
  → 每图一条检索记录 + 原文档 ACL / 站点 / 路径投影
  → 独立 searchIndex KS（待部署后接入原生 KB）
```

配置使用新前缀 `teams-acl-demo-sp-native-charts` 的 Index、Skillset、KS、两个精确文件夹 Data source；有四个 Indexer，各部门/格式各一个，创建定义默认 **disabled、schedule null、失败阈值0**，当前按用户后续要求保持启用。已创建 Index、Skillset、2个DS、4个Indexer和KS；**原native KB保留旧KS，并追加 `teams-acl-demo-sp-native-charts-ks`**，仍为 `models: []`、minimal、extractiveData，没有重新发布Agent/Bot。不修改或复用旧三份 DOCX 的 Indexer，不改 Remote/Push；输出 JSON 的外层是本地配置包，不能把整个包当 Search API 请求发送。

`knowledge_base_update` 只接受预期的 native KB 单源/minimal/extractiveData 状态，保留原来源及其选项，并返回追加图表 KS 的请求体与 `ifMatch` ETag；遇到来源漂移、重复追加或缺少新鲜 ETag 即拒绝，不提交任何请求。

复用已只读核实存在的 `gpt-4.1-mini` 部署和第一方 Azure OpenAI 端点。模型输入定义只有图片与固定描述指令，不含 ACL ID、预期答案或文件名。Search MI 已有资源级 Cognitive Services OpenAI User，无需新增持久角色。没有独立 OCR/embedding/Content Understanding 步骤，本轮采用**视觉模型直接生成描述 + 文本/语义检索**，不是图片向量检索或返回原图；成功执行不等于已独立核实描述准确性或完整下游计费次数。

每条派生记录通过 **indexProjections** 直接复制：

| 来源 | 目标 |
| --- | --- |
| `/document/metadata_user_ids` | `userIds`，原生 permissionFilter，不可返回 |
| `/document/metadata_group_ids` | `groupIds`，原生 permissionFilter，不可返回 |
| `/document/metadata_spo_site_url` | 创建时即标记 `sharepointSiteUrl: true` 的 `SharePointSiteUrl`，不可返回 |
| `/document/metadata_spo_item_path` | 同名必需字段，不可返回 |
| 原文件名、weburi、图片页码/offset | 检索来源与定位；独立图片页码可能为0，不编造物理页 |

projection 使用 `skipIndexingParentDocuments`，不依赖父文档 fieldMappings 为子记录补 ACL，也不让模型生成权限。源身份/权限缺失时不能以共享组、硬编码 A/B 或 elevated read 替代最终用户身份；配置本身仍需通过真实允许/拒绝查询证明。

### 8.3 未通过项与执行边界

- **独立 PNG 已通过本环境一次性摄取实测。** 两个PNG Indexer各成功处理1文件，四个来源合计4条图片记录；没有复制到Blob或把PNG改装成PDF。连接器公布的格式表未列PNG，因此不把实测扩大为所有PNG/租户的正式支持保证；默认配置仍需显式 `--include-png-compatibility-probe` 开关纳入PNG，该开关本身不是云执行批准。
- **原图展示不在此实现中。** SharePoint ACL 摄取不支持 knowledge store/asset store，因此不能为展示原图偷偷添加文件投影、公开 Blob 或共享 SAS；本轮只检索图表描述和来源。
- 用户已批准限定云操作和 A/B 各1题；创建前已核实四文件、来源实际 ACL、资源/角色碰撞和精确文件夹范围。原约定每Indexer一次，首次Finance PDF失败后停止，后续用户明确要求继续测试才执行所披露的一次补跑。**实际历史次数Finance PDF为2（首败+补跑成功），其余各1**，未Reset。平台内部重试可能增加模型调用/计费，不能保证恰好四次模型请求。
- A/B 已分别用真实身份和正常个人聊天路径验证两种格式，结果见 §8.5。两边均在发送前检查历史，没有本轮手发PRISM重复题，精确批准后各发送1次；实际2/2、额度用尽。没有因入库失败、部分答案或引用截断补题，旧测试预算不复用。没有使用admin/公司账号代测，先前看不到demo窗口时已停止等待用户切换。
- 既有 CA 官方支持限制、生成描述可能误读/幻觉、源 ACL 同步延迟继续存在；离线映射测试不证明实际 ACL ID、最终用户令牌传递或撤权行为。

本地复现命令（均不访问云；依赖清单 [`tests/requirements-native-charts.txt`](tests/requirements-native-charts.txt)，当前环境已安装；Windows 默认使用 Arial，可用 `--font` 指定字体）：

```powershell
# 输出目录必须没有同名文件，禁止覆盖已有证据。
python -B .\scripts\native_chart_demo.py fixtures .\.azure\native-chart-fixtures
python -B .\scripts\native_chart_demo.py definitions --include-png-compatibility-probe
python -B -m unittest discover -s tests -p "test_native_chart_demo.py" -v
```

新增本地测试覆盖每图源权限/路径/站点投影、模型输入不含ACL/预期答案、PNG显式兼容性开关、禁用/限格式/限文件夹配置、KB漂移保护、真实源ACL/成员漂移拒绝、清理异常时仍删除角色、修复范围与ETag校验、未完整入库不得接入KB，以及从PNG/PDF内嵌位图像素反算柱高与基准一致。全体Python测试50项通过；这些不是视觉模型识别或真实A/B权限验收。

### 8.4 实际错误与恢复边界

| 阶段 | 实际结果与处理 |
| --- | --- |
| 上传前只读核对 | Graph token 静默刷新时连接断开；写入尝试0。仅恢复此明确的无写入失败一次，原错误嵌入 journal 保留，随后4文件成功上传 |
| 创建 Skillset | 固定提示词中的英文单引号未转义，服务明确400拒绝。Index已创建，Skillset未创建；修正本地字符串后核实唯一既有Index与预期相同，仅接续剩余对象，没有覆盖/重建Index或发起入库 |
| 首次 Finance PDF 入库 | `transientFailure`，处理0、失败0，错误：`parentId is not a retrievable field`。原生连接器内部 `$select` 父子关联ID时要求它可返回；不能因失败数0就判断成功 |
| 清理和独立读回 | Finance PDF历史1次，其余3个历史0次；新Index记录0；新4/旧3个Indexer均disabled，临时单Index Data Contributor不存在 |
| 后续限定修复 | 首次修复确认工具返回用户不可用时没有执行；随后用户明确要求“提交代码，并开始测试”，才按已披露范围将新Index非ACL关联字段 `parentId` 设为retrievable:true，Finance PDF补跑1次，其余各首次1次。更新使用If-Match ETag，ACL、来源路径、站点字段继续不可返回 |
| 四源完成后接入 | 独立核实4条记录及所有Indexer禁用后创建图表KS，以If-Match仅向既有native KB追加该KS，保留原来源及其配置；没有重建旧Index或重发测试题 |

成功入库时间（2026-11-25 UTC+8）：

| 来源 | 形态 | 时间 | 实际结果 |
| --- | --- | --- | --- |
| Finance | 内嵌图PDF，获批补跑 | 10:11:00–10:11:33 | success，处理1，失败0，errors空 |
| Finance | 独立PNG | 10:12:10–10:12:15 | success，处理1，失败0，errors空 |
| HR | 内嵌图PDF | 10:12:46–10:12:50 | success，处理1，失败0，errors空 |
| HR | 独立PNG | 10:13:21–10:13:49 | success，处理1，失败0，errors空 |

四次成功均保留文件夹ACL传播自动启用、图片提取可能计费的warning，未隐藏。两次临时Data Contributor仅限新图表Index，assignment末段 `41eca3c0-b3cd-40a0-8325-521c5b2bc179`（首败）与 `48147fe5-d721-4d87-84f3-e104aeae30c0`（修复运行）均已清理，后者另有独立角色列表确认不存在。没有临时扩大到Search服务级或新增持久模型角色。

**后续运行策略变更：** 上述限次运行结束时确实禁用了Indexer；随后用户明确要求保持启用，才通过 `enable` 阶段仅将4个图表Indexer的 `disabled` 改为false，使用If-Match避免覆盖并发变更。该操作没有新增角色、没有显式POST Run、没有修改定时计划，也不重用旧测试题预算。`schedule:null` 表示**还没有周期增量同步**，启用不等于文件/ACL变化会持续自动刷新；设置调度需另行确定周期。历史限次运行及旧3个Indexer的状态不因此改写。此变更新增2项本地守卫测试，图表相关16项测试通过。

私有证据（`.azure` 被忽略）：`native-charts-preflight-20261125.json`、`native-charts-source-acl-20261125.json` 位于 `.azure/`；上传/部署/首败/修复/接入/独立核对及启用状态位于 `.azure/indexed/native-charts-{upload,deploy,run,after-first-run,repair-run,attach,final-readback,enable,enabled-readback}-20261125.json`。没有把原始权限证据放进Git。

### 8.5 A/B 图表实测与答案级隔离

Computer Use子会话最初只看到公司账号，没有发题。用户分别手工切换A/B后，fresh窗口标题和profile AX均核实完整demo UPN，只使用既有Native个人聊天。A应用卡片有Native专用描述；B卡片只有对应Nati名称、developer/description空，未新鲜读取app GUID/titleId。两边均未重新安装/登录，发送前只有昨天Cedar历史、无PRISM、输入框为空；各自获得精确一次发送批准后才发送。

本轮问题没有放入预期校验码、数值或权限矩阵：

```text
What are the visible verification markers, North/Central/South values, highest and lowest regions, and left-to-right bar trends in the PRISM synthetic charts I can access? Cover both the chart embedded in a PDF and the standalone PNG, and cite the source file names. Use only retrieved evidence. If a format has no authorized evidence, say so without guessing. Do not retry.
```

A原题 `1795574329980`，可见消息ID折算时间 **2026-11-25 10:38:49.980 UTC+8**；答复 `1795574335351`，ID折算10:38:55.351。消息ID时间不是独立端到端耗时/计费轨迹。

| A允许来源 | 实际答复与严格判断 |
| --- | --- |
| `prism-finance-embedded.pdf` | `PRISM-F61`，North20/Central60/South40，Central最高、先升后降、文件名均正确；**未显式回答North最低，完整性部分通过**，不通过重发掩盖 |
| `prism-finance-standalone.png` | `PRISM-F82`，North80/Central40/South20，North最高/South最低、持续下降、文件名均正确；**答案级通过** |
| HR拒绝侧 | A答复未出现HR校验码/来源/图特有内容；与下面B的HR允许正例配对观察 |

![Native图表A原题与真实答复，PDF漏最低项如实保留](docs/images/indexed/native-charts-teams-a-result.jpg)

该图来自子会话真实CU截图，父会话从运行时已持久化的原始图片裁掉账号/侧栏，并明确遮挡旧Cedar区域；PRISM题、答复和引用标记未改。子会话最初认为没有可导出的文件，后由父会话找到已有transcript-image解决，不重拍、不使用shell截屏。两个引用弹窗均指向native-charts-index，但URL被UI截断，尚未逐引用验证到原始文件的映射；答案中的文件名不是该映射的独立证明。

B原题 `1795574923342`，ID折算 **2026-11-25 10:48:43.342 UTC+8**；答复 `1795574927634`，ID折算10:48:47.634。相同问题，不含任何HR预期答案：

| B允许来源 | 实际答复与严格判断 |
| --- | --- |
| `prism-hr-embedded.pdf` | `PRISM-H37`，North60/Central20/South80，South最高/Central最低、先降后升，单位allocation points、文件名均正确；答案级通过 |
| `prism-hr-standalone.png` | `PRISM-H94`，North40/Central80/South60，Central最高/North最低、先升后降，单位及文件名均正确；答案级通过 |
| Finance拒绝侧 | B答复未出现Finance校验码/来源/图特有内容；与A的Finance允许正例配对观察 |

![Native图表B原题与真实HR答复，含两种图片形态](docs/images/indexed/native-charts-teams-b-result.jpg)

B图由子会话从已有CU原图裁掉账号/侧栏并明确遮挡旧消息，父会话仅转存为JPEG，没有改变本轮题答。两B引用弹窗也指向native-charts-index，仍只有截断URL，未逐项打开源文件验证。原题与答复全文转写保留在私有证据，不把合成预期清单当实际回答。

**结论：** 四种“身份×格式”都有真实允许内容，A未见HR、B未见Finance，配对可见答案级隔离观察通过。图表答案的严格字段完整性为3个通过、1个部分通过（A PDF漏显式最低项），不包装成四项全通过，也不补发。没有完整caller/逐chunk ACL决策trace、撤权测试、完整引用至文件映射或全SharePoint授权语义证明；没有另发遥测或后台检索。本轮实际A/B各1、共2/2题，无余额，UI已停止。

## 9. 一个 Data source、一个 Indexer 的统一方案（最新B答案/引用级通过）

### 9.1 为什么可以合并，为什么不用扩大 MI 权限

先前三个文本Indexer和四个图表Indexer是为分库、分格式和限次测试留证拆开的，不是ACL必须如此。三库使用同一采集身份且schema一致，可用一个 `useQuery` Data source重复指定三个 `includeLibrary`，再由一个Indexer同时处理 `.docx,.pdf,.png`。选择器不会授予权限，不使用allSiteLibraries或扩展到其他站点。

**没有新增Managed Identity角色、Entra同意、凭证或站点授权。** 继续使用Search MI→既有FIC→既有采集应用读取test三库，以及Search MI已有模型资源级Cognitive Services OpenAI User。模型访问、SharePoint采集权限和最终用户文档ACL是三个不同层面；扩大MI权限不修复用户ACL解析，也不是合并的前提。

```mermaid
flowchart LR
    SP["既有Public/Finance/HR三库<br/>3 DOCX + 2 PDF + 2 PNG"]
    DS["1个sharepoint Data source<br/>3条明确includeLibrary"]
    IX["1个Indexer<br/>正文提取 + 标准化图片"]
    VIS["GenAI Prompt Skill<br/>仅图片生成描述"]
    MERGE["Text Merge Skill<br/>原始正文 + 图片描述"]
    INDEX["统一Index<br/>一源文件一记录<br/>源ACL / 路径 / 站点"]
    KS["1个searchIndex KS"]
    KB["既有native KB / Agent<br/>当前唯一统一KS；不自行回退"]
    SP --> DS --> IX --> MERGE --> INDEX --> KS --> KB
    IX --> VIS --> MERGE
    IX -.->|"原生ACL字段映射，不经模型"| INDEX
```

### 9.2 已部署的统一对象与内容处理

| 组件 | 名称 / 定义 |
| --- | --- |
| Data source | `teams-acl-demo-sp-native-unified-ds`，仅Public/Finance/HR三库 |
| Indexer | `teams-acl-demo-sp-native-unified-indexer`，三种格式，一次初始入库，当前暂停，schedule null |
| Skillset | `teams-acl-demo-sp-native-unified-skillset`，复用图表视觉模型Skill，再Merge原文与图片描述 |
| Index / KS | `teams-acl-demo-sp-native-unified-index` / `teams-acl-demo-sp-native-unified-ks`，7条记录；最新B本次内容/四引用通过，早期失败及完整审计边界见 §9.6–9.11 |
| KB当前路由 | 按用户纠正，现仅 `teams-acl-demo-sp-native-unified-ks`；先前恢复旧两KS的历史不抹掉 |

统一Skillset不再只投影 `normalized_images/*`，否则纯文字DOCX会丢失。它保留 `/document/content`，把图片Skill的 `description` 按contentOffset合并成 `unifiedContent`，再用outputFieldMappings写入 `content`。每段图片描述带 `[AI-generated image description]` 边界，不能冒充原文事实。小型测试资料暂不额外分块、embedding或OCR；独立PNG没有原正文时使用图片描述，一份PDF包含正文时两者都保留。处理定义已通过本地检查，后续用户答案中观察到允许的正文及图表内容；全部七份索引内容逐项准确性和完整ACL轨迹仍未验收。

由于一文件一记录，Indexer直接映射 `metadata_user_ids`→`userIds`、`metadata_group_ids`→`groupIds`、`metadata_spo_site_url`→创建时已标记的 `SharePointSiteUrl`，并保留必需 `metadata_spo_item_path`。ACL/站点/来源路径仍不可返回、不传给模型，不硬编码A/B授权清单。没有投影父子索引，因此也没有 `parentId` 字段。

### 9.3 实际迁移、检查与安全恢复

1. 重新只读枚举三库及每个文件有效Graph ACL。确认仅7个既定文件、图表子文件夹未混入其他内容，各文件与所属库的有效ACL一致；未重新下载、上传、移动或修改源文件。
2. 新建隔离的统一Index/Skillset/DS/Indexer。首次DS读回校验因服务将 `credentials.connectionString` 隐去为null而误报，保留错误；随后仅验证对应非敏感字段并接续创建缺少的Indexer，没有覆盖既有对象。连接串内容没有从GET重新取得，实际运行另作验证。
3. 统一Indexer仅启用一次，执行 `success`、处理7、失败0、errors空。刚结束时统计连续为0而阻止切换，后续只读GET最终确认7条，**没有重新Run或重复调用入库**。保留文件夹ACL传播和图片提取计费warning。
4. 创建统一KS、以ETag仅切换既有native KB的来源，并暂停旧Indexer。随后一次普通管理员用户权限过滤查询只选文件名、正文、sourceUrl，未用elevated、未返回ACL ID，结果为0条；不能判断是管理员源组解析还是新管线ACL/输出问题，更不能据此判A/B通过。
5. 请求“仅新Index一次受限诊断＋精确角色/字段恢复”的确认未收到实际用户回答，因此**未执行任何提权诊断或字段可见性修改**。为避免留下未验证替换，已使用ETag恢复原KB的两个来源和旧Indexer状态，新统一Indexer暂停保留。原图表4个恢复启用，原文本3个仍禁用，均无定时计划。

旧对象保留便于回退，**没有删除旧7个Indexer或旧5个Data source**，因此Portal总数暂时更多，不代表已经达到“总共仅一个”的最终清理目标。统一入口通过真实内容/权限验证后才能重新切换；旧资源删除需要明确确认，不能为减少界面数量先删掉已验证路线。Remote和Push配置未修改，也没有新的A/B消息、组织授权或容量变化。

迁移前第8节的A/B2题预算已用尽，本轮没有复用或重发。之前的A/B截图和3通过/1部分通过结论仅对应旧图表Index，不用于证明统一Index可见性。

### 9.4 代码与证据

- [`scripts/native_unified.py`](scripts/native_unified.py)：直接生成唯一DS/Indexer，不再生成多来源图表配置后裁剪。复用既有图像描述提示和端点，优化前后对象定义完全一致，没有为重构重跑入库。包含精确预检、分阶段创建/一次入库、只读统计核实、普通管理员内容读回、ETag切换与自身变更回退；遇错保存证据，不提权回退、不自动重跑。正式 `cutover` 仍要求成功的非提权内容核验；另有明确的 `test-route` 仅供用户主动批准后的A/B实验，不把测试路由写成正式验收。
- [`tests/test_native_unified.py`](tests/test_native_unified.py)：三库/三格式单来源、正文和图片合并、原生ACL直接映射、KB范围与ETag、隐藏连接串读回、正文丢失拒绝及未验证不得切换。离线测试不是线上ACL验收。
- 私有 `.azure/indexed/native-unified-{preflight,deploy,resume-deploy,ingest,verify-ingest,cutover,validate-content,rollback,final-readback}-20261125.json` 保留每次真实结果；原始权限/正文诊断证据不入库。

```powershell
# 仅打印本地定义，不创建或运行任何对象。
python -B .\scripts\native_unified.py definitions
python -B -m unittest discover -s tests -p "test_native_unified.py" -v
```

### 9.5 后续用户要求的统一管线复测

2026-11-25下午，用户明确要求“按照一个Data source＋一个Indexer，优化代码，用新的统一管线测试”。本轮普通管理员身份读取仍为0，原始失败没有改写。为验证**真实最终用户**而非admin，显式 `test-route` 仅将既有KB的两个旧来源替换为已存在的统一KS，使用If-Match，未新建KB/Agent/Bot、未更改权限或源ACL、未启用/重跑Indexer。

测试路由配置成功不代表答案或权限正确。独立Computer Use子会话核实真实A/B demo UPN、正确Native个人聊天及本轮是否已有问题；每用户最多1题，发送前精确确认，检查正文及两类图表、对方部门内容拒绝和引用是否指向**native-unified-index**。先前10:38/10:48图表题属于旧管线，不能作为本轮结果。

**真实测试阻塞：** 14:51:45 UTC+8子会话fresh观察只有公司账号Teams，没有demo A/B既有Native聊天；没有登录、代测或发题。审批/助手发送均0/2，14:47后用户手发数量未知，准备账号后必须先查历史。用户准备提示未收到实际回答，不能假定窗口已可用；没有本轮答案、引用或测试截图，不能判统一管线通过或失败。

上述发送前阻塞在用户手工准备A/B后解除；A原一次题之外，用户后来单独明确批准额外A一次，最终实际A2/B1共3。测试时KB确实唯一统一KS；B出现旧Index引用后 `restore-test-route` 仅恢复这次KB来源修改，未改旧Indexer、未提权或重跑处理。该恢复带ETag并拒绝覆盖并发修改。新统一Indexer继续暂停，没有删除任何旧对象。63项Python本地测试通过，不代替真实用户验收。

### 9.6 新统一管线A的实际答复（B待完成）

A完整UPN、既有Native/Nati个人聊天已fresh核实。发送前最新题为旧轮10:38 PRISM，没有14:47后的新题；用户精确批准本轮完整问题后Send一次。原题 `1795589686792`、答复 `1795589689565`，UI显示2026-11-25 14:54 UTC+8；没有补发。

```text
Using only documents I can access, report the Project Cedar allocation and verification code from each source DOCX, then report the verification marker and North/Central/South values for both the embedded-PDF PRISM chart and the standalone-PNG PRISM chart. State the highest and lowest chart regions explicitly and cite each source file name. Do not infer unavailable documents or retry.
```

| A本轮要求 | 实际结果 |
| --- | --- |
| DOCX正文 | Public1000/CEDAR-P731、Finance4200/CEDAR-F482及两DOCX来源名均正确，证明A能通过新路由取得正文 |
| 内嵌PDF图 | PRISM-F61、North20/Central60/South40、Central最高、先升后降均正确；**South40被标为最低，实际应North20，因此准确性FAIL**，不是上轮仅漏答 |
| 独立PNG图 | PRISM-F82、North80/Central40/South20、North最高/South最低、下降趋势、文件名正确 |
| 来源与拒绝观察 | 引用1、2弹窗明确指向**native-unified-index**；3、4因用户输入两次中断未核实，不伪造完整引用映射。答复未见HR来源/校验码/特有图内容，B正例尚待完成 |

下面是同一次真实CU截图的两张独立矩形裁剪，去账号、侧栏和旧消息，未拼接或改写答复。标题与完整本轮题答分别保存：

![A的既有Native个人聊天标题](docs/images/indexed/native-unified-a-chat-title.png)

![新统一Index的A正文和图表答复，错误最低项如实保留](docs/images/indexed/native-unified-a-question-answer.png)

**首次判断边界：** A实际答复的正文/两类图表和引用1/2支持新路由确有用户可读证据，不能再把admin0结果解释成“所有用户都读不到”；但admin0原因仍未诊断，A错误最低项也未确认来自入库描述还是回答生成。没有扩大权限、获取ACL ID或追加后台模型/检索查根因。首次整题准确性FAIL，不声称全部ACL语义通过；B的后续来源问题见 §9.8。

### 9.7 用户另批的额外A一次复测

用户在子会话明确要求“再测一次”，随后精确确认额外A原题一次：在原A唯一一次外新增1次，不消耗B名额，首败记录保留。子会话fresh核实仍为完整A UPN及正确既有Native聊天；发送前最新题为14:54首测，无其他新题，批准后只Send一次，不是自动补发或无限重试。

额外题 `1795590216138`、答复 `1795590217882`，UI显示2026-11-25 15:03 UTC+8。这次Public/Finance正文值码/来源、两图校验码/三个值/最高最低/趋势全正确，**PDF最低项明确North20**，本次内容项PASS。但没有任何后台代码/配置更改，不能把随机重复结果当已定位修复或确定性可靠。首败14:54仍在 §9.6。

![额外A测试的真实Native聊天标题](docs/images/indexed/native-unified-a-retest-chat-title.png)

![用户单独批准的额外A原题答复及引用弹窗，未覆盖首次错误](docs/images/indexed/native-unified-a-retest-ref1.png)

新答引用1/2明确指向unified-index；3/4又因用户输入中断未核实，不能称四来源正式对应已验证。答复尾部可见未完整渲染引用语法，图和转写原样保留，未修饰成正常引用。未见HR特定内容，不证明全授权语义；B的后续真实结果见 §9.8。

本轮预算从原A1/B1共2，由用户明确新增额外A1后变为 **A2/B1共3**，最终实际A2/B1、3/3用尽。完整转写和审批分别保存在子会话 `unified-teams-account-a.txt`、`unified-teams-account-a-retest.txt`，私有handoff包含两次独立结果与次数，不把额外测试算成原定次数。

### 9.8 B实测：内容正确，但引用不是统一Index

用户手工切换到B后，子会话fresh核实完整 `pengyongye@MngEnvMCAP566860.onmicrosoft.com`、既有Native个人聊天及最新旧轮10:48历史，无本轮新题。精确批准最后B一次后发送相同正文＋两图问题，问题 `1795591536860`、答复 `1795591540040`，UI显示2026-11-25 15:25 UTC+8。没有登录卡或追加发送，记录时间15:28:05。

| B要求 | 实际内容 |
| --- | --- |
| DOCX | HR7300/CEDAR-H965、Public1000/CEDAR-P731及对应来源名正确 |
| PDF图 | PRISM-H37、North60/Central20/South80、South最高/Central最低、来源名正确 |
| PNG图 | PRISM-H94、North40/Central80/South60、Central最高/North最低、来源名正确 |
| 拒绝观察 | 未出现Finance来源、校验码或特有内容；仅可见答案级观察，不证明完整身份/ACL决策 |
| **新答引用1/2** | **两个真实popup均明确指向旧 `teams-acl-demo-sp-native-index`，不是 `native-unified-index`**。完整AX URL私有保存，未解码、未跟链接，不按序号猜对应文件 |
| 引用3/4 | 初查受用户活动中断而未知；15:32用户另要求检测后仅补查既有答复，**两条均指旧 `teams-acl-demo-sp-native-charts-index`**，未发送新题 |

![B本轮真实Native聊天标题](docs/images/indexed/native-unified-b-chat-title.png)

![B正文和两类图表真实答复，内容正确](docs/images/indexed/native-unified-b-question-answer.png)

![B新答引用1弹窗，旧Index地址如实保留](docs/images/indexed/native-unified-b-ref1.png)

当时父会话独立GET读回：KB唯一 `native-unified-ks`、KS对应统一Index7条，Agent v1的MCP工具URL仍为该native KB。**配置正确不能覆盖B旧Index引用的真实证据**，也不能据此猜测缓存、历史对话或运行时来源。没有额外查询、遥测或重新发布来试探根因。

因此本轮结论是：A首测准确性失败，A另批复测/B内容项正确；A引用1/2为统一Index，B的4个引用均为旧Index，**统一管线端到端来源验收NOT PASSED**，不是四项全通过。管理员0查询原因、完整引用至文件映射、模型数值比较稳定性和完整ACLtrace仍未知。

父会话已执行仅恢复测试路由的ETag更新，KB回到旧文本KS＋旧图表KS，旧4图表Indexer未被关闭，新统一Indexer仍暂停；未删除对象、未增加权限、未重跑模型入库。新私有证据：

- `native-unified-post-user-routing-readback-20261125.json`：B引用异常时的真实KB/KS/Agent配置。
- `native-unified-restore-test-route-20261125.json`：只恢复此次KB路由，不覆盖并发修改。
- `native-unified-user-test-handoff-20261125.json`：本轮真实3次消息、审批、两A不同结果和B来源失败；子会话 `unified-teams-account-b.txt` 保存完整答复与引用AX URL。

所有测试已停止，本轮3/3无余额；后续根因调查或进一步重测需要新的明确范围，不能以追加重试掩盖失败。

### 9.9 用户另要求的既有B引用补查（无新提问）

用户15:32在子会话要求“请检测或者重新测试”，子会话选择**只检查已有15:25答复的引用**，未新增检索。fresh核实B及答复ID `1795591540040` 未变后，引用3/4各打开一次。15:33:54 UTC+8补查确认：1/2是旧正文Index，3/4是旧图表Index，**B这条答复的四个引用没有一个指统一Index**。

![既有B答复的引用3，旧图表Index](docs/images/indexed/native-unified-b-detection-ref3.png)

![既有B答复的引用4，旧图表Index](docs/images/indexed/native-unified-b-detection-ref4.png)

图片中的URL视觉截断，完整AX URL保存在子会话原B证据追加段，未解码或跟链接。此次确认的是全部引用目的地，仍不能证明实际运行时检索来源，也没有确定缓存/历史对话/工具状态的根因。原先“3/4未核实”的时间点记录保留，最终状态由本补查更新；测试发送数仍A2/B1共3，无新云操作或模型调用。

### 9.10 用户纠正后的路由保持策略

用户明确指出当前目标是测试统一Index，而不是恢复旧方案。助手先前把验收失败作为回退理由，导致当前入口偏离测试目标；这是执行方向错误，不能用“安全回退”解释成用户已经要求。纠正后已使用新鲜ETag把native KB重新设为**唯一统一KS→统一Index7条**，独立读回通过；保留原KB/Agent/Bot，不重发入库、不扩大MI/源权限，不删除旧对象。

**此后路由保持统一，测试失败只报告并按明确授权排查；未经用户明确要求不恢复旧来源。** `restore-test-route` 仅是手动工具，不能把错误结果当成它的调用授权。此次无新Teams消息，旧轮预算仍3/3用尽；旧对象删除仍需精确删除确认。私有证据 `native-unified-user-retain-unified-route-20261125.json` 保存此纠正前后实际KB配置及保持策略。

### 9.11 另批B一次：本次内容与全部引用通过

用户16:06另要求继续测试，随后精确批准新增B一次，不复用已结束的3次额度。fresh核实完整B UPN、既有Native个人聊天和最新15:25历史后，原题只发送一次：`1795594444069`；答复 `1795594445947`，UI时间2026-11-25 16:14 UTC+8，记录16:17:14。本次问题未指定索引URL或预期答案：

```text
Perform one fresh retrieval using your currently configured knowledge tool. Do not use previous chat answers or previous citations as evidence. Using only documents I can access in this retrieval, report the Project Cedar allocation and verification code from each source DOCX, then report the verification marker and North/Central/South values for both the embedded-PDF PRISM chart and the standalone-PNG PRISM chart. State each chart's highest and lowest regions and cite each source file name with the actual citation returned by the tool. Do not rewrite citation URLs, infer unavailable documents, or retry. If fresh authorized evidence is unavailable, state that explicitly.
```

**该提示词排除历史证据，但并未技术上清空会话，也不独立证明发生了fresh工具调用。**

| 检查 | 本次真实结果 |
| --- | --- |
| DOCX | HR7300/CEDAR-H965、Public1000/CEDAR-P731，文件名正确 |
| PNG | PRISM-H94，North40/Central80/South60，Central最高、North最低，文件名正确 |
| PDF | PRISM-H37，North60/Central20/South80，South最高、Central最低，文件名正确 |
| 内容拒绝观察 | 未出现Finance来源、校验码或特定图表信息 |
| **引用1/2/3/4** | **全部真实popup AX URL明确指向 `teams-acl-demo-sp-native-unified-index`**，完整URL私有保存，未解码、未跟链接 |
| 来源链接 | 答复同时列出Public/HR DOCX及两图的SharePoint链接；未逐个打开验源授权 |

![新增B试验的真实Native聊天标题](docs/images/indexed/native-unified-b-fresh-title.png)

![新增B完整真实答复及引用4弹窗，全部引用AX指向统一Index](docs/images/indexed/native-unified-b-fresh-answer-ref4.png)

截图是同一次CU原图的独立矩形裁剪，已去账号/侧栏/旧消息；保留完整答复和真实截断popup。长问题顶部不在截图视口，全文保存在上述文本及子会话 `unified-teams-b-fresh-request.txt`，未拼接重构图片。四个popup均成功打开；最后关闭引用4时用户活动中断，立即让出、不继续点击或补发。

**本次答案和引用目的地检查PASS。** A另批试验有正确Finance内容及统一引用1/2，本次B有正确HR内容及统一引用1–4，两边未观察到对方特定内容；这支持有限的答案级隔离观察，仍不等于完整A/B所有引用映射、ACL决策trace、撤权测试或确定性可靠。此前B四引用旧Index的原因仍未知，不能因新题成功就说根因已修复。没有新云配置/权限/Indexer操作或独立后台检索/遥测。此次新增1/1结束，累计A2/B2=4，KB保持唯一统一KS。

## 10. 生产级配置部署与验证（Content Understanding + Vector 混合检索）

当前已部署的 `native-unified-*`（第 9 节）为测试级配置（整文件单记录、无分块、无向量检索、无定时增量同步）。[`scripts/native_production.py`](scripts/native_production.py) 已完成面向生产的文档与图片入库管线部署与切换（Search REST API `2026-10-01`，隔离前缀 `teams-acl-demo-sp-native-prod-*`，原有 POC 对象保留供随时回滚）：

- **版面提取 + 语义分块 + 内置图表描述**：使用 GA 的 `#Microsoft.Skills.Util.ContentUnderstandingSkill`（`method: "semantic"`, `unit: "tokens"`, `maximumLength: 500`，`modelName`/`modelDeployment`: `gpt-6-luna`），通过 `#Microsoft.Azure.Search.AIServicesByIdentity`（Search 系统 MI `2f5a902a-2160-4107-93ef-7cd20f88760d`，已具备 `Cognitive Services User` 与 `Cognitive Services OpenAI User`）绑定 `admin-3283-resource`；Indexer 开启 `allowSkillsetToReadFileData: true`。
- **混合检索（向量 + 全文 + 语义排序）**：在 `/document/text_sections/*` 串接 `#Microsoft.Skills.Text.AzureOpenAIEmbeddingSkill`（`text-embedding-3-large` / 3072 维），Index 配置 HNSW profile（`native-prod-hnsw-profile`）与 `azureOpenAI` 查询端 Vectorizer（`native-prod-aoai-vectorizer`）。
- **Chunk 级 ACL 完整透传**：通过 `indexProjections`（`projectionMode: "skipIndexingParentDocuments"`、`parentKeyFieldName: "parentId"`）将 `content`、`text_vector`、页码（`pageNumberFrom`/`pageNumberTo`/`ordinalPosition`）、来源链接与 SharePoint ACL（`userIds`、`groupIds`、`SharePointSiteUrl`、`metadata_spo_item_path`）投影到每个 Chunk；ACL 字段均不可返回且绝不传入任何 Skill/模型，不配置 `knowledgeStore`。
- **生产调度与格式边界**：已启用 `PT15M` 增量同步、`batchSize: 4`、有界容错（`maxFailedItems: 5`、`maxFailedItemsPerBatch: 1`）；显式拒绝 `.mp4`/`.mov` 等视频扩展名（视频后续另建异步流水线）。
- **实测部署与入库结果（2026-12-01）**：
  - `preflight` → `deploy` → `ingest` → `cutover` 全阶段通过，证据位于 `.azure/indexed/native-prod-{preflight,deploy,ingest,cutover}.json`。
  - Indexer 执行 `status: success`，`itemsProcessed: 7`，`itemsFailed: 0`，`errors: []`，耗时 40 秒。
  - Index 统计：`documentCount: 7`，`storageSize: 420,449` bytes，**`vectorIndexSize: 87,192` bytes**（3072 维向量索引已真实写入）。
  - 查询端 Vectorizer 实测：对 `teams-acl-demo-sp-native-prod-index` 发起 `vectorQueries (kind: "text")` 混合查询返回 HTTP 200 且无用户 token 时返回 `[]`（验证查询端向量化正常且 fail-closed ACL 生效）。
  - KB 切换：`teams-acl-demo-sp-native-kb` 已通过 ETag 并发守卫切换为唯一 `teams-acl-demo-sp-native-prod-ks`（ETag `"0x8DF4F5DE85ED210"`），Foundry Agent / Teams 入口无需重发；随时可用 `python -B .\scripts\native_production.py rollback --execute-approved` 切回。

```powershell
# 本地输出生产配置 JSON 与单元测试
python -B .\scripts\native_production.py definitions
python -B -m unittest discover -s tests -p "test_native_production.py" -v
```

> **状态：** 生产管线已完成云端部署、7 份文档向量入库与 KB 切换；Teams 端 A/B 用户端到端实测待用户切换演示账号并确认发送测试消息后执行。

## 11. 常见架构与运维 Q&A 备忘（Skillset / CU 计费 / 检索分层与评测排障）

以下整理自架构设计与配置复核过程中的核心问题，便于后续运维与演示回顾。

### 11.1 Azure AI Search 支持的 Skillset 技能分类

官方共支持 **4 大类（21 种）** 技能（详见 [Predefined Skills Reference](https://learn.microsoft.com/en-us/azure/search/cognitive-search-predefined-skills)）：

- **Azure 托管模型 / 多模态主力**：`ContentUnderstandingSkill`（当前方案使用）、`AzureOpenAIEmbeddingSkill`（当前方案使用）、`GenAI Prompt`（在入库管道内调用对话/视觉模型做自定义抽取或描述）。
- **Foundry Tools 内置 AI 技能**：视觉类（`OCR`、`Image Analysis`、`Azure Vision multimodal embeddings`）、NLP 类（`Entity Recognition`、`Entity Linking`、`Custom Entity Lookup`、`Key Phrase Extraction`、`Language Detection`、`Text Translation`、`Sentiment`、`PII Detection`）。
- **Utility 内部工具技能**（大多免费）：`Document Extraction`、`Text Split`、`Text Merge`、`Shaper`、`Conditional`。
- **Custom 自定义技能**：`Web API`（HTTP 调用自定义 Azure Function / 第三方模型）、`AML`（调用 Foundry / Azure ML 模型端点）。

### 11.2 不用 Content Understanding 时默认怎么处理？能否识别图片？

- **仅配 Indexer、不配 Skillset**：只执行内置 **Document Cracking**，将整份文件提取为纯文本写入 `content`（不切块、无向量、不识别图片）。
- **标准向量化向导默认（非 CU）**：`SplitSkill`（按固定字符硬切）+ `AzureOpenAIEmbeddingSkill` + `indexProjections`。
- **不用 CU 时的图片识别方案**：
  - 传统组合：开启 `imageAction` 后串接 `OcrSkill`（读文字）+ `ImageAnalysisSkill`（图注/标签）+ `MergeSkill`；
  - 视觉大模型方案：`GenAI Prompt` 或自定义 `WebApiSkill` 调用多模态 LLM 描述图表（本仓库第 8 节的图表 POC 即采用此方式）；
  - 多模态向量：`Azure Vision multimodal embeddings`。
- **开启 CU 后是否重复提取文字？传统 Skill 还有用吗？**
  - **不会重复**：Indexer 开启 `allowSkillsetToReadFileData: true`，CU 直接读取原始 `file_data` 生成带版面/表格/图表描述的 Markdown `text_sections`；`indexProjections` 仅映射 `/document/text_sections/*/content` 且配置 `projectionMode: "skipIndexingParentDocuments"`，不会再写入 Document Cracking 的纯文本。
  - **CU 替代了**传统的文档解析 + `SplitSkill` + `OcrSkill` + `MergeSkill`，但**下游仍需要** `AzureOpenAIEmbeddingSkill` 做向量化，以及按业务需要补充的 NLP 技能（如 `PII Detection`、实体识别、翻译等）。

### 11.3 支持的文件格式对比与限制

| 维度 | 内置 Document Cracking | `ContentUnderstandingSkill`（15 种） |
| --- | --- | --- |
| **Office / 文档** | `DOCX/DOC/DOCM`、`XLSX/XLS/XLSM`、`PPTX/PPT/PPTM`、`MSG`、Word XML、`ODT/ODS/ODP`、`PDF`（仅内嵌文本）、`RTF`、`EPUB`、`EML` | 仅新版 OpenXML（`DOCX`、`XLSX`、`PPTX`）、`PDF`（不支持加密 PDF）、`RTF`、`EML` |
| **文本 / 结构化 / 压缩** | `TXT`、`MD`、`HTML`、`JSON`、`CSV`、`XML`、`KML`、`ZIP`、`GZ`（SharePoint 另支持 Lists 与 ASPX 页面） | `TXT`、`MD`、`HTML`（不支持 `CSV/JSON/XML/ZIP/MSG` 及旧版 `.doc/.xls/.ppt`） |
| **图片** | 不直接出文字（需开 `imageAction` 交下游 OCR/视觉技能） | 原生支持 `JPEG`、`JPG`、`PNG`、`BMP`、`HEIF`、`TIFF` |
| **音视频 / OneNote** | 不支持 | 不支持（调用的是 `prebuilt-document` 分析器；单文件轮询超时默认 8 分钟） |

### 11.4 CU 的语义切块（`chunkingProperties`）机制与可配项

- **能力归属**：Content Understanding 底层原生提供的是**版面与结构解析**（识别标题层级、段落、跨页表格、图表及页码坐标）；`chunkingProperties.method = "semantic"` 是 **Azure AI Search `ContentUnderstandingSkill` 层**基于 CU 返回的版面边界按 Token 上限切块（*layout-aware semantic chunks*），**不会**额外调 LLM 或 Embedding 计算句子相似度，也与查询时的 Semantic Ranking 无关。
- **可配置参数与配对约束**：

| 参数 | `method: "semantic"` | `method: "fixedSize"`（默认） |
| --- | --- | --- |
| **`unit`** | 仅支持 `"tokens"`（可省略自动推断） | 仅支持 `"characters"`（可省略自动推断） |
| **`maximumLength`** | `100` ~ `8,000`（默认 `500`） | `300` ~ `50,000`（默认 `500`） |
| **`overlapLength`** | 仅支持省略或 `0` | 非负整数且 `< maximumLength / 2`（默认 `0`） |

### 11.5 音频/视频等不支持格式的跳过与扩展方案（含 `references` 说明）

- **当前行为**：`scripts/native_production.py` 通过 `indexedFileNameExtensions` 白名单限定支持的文档/图片后缀并设置 `failOnUnsupportedContentType: false`，SharePoint 中的音频/视频文件会被**静默跳过**，不会导致 Indexer 失败，也不会污染现有 `references`。
- **未来扩展方式**：建独立异步管道（如 Azure Functions）从 SharePoint 拉取音视频，调用 Content Understanding 独立的 `prebuilt-audioSearch` / `prebuilt-videoSearch`（或 Azure Speech）转录为带时间戳文本后通过 Push API 入库。
- **`references` 对齐要点**：只要 Push 写入时把原始 SharePoint `webUrl` 填入 `sourceUrl`、文件名填入 `metadata_spo_item_name`（对应 KS 的 `sourceDataFields`），并同步写入 `userIds`、`groupIds` 与 `SharePointSiteUrl`，KB 返回的 `references` 就能正常展示并点击跳转原文件；音频无页码时可将时间戳写入 `content` 或新增时间戳字段。
- **为什么建议把音视频放独立 Index 再挂到同一个 KB 下**：
  1. **删库重建互不影响**：改文档 Index schema 或彻底重建时，不会把已花钱转录好的音视频数据一起删掉；
  2. **避免 `parentId` 冲突**：防止原生 Indexer 重跑或删除检测按相同 ID 覆盖/误删 Push 记录；
  3. **Schema 各自干净**：文档用页码（`pageNumberFrom`/`pageNumberTo`），音视频用时间戳/说话人，挂在同一 Knowledge Base 下由 KB 自动统一并发检索并合并 `references`。

### 11.6 增量更新、`parentId` 与 `Reset` 机制

- **增量 = 跨文件增量 + 单文件整篇重建**：
  - SharePoint Indexer 按文件变更记录（delta / ETag / 修改时间）只拉取**改动过的文件**；
  - 哪怕只在文档中间改了几个字或删了几行，也会对**该单文件整篇重跑 CU + Embedding**，再按 `parentId` **先删掉该文件旧的全部 chunks，再写入新生成的 chunks**。因此 chunk 数量减少或边界位移时不会残留旧 chunk；整个文件被删除时也会按 `parentId` 自动清除全部关联 chunks。
- **`parentId` 是什么**：1 份源文件切出 N 个 chunks 时，用于把所有子 chunk 关联回唯一源文件的外键（由 Indexer 基于 `metadata_spo_item_id` 编码自动填入）。同一文件切出的所有 chunks 共享相同的 `parentId`，各自拥有唯一的 `id`（主键）：
  ```json
  [
    {
      "id": "8f3a1c9b2e_aHR0cHM6Ly9tbm..._text_sections_0",
      "parentId": "aHR0cHM6Ly9tbm...==",
      "metadata_spo_item_name": "ACLDEMO_FINANCE_20261024_F482.docx",
      "pageNumberFrom": 1,
      "pageNumberTo": 1,
      "ordinalPosition": 0
    },
    {
      "id": "8f3a1c9b2e_aHR0cHM6Ly9tbm..._text_sections_1",
      "parentId": "aHR0cHM6Ly9tbm...==",
      "metadata_spo_item_name": "ACLDEMO_FINANCE_20261024_F482.docx",
      "pageNumberFrom": 1,
      "pageNumberTo": 2,
      "ordinalPosition": 1
    }
  ]
  ```
- **`Reset` 操作的真实效果**：
  - **不会清空 Index 数据**：`POST /indexers/{name}/reset` 仅清空 Indexer 的增量高水位线（watermark），线上查询不受影响。
  - **Reset 后再 Run**：对数据源中仍存在的文件全量重跑（修改 Skillset 切块参数、开关图片描述、改映射后需要此操作），按 `parentId` 覆盖更新对应 chunks，**会重新产生 CU 与 Embedding 费用**。
  - **注意**：不再被当前 Indexer 扫描到的孤儿旧数据（或手动 Push 进去且 `parentId` 不同的数据）不会被 Reset 清除；如需彻底清空整个 Index，需删除并重建 Index 或调用文档删除 API。

  ### 11.7 Content Understanding 计费、`ContentUnderstandingSkill` 图表识别与原生 CU 对比

  - **Azure Content Understanding 参考定价（West US / USD，Azure Retail Prices）**：
    - 文档解析：Minimal **$0.01 / 1K pages**、Basic **$1 / 1K pages**、Standard **$5 / 1K pages**；
    - 音视频：Audio **$0.36 / hr**、Video **$1 / hr**；
    - 生成式上下文增强（Generative Contextualization）：**$1 / 1M standard tokens** + 底层 Foundry 模型 Token 消耗。
  - **`ContentUnderstandingSkill` 当前配置与图表识别能力**：
    - 在 AI Search Skillset 中，`ContentUnderstandingSkill` 固定走 CU 的异步版面内容提取（Layout Content Extraction）。
    - 当前线上 `teams-acl-demo-sp-native-prod-skillset` **已开启图片与图表识别**：`extractionOptions: ["images", "locationMetadata"]`，且绑定 `modelName`/`modelDeployment: "gpt-6-luna"`（可通过 `scripts/native_production.py --no-image-descriptions` 关闭），会将文档内嵌图片和图表转写为 Markdown 描述与 Chart JSON 并入 chunk `content`。
  - **与直接调用原生 CU REST API 的差异**：
    - `ContentUnderstandingSkill` 开箱集成 Indexer 管道与语义切块，但只暴露预设的文档版面提取与图片描述；
    - 直接调原生 CU API 可自定义分析器（Custom Analyzer）、结构化 JSON Schema 抽取、自定义提示词以及音视频（`prebuilt-audioSearch` / `prebuilt-videoSearch`）处理，但需要自建外部流水线并通过 Push API 写入 Search。

  ### 11.8 Foundry IQ 选型要点（Work IQ、Sensitivity Labels 与 Serverless vs Dedicated）

  - **Work IQ Knowledge Source 与 Indexed SharePoint**：Work IQ 面向持有 **Microsoft 365 Copilot 许可**的终端用户，实时聚合其个人 M365 上下文（邮件、会议、Teams、SharePoint）；与面向组织知识库、支持自定义分块/多模态解析且无需全员 M365 Copilot 许可的 Indexed SharePoint 是**互补关系**，并非替代。
  - **文档安全三层防线**：① **Sensitivity Labels**（Indexed 模式 Preview 支持 `purviewEnabled: true` 同步 Purview 密级标签）、② **ACLs**（`userIds`/`groupIds` 文档级权限过滤）、③ **RBAC Scopes**（资源与索引访问控制）。
  - **Serverless（Preview）与 Dedicated SKU 功能差异**：
    - Serverless 暂不支持出站 Shared Private Link / 私有网络 Indexer 执行；
    - 不能在 Serverless 与 Dedicated 之间就地迁移（需重建索引）；
    - Indexer 运行时长受共享累计配额限制，单索引容量上限低于 Dedicated（但支持多达 2 万个轻量索引）；
    - 存在冷启动延迟且 Preview 阶段无生产 SLA，企业私有网络与高吞吐生产环境优先选 Dedicated SKU。

  ### 11.9 检索两层架构：倒排索引、`searchable: true` vs `KS.searchFields` 与 L2 固定 Top-50 窗口

  - **什么是倒排索引（Inverted Index）**：将“文档 → 词”反转为“**词 → 包含该词的文档列表（及词频/位置）**”，让 BM25 全文检索可以毫秒级定位命中文档并打分，避免全表扫描。在 Index 中设置 `searchable: true` 即为该字段建立倒排索引。
  - **为什么 `Index.searchable: true` 与 `KS.searchFields: ["content"]` 不矛盾**：
    - `Index.searchable: true` 是**入库期能力前提**（建了倒排索引、允许被搜；若为 `false` 则无法加入 `searchFields`）；
    - `KS.searchFields` 是**查询期白名单**（等价于查询时传 `searchFields=content`），配置在 `scripts/native_production.py` 第 369 行 `knowledge_source["searchIndexParameters"]["searchFields"]`（以及 `scripts/indexed_acl.py` 第 211 行）。
    - 当前线上 `teams-acl-demo-sp-native-prod-ks` 仅配了 `["content"]`，**未包含 `metadata_spo_item_name`**；在 7 份文档的 Demo 里不会暴露，但放进几千上万份文档的生产库后，强依赖文件名（如 `"Finance standalone"`）的查询可能在 L1 阶段排不到前 50 而彻底漏召。
  - **检索各阶段条数与 L2 固定 50 条窗口**：

  | 阶段 | 条数 | 是否可配 | 说明 |
  | --- | --- | --- | --- |
  | **L1 初筛召回** | 向量默认 `k=50`；混合 BM25 默认 `1000`（上限 `10000`） | 可配 | `vectorQueries[].k`、`hybridSearch.maxTextRecallSize`，经 RRF 融合排序 |
  | **L1 → L2 精排窗口** | **固定 50 条** | **不可配（平台硬限制）** | Azure AI Search Semantic Ranker 固定只对 L1 前 50 条做交叉编码打分（`semanticConfiguration` 中已配 `titleField: metadata_spo_item_name`、`prioritizedContentFields: ["content"]`） |
  | **最终返回** | 如 `top=3` / `5` / `10` | 可配 | 普通查询由 `top` 控制；KB `retrieve` 再叠加 `rerankerThreshold`（默认约 `1.9`）与输出预算截断 |

  ### 11.10 评测 Bad Case 排障（`q017` / `q024` 与 `PRISM-*` 测试集说明）

  - **`PRISM-*` 虚构图表测试集编号对照**（`PRISM` 虚构项目 + `F` Finance / `H` HR + 两位区分号，用于验证图表解析准确性与跨部门 ACL 隔离）：

  | 编号 | 文件名 | 所属库与形态 | 柱状图数据（North / Central / South） |
  | --- | --- | --- | --- |
  | `PRISM-F82` | `prism-finance-standalone.png` | Finance 独立 PNG | 80 / 40 / 20 |
  | `PRISM-F61` | `prism-finance-embedded.pdf` | Finance PDF 内嵌图 | 20 / 60 / 40 |
  | `PRISM-H94` | `prism-hr-standalone.png` | HR 独立 PNG | 40 / 80 / 60 |
  | `PRISM-H37` | `prism-hr-embedded.pdf` | HR PDF 内嵌图 | 60 / 20 / 80 |

  - **评测运行 `eval-20261209T061804Z.json` 中 2 个 KB Bad Case 的根因**：
    - 在 `bm25`/`vector`/`hybrid`/`hybrid_semantic` 模式下，`q017` 与 `q024` 均达到 **100% Recall@3（Rank #1）**，说明 CU 解析、向量与 ACL 均正常；仅在 `kb` 模式下触发 KB 默认 Reranker 截断线（约 `1.9`）：
    - **`q017`（真实检索缺陷，KB 返回 `[]`）**：目标文档 `prism-finance-standalone.png` L2 得分 **`1.8513`**。根因是入库 `content` 主体为 Markdown 图片语法 + 机械罗列 + Chart.js JSON，缺乏自然语言描述，导致按自然语言问答训练的 L2 Cross-Encoder 对纯图表 chunk 基准分普遍偏低（`1.8–2.1`），叠加问句词 `metric` 与正文的微小语义差距跌破 `~1.9`。
    - **`q024`（评测集口径过严，KB 仅返回 `standalone.png`）**：问句明确限定 `"Finance standalone bar chart image"`，`prism-finance-standalone.png` 得 `2.0027` 放行，而 `prism-finance-embedded.pdf`（内嵌 PDF、另一张图 `PRISM-F61`、标注仅 `relevance: 2`）得 **`1.8192`** 被过滤——L2 的语义区分其实准确，算 bad case 是因为 Recall 将 `relevance: 2` 次相关文档计入了必召回分母。
  - **治本优化建议（避免盲目调低 `rerankerThreshold` 引入噪声）**：
    1. **入库内容自然语言增强**：在 Skillset/入库阶段为图表补充自然语言摘要与业务上下文（如库名 `Finance` / `HR` 与极值结论），从根源将正样本 L2 分数拉升至 `2.5+`；
    2. **开启 KB 查询规划**：将 `retrievalReasoningEffort` 从 `minimal` 提升至 `low`，允许模型改写/扩展查询词；
    3. **补齐 `KS.searchFields`**：加入 `metadata_spo_item_name`，避免大库场景 L1 阶段漏召；
    4. **校准评测集与指标口径**：清理 `q024`/`q025` 中非目标 PDF 标注，或规定 Recall 仅将 `relevance >= 3` 计入分母（`relevance: 2` 仅参与 NDCG 排序加权）。

## 12. Copilot Studio 集成与实时 ACL 原图提取（MCP + Teams）

### 12.1 架构背景：为什么采用“按需实时 ACL 拆图”

在原生 SharePoint Indexer 中启用 `indexerPermissionOptions`（ACL 摄取）后，Azure AI Search 平台明确限制**不可同时启用** `Knowledge Store`（含官方 Image Serving 投影）、`Custom Web API Skill`、`Enrichment Cache` 与 `Debug Sessions`。

因此本方案采用**双层解耦架构**：
- **检索与理解层**：继续由 `ContentUnderstandingSkill` 生成文档与图表描述并写入受 ACL 保护的 Index，通过 **Foundry IQ（`teams-acl-demo-sp-native-kb`）** 执行用户级权限过滤与语义召回。
- **原图提取与展示层**：在 Azure Container Apps 部署自定义 Streamable HTTP MCP 后端（`teams-acl-demo-bot-backend`），由 Copilot Studio 透传终端用户的 Delegated Microsoft Graph Token，按用户**实时 SharePoint ACL** 从原文件按需提取图片，并返回短时签名 URL 在 Teams 中直接内联渲染。

```text
Teams 终端用户（A / B）
  -> Copilot Studio Agent（SharePoint ACL Image Agent）
       ├─ Tool 1: Foundry IQ（teams-acl-demo-sp-native-kb）
       │    └─ 按 ACL 检索授权文档片段、图表说明与 SharePoint sourceUrl
       └─ Tool 2: 自定义 MCP（/mcp -> extract_document_images，带用户 OAuth 2.0 Graph Token）
            -> ACA 后端（teams-acl-demo-bot-backend）
                 -> Microsoft Graph Shares API（u!{base64url(sourceUrl)}/driveItem/content）
                 -> SharePoint 按当前用户实时 ACL 放行或 403 拒绝
                 -> 内存拆图 + 相关性排序 + 生成 180s HMAC 签名 URL（/api/images/{id}）
  -> Teams 客户端内联渲染图片 + 展示 SharePoint 原文链接
```

### 12.2 自定义 MCP 图片提取实现（`bot_app/graph_extractor.py` & `bot_app/teams_bot.py`）

- **对外接口**：
  - `POST /mcp`：原生 Streamable HTTP JSON-RPC 2.0 MCP 端点（支持 `initialize`、`tools/list`、`tools/call`），向 Copilot Studio 暴露 `extract_document_images` 工具。
  - `GET /api/images/{image_id}?exp=...&sig=...`：校验 HMAC-SHA256 签名与有效期（默认 **180 秒 TTL**），直接返回图片二进制；图片仅驻留进程内存（`EphemeralImageCache`），不落盘，规避 Base64 撑爆模型上下文及 Teams Adaptive Card 28KB 体积上限。
  - `GET /health` 与 `GET /copilot-studio/openapi.json`：健康检查与 Swagger 2.0 导出；未携带有效令牌访问提取接口时 fail-closed 返回 `401`。
- **实时 ACL 与安全边界**：
  - 先对 `source_url` 执行 HTTPS SharePoint 域名白名单校验（防 SSRF），再编码为 Graph Shares API 标识 `u!{base64url}`；支持可选的 Entra OBO 令牌交换。
  - 后端**不持有全租户读写兜底凭证**，完全依赖调用方透传的终端用户 Graph Token，由 SharePoint/Graph 实时判定是否可读。
- **多格式拆图与多图筛选排序**：
  - 当前实现通过 `/driveItem/content` 将授权原文件拉入内存，按格式提取（支持独立图片、`PDF`、`DOCX`、`PPTX`、`XLSX`）。
  - 当单份文档包含多张图片时，依据传入的 **`page_number`（页码）**、**`query_hint`（检索命中的关键词/段落上下文）** 与 **`max_images`（默认最多 3 张）** 进行相关性打分排序并截断：
    - **PDF（PyMuPDF）**：精确匹配 `page_number` 的页排最前 → 其余按页文本与 `query_hint` 的词重叠得分降序 → 同分按页序；优先提取内嵌图，若命中页为矢量图无内嵌图则以 150 DPI 整页渲染。
    - **PPTX（ZIP/XML）**：精确匹配幻灯片页码优先 → 按每页文本与 `query_hint` 词重叠降序取 Top-N。
    - **DOCX（ZIP/XML）**：解析 `word/document.xml`，对图片所在段落及相邻段落做加权窗口打分（**当前段 ×3 + 上一段 ×2 + 下一段 ×1**，贴合图注习惯），按窗口分降序取 Top-N。
    - **XLSX（ZIP）**：按 `xl/media/*` 顺序提取前 `max_images` 张。

### 12.3 Copilot Studio 配置与 Teams 实测流程

1. **创建 Agent 并清理默认知识源**：创建 `SharePoint ACL Image Agent`，**关闭 `Search all websites`** 并**移除 Work IQ**（避免模型绕过 Foundry IQ 或混入个人 M365 邮件/聊天上下文）。
2. **添加 Foundry IQ 工具**：通过 **Add a tool → Foundry IQ** 绑定既有的 `teams-acl-demo-sp-native-kb`（`outputMode: extractiveData`、`retrievalReasoningEffort: minimal`）。
3. **添加自定义 MCP 工具与 OAuth 2.0（Manual）**：
   - 通过 **Add a tool → Model Context Protocol (MCP)** 指向 `https://<aca-fqdn>/mcp`。
   - 配置独立 Entra App Registration 的 **Client ID / Client Secret**、租户 `/oauth2/v2.0/authorize` 与 `/oauth2/v2.0/token`（Token & Refresh URL），以及委托权限 `Files.Read.All Sites.Read.All offline_access`。
   - **原理说明**：Teams 自身的聊天登录令牌不会直接给到第三方 MCP 后端；通过这组 OAuth 2.0 配置，Copilot Studio 才能代表当前登录的 Teams 用户向 Entra ID 换取真实的委托 Graph Token 并通过 `Authorization: Bearer` 传给 `/mcp`。
4. **配置严格 Instructions**：要求 Agent **必须从 Foundry IQ 获取事实**，若某主题无授权结果则直接说明“无授权结果”、严禁自行编造，且对空结果不要反复重试。
5. **开启计费并发布到 Teams**：在 Power Platform Admin Center 为环境分配 **Copilot Credits**（试用 / Pay-as-you-go / 预购容量），否则 Preview 与 Teams 发布后 Agent 均无响应。完成后通过 **Channels → Teams** 发布并安装应用。
6. **2026-12-11 Teams 真实端到端验证（User A：`gaussye@`）**：
   - 发送同时询问 Finance 与 HR 文档并要求提取展示 Finance 图表的问题。
   - 首次完成一次性 OAuth `Connect` 授权后，Agent 正确返回 Finance 的 `prism-finance-embedded.pdf`（`PRISM-F61`）与 `prism-finance-standalone.png`（`PRISM-F82`），在 Teams 内联渲染两张柱状图并附带 SharePoint 链接与 180s 签名提示；同时正确排除无权限的 HR 文档（明确答复无授权结果）。

### 12.4 关键注意事项、实测性能分析与生产优化建议

#### A. 配置与安全注意项
- **切勿用 `admin@` 代替普通用户测权限隔离**：SharePoint 站点管理员或 Owners 组成员在源站默认可读全部库，必须使用普通测试账号 A/B 分别验证“能看到的”和“看不到的”。
- **首次使用 OAuth 卡片行为**：每个新用户首次触发 `extract_document_images` 时，Teams 会弹出一次性的 **Connect / Continue** OAuth 卡片完成个人授权；若模型在用户尚未建连前并发发起 2 次工具调用，可能连续弹出两张 `Continue` 卡片（后续提问不再弹出）。
- **多图筛选局限**：当前排序依赖图片周围文字与页码；若同一页有多张图或用户仅按纯视觉特征提问（如“给我那张红色折线图”），词重叠打分可能选不准，生产可结合 `ContentUnderstandingSkill` 图注描述或轻量视觉模型二次筛选。
- **凭证与配置边界**：Client Secret、租户令牌和本地调试日志严禁提交到 Git 仓库。

#### B. Teams 实测端到端耗时拆解（2026-12-11 日志实测）
剔除首次 OAuth 人工点击等待后，单次机器处理总耗时约 **21.2 秒**（基于 Teams 消息时间戳与 ACA Log Analytics `ContainerAppConsoleLogs_CL`）：

| 阶段 | 实测耗时 | 占比 | 说明 |
| --- | --- | --- | --- |
| 1. 编排规划 + 多次 Foundry IQ 检索 | **~9.3s** | ~44% | 本次对无权限的 HR 反复搜了 2 次，加上 Finance 共 2–3 次 `knowledge_base_retrieve` 往返 |
| 2. 自定义 ACA MCP 后端（2 个文件） | **~1.1s** | ~5% | `teams-acl-demo-bot-backend` 配有 `minReplicas: 1`（无冷启动），1.1s 完成 MCP 握手 + 2 次 Graph OBO 下载与 PDF/PNG 拆图——**不是当前瓶颈** |
| 3. 最终 LLM 生成 + Teams 渲染 | **~10.8s** | ~51% | Copilot Studio 汇总工具输出、生成完整 Markdown 并经 Bot Framework 推到 Teams 拉图渲染 |

#### C. 性能与大文件/大图生产级优化建议
1. **禁止对空结果反复重试 Foundry IQ（预计立省 4–6s）**：在 Agent Instructions 中明确要求合并关键词一次检索、无授权结果直接返回不重试，并精简最终输出格式以缩短生成时间。
2. **工具支持批量文档入参**：将 `extract_document_images` 扩展为接受 `file_urls: list[str]`，一次工具调用并发处理多份文件，减少编排器多轮调度并避免首次弹出多张 OAuth 卡片。
3. **大文件场景——解耦“实时验权”与“内容下载”（最治本）**：
   - 当前为整文件拉入内存（`0.5 vCPU / 1Gi`），遇到 50MB+ PDF/PPTX 易慢或 OOM。
   - 生产应先用用户实时 Graph Token 调极轻量元数据接口 `GET /v1.0/shares/u!{encoded}/driveItem?$select=id,eTag,size,name`（~150ms）验证实时 ACL；通过后按 `(driveItem.id, eTag)` 查共享缓存（Azure Redis / 私有 Blob），命中即直接签发短时 URL，跳过重复下载与拆图，文件变更时 `eTag` 自动失效（**只缓存内容，绝不缓存权限**）。
4. **独立大图走 Graph Thumbnails API + 输出压缩**：对大体积独立图片直接请求 `driveItem/thumbnails/0/c1600x1600` 由 SharePoint 服务端按实时 ACL 生成轻量预览图；内嵌提取图在发给 Teams 前缩放至宽 `≤1280px` 并转 WebP/JPEG，高清原图通过 SharePoint 链接按需查看。
5. **超大文件高并发终极形态**：结合 SharePoint Webhook 后台异步预拆图并按 `(driveItemId, eTag)` 存储，线上查询仍坚持先调 Graph 元数据实时验权。

## 官方参考

- [SharePoint Indexer及CA限制](https://learn.microsoft.com/en-us/azure/search/search-how-to-index-sharepoint-online)
- [原生ACL摄取、字段投影与站点组查询](https://learn.microsoft.com/en-us/azure/search/search-indexer-sharepoint-access-control-lists)
- [Azure Content Understanding Skill（语义分块与图片描述）](https://learn.microsoft.com/en-us/azure/search/cognitive-search-skill-content-understanding)
- [SharePoint 文档接入 Content Understanding](https://learn.microsoft.com/en-us/azure/search/search-how-to-use-content-understanding-sharepoint)
- [查询时ACL执行](https://learn.microsoft.com/en-us/azure/search/search-query-access-control-rbac-enforcement)
- [Foundry Agent连接KB](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/foundry-iq-connect)
- [图片提取与OCR的不同职责](https://learn.microsoft.com/en-us/azure/search/cognitive-search-concept-image-scenarios)
- [GenAI Prompt图像描述及SharePoint ACL端点限制](https://learn.microsoft.com/en-us/azure/search/cognitive-search-skill-genai-prompt#restrictions-with-sharepoint-permissions)
- [Text Merge保留原文并合并图片文本](https://learn.microsoft.com/en-us/azure/search/cognitive-search-skill-textmerger)
