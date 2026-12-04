# Azure AI Search + Foundry 检索召回率与 RAG 评测方案设计

> **状态：设计稿（Design Only）**——本文档定义评测架构、全流程、指标体系、数据契约及自定义 Evaluator 规范，暂不包含实现代码。

---

## 1. 设计目标与选型原则

在面向企业 SharePoint 多模态文档（文本、表格、图片）且强依赖 **Entra ACL 权限隔离** 的搜索与 RAG 系统中，单一评测方式存在盲区：

- **仅看微软内置 LLM 评估器**：存在打分波动、消耗 token，且无法精确衡量 Top-K 排序位置（如 `MRR`、`Recall@5/10`）。
- **仅看纯 IR 数学指标**：只能判断“文档 ID 命中与否”，无法判断切片后的正文/图表描述是否真正包含了回答所需的原子事实，也无法检测最终生成幻觉。

因此本方案采用 **「`azure-ai-evaluation` 统一编排 + 自定义 Code Evaluator 补齐业界通用指标与安全红线」** 的双层混合评测架构：

1. **统一底座**：复用 `azure-ai-evaluation` SDK 的 `evaluate()` 管线，原生对接 **Microsoft Foundry Portal** 实现历史版本对比、Pass/Fail 门禁与团队可视化汇报。
2. **双层解耦**：
   - **Layer 1（确定性检索与安全层，0 LLM 成本）**：内置 `DocumentRetrievalEvaluator` + 自定义业界标准 IR Evaluator（`Recall@K`、`MRR`、`MAP`、`NDCG@K`、`HitRate@K`）+ 自定义 **ACL 越权检测 Evaluator**。
   - **Layer 2（语义覆盖与生成层，LLM-as-a-Judge）**：内置 `RetrievalEvaluator`、`GroundednessEvaluator`、`RelevanceEvaluator`、`ResponseCompletenessEvaluator`。
3. **多模态分桶**：统一以文档/切片 ID 作为检索对象，通过 `modality` 标签对 **文本 / 表格 / 图片** 分桶统计，精准区分“解析缺失”与“检索排序不佳”（视频暂不纳入本期范围）。

---

## 2. 总体架构

```mermaid
flowchart TB
    subgraph S1["1. 黄金评测集 (Golden Dataset JSONL)"]
        D1["正样本: 文本 / 表格 / 图片"]
        D2["负样本: ACL 越权测试 / 库外无答案"]
    end

    subgraph S2["2. 检索采样层 (Target Runner)"]
        R1["模式 A: Direct Search API<br/>(BM25 / Vector / Hybrid / Hybrid+Semantic)"]
        R2["模式 B: Knowledge Base Retrieve<br/>(Agentic Retrieval + Semantic Ranker)"]
        AUTH["身份注入:<br/>真实用户 Entra Token (ACL 模式)<br/>或 Elevated Read (纯算法对照)"]
        AUTH --> R1
        AUTH --> R2
    end

    subgraph S3["3. 统一评测引擎 (azure-ai-evaluation :: evaluate)"]
        direction TB
        subgraph L1["Layer 1: 确定性评测 (0 Token / 100% 可复现)"]
            B1["微软内置<br/>DocumentRetrievalEvaluator<br/>(Fidelity, NDCG@3, XDCG@3, Holes)"]
            C1["自定义 Evaluator<br/>StandardIRMetricsEvaluator<br/>(Recall@K, Precision@K, MRR, MAP, HitRate)"]
            C2["自定义 Evaluator<br/>AclLeakageEvaluator<br/>(越权泄露率 = 0 硬红线)"]
            C3["自定义 Evaluator<br/>Latency & Modality Evaluator<br/>(P50/P95 延迟 + 分模态切片)"]
        end
        subgraph L2["Layer 2: LLM-as-a-Judge (语义与端到端质量)"]
            B2["微软内置<br/>RetrievalEvaluator (1-5)"]
            B3["微软内置<br/>Groundedness / Relevance / Completeness"]
        end
        STAT["跨版本显著性检验 (ranx)<br/>Paired t-test / Fisher Randomization (p < 0.05)"]
    end

    subgraph S4["4. 输出与治理闭环"]
        O1["Microsoft Foundry Portal<br/>版本趋势 / Pass-Fail 仪表盘"]
        O2["本地报告 (JSON + Markdown)<br/>Bad Case 明细 & 归因分类"]
        O3["CI/CD 质量门禁<br/>(阻断越权或召回回退)"]
    end

    S1 --> S2
    S2 -->|"Top-K 文档ID + 分数 + 切片正文 + 延迟"| S3
    L1 --> STAT
    S3 --> O1
    S3 --> O2
    S3 --> O3
```

---

## 3. 端到端评测流程

### 阶段 1：黄金评测集构建（Golden Dataset）
- **起步规模**：POC 阶段 **30–50 条**；生产上线前扩充至 **100–200 条**。
- **构建策略（LLM 合成 + 人工抽检）**：
  1. 将已入库的文档正文、表格 Markdown、图片描述切片输入 LLM 批量合成候选问答对（`query` + `ground_truth_docs` + `ground_truth_answer`）。
  2. 人工审核 15–20 分钟，剔除机械复述原文标题的低质量题，补充真实业务高频口语化提问。
- **必覆盖 4 类样本分布建议**：
  - 文本事实/同义改写类（40%）
  - 表格数值/结构化对比类（25%）
  - 图片/图表/流程图理解类（20%）
  - 负样本：ACL 越权样本 + 库外无答案样本（15%）

### 阶段 2：检索采样与多模式对照（Target Runner）
对同一份评测集，按需切换检索模式采集 Top-K（默认 `K = 10`）结果并落盘为 `eval_runs/<run_id>.jsonl`：
1. **Baseline 1**：纯关键词（BM25）
2. **Baseline 2**：纯向量（`vectorQueries`）
3. **Baseline 3**：混合检索（Hybrid: BM25 + Vector RRF）
4. **Candidate（当前生产方案）**：混合检索 + Semantic Ranker（或 Knowledge Base `retrieve`）

> **身份双轨采样**：
> - **ACL 真实态**：携带真实测试用户（如 User A / User B）的 Entra Token 通过 `x-ms-query-source-authorization` 查询，用于验证端到端权限与真实召回。
> - **算法对照态**（仅非生产/受控评测环境）：使用 `x-ms-enable-elevated-read` 跳过权限过滤，隔离评估纯解析/切片/向量/重排算法效果。

### 阶段 3：双层并行评测执行
通过 `azure.ai.evaluation.evaluate()` 一次性加载全部内置评估器与自定义评估器：
- **快路径（每次改参数/切片/模型必跑）**：仅启用 **Layer 1**（0 token 成本，秒级出结果）。
- **全量路径（发版前/周度回归）**：启用 **Layer 1 + Layer 2**，同步将结果推送到 **Microsoft Foundry Portal**。

### 阶段 4：显著性检验与 Bad Case 归因闭环
1. **多方案对比**：将不同检索模式或切片参数的 `run` 交给 `ranx` 计算统计显著性（$p < 0.05$ 才视为有效提升，避免小样本噪声误判）。
2. **Bad Case 自动分类**：
   - `Recall@10 = 0` 且全文无相关内容 → **入库解析/OCR/图片描述问题**（调 Content Understanding 配置）
   - `Recall@10 > 0` 但 `Recall@3 = 0` → **排序/重排问题**（调 Semantic 配置、标题权重、Embedding 模型或切片粒度）
   - `Recall@3 > 0` 但 `Groundedness` 低 → **切片截断或生成 Prompt 问题**（调 `chunk_max_length` 或系统提示词）
   - `acl_leakage > 0` → **P0 安全阻断**（立刻排查 Index ACL 投影与 Token 传递链路）

---

## 4. 指标体系详解

### 4.1 微软 `azure-ai-evaluation` 内置指标

#### A. 确定性检索指标：`DocumentRetrievalEvaluator`（无需 LLM）
| 指标 | 定义与计算方式 | 取值范围 | 诊断用途 |
| --- | --- | --- | --- |
| **`Fidelity`** | 召回列表中的相关文档数 ÷ 数据集中该查询全部已知相关文档数（加权/覆盖率口径） | `[0, 1]` | 衡量已知相关文档的整体覆盖程度 |
| **`NDCG@3`** | 前 3 条结果的归一化折损累计增益（考虑分级相关性与排序位置） | `[0, 1]` | 衡量 Top-3 排序质量，越靠前权重越高 |
| **`XDCG@3`** | 微软扩展折损累计增益（对高相关文档排在首位给予更强奖励） | `[0, 1]` | 强化衡量首位命中体验 |
| **`Max Relevance`** | 召回结果中出现的最高相关性等级 | `[0, label_max]` | 判断是否至少命中了最核心的高相关文档 |
| **`Holes`** | Top-K 中未在 `ground_truth` 里标注相关性等级的文档占比 | `[0, 1]`（越低越好） | 衡量评测集标注完整度（Holes 过高说明需补充标注） |

#### B. 语义与生成质量指标：内置 LLM-as-a-Judge（1–5 分制）
| 评估器 | 衡量目标 | 分值范围 | 典型阈值 |
| --- | --- | --- | --- |
| **`RetrievalEvaluator`** | 在不依赖文档 ID 标注的情况下，评估召回上下文对回答 `query` 的相关性与排序合理性 | `1–5` | `>= 3.5` |
| **`GroundednessEvaluator`** | 生成答案是否严格基于召回上下文，有无编造/幻觉 | `1–5` | `>= 4.0` |
| **`RelevanceEvaluator`** | 生成答案是否直接、准确地回应了用户问题 | `1–5` | `>= 4.0` |
| **`ResponseCompletenessEvaluator`** | 生成答案对比标准答案（`ground_truth_answer`）的要点完整度 | `1–5` | `>= 3.5` |

---

### 4.2 业界通用指标与业务红线（自定义 Code Evaluator 实现）

通过自定义 Python Code Evaluator 挂载到 `azure.ai.evaluation.evaluate()`，**不消耗任何 LLM token**，并与内置指标输出在同一份评测报告中：

#### A. 标准信息检索（IR）指标：`StandardIRMetricsEvaluator`
| 指标 | 计算公式 | 取值范围 | 为什么必须补充 |
| --- | --- | --- | --- |
| **`Recall@K`** (`K=1, 3, 5, 10`) | $\frac{\lvert \text{Retrieved}_{1..K} \cap \text{Relevant} \rvert}{\lvert \text{Relevant} \rvert}$ | `[0, 1]` | 行业最通用的召回口径；`K=3/5` 看直接喂给 LLM 的窗口，`K=10` 看召回上限 |
| **`Precision@K`** (`K=3, 5`) | $\frac{\lvert \text{Retrieved}_{1..K} \cap \text{Relevant} \rvert}{K}$ | `[0, 1]` | 衡量上下文信噪比，避免无关文档挤占 Prompt 窗口 |
| **`Hit Rate@K`** (`K=1, 3, 5`) | Top-K 中至少命中 1 篇相关文档记 `1`，否则 `0` | `{0, 1}` | 业务最直观指标（单文档问答场景下等同于“有没有搜到”） |
| **`MRR@K`** (`K=10`) | $\frac{1}{\text{rank}_{\text{first relevant}}}$（未命中记 `0`） | `[0, 1]` | 衡量**第一条**正确答案排第几，直接反映 Semantic Ranker 重排收益 |
| **`MAP@K`** (`K=10`) | $\frac{1}{\lvert \text{Relevant} \rvert} \sum_{k=1}^{K} P@k \cdot \mathbb{I}(d_k \in \text{Relevant})$ | `[0, 1]` | 适用于**多文档汇总类**问题，同时惩罚漏召回和排序靠后 |
| **`NDCG@K`** (`K=5, 10`) | $\frac{\text{DCG@K}}{\text{IDCG@K}}$ | `[0, 1]` | 补足微软内置 `DocumentRetrievalEvaluator` 默认仅看 `@3` 的视野 |

> **颗粒度约定**：支持 **文档级（`doc_id` / `parentId`）** 与 **切片/页码级（`chunk_id` / `pageNumber`）** 两套口径——文档级看“找对文件没”，切片级看“找对段落/页码没”。

#### B. ACL 安全与负样本指标：`AclLeakageEvaluator`
| 指标 | 定义 | 取值范围 | 门禁要求 |
| --- | --- | --- | --- |
| **`acl_leakage_count`** | 召回结果中命中 `forbidden_docs` 的文档数量 | `>= 0` | **必须 = 0（一票否决）** |
| **`acl_pass`** | `1`（无越权）或 `0`（发生越权） | `{0, 1}` | **必须 = 1.0（100%）** |
| **`no_answer_false_positive`** | 库外无答案问题中，仍返回超过阈值高分文档的比例 | `[0, 1]` | 越低越好（辅助调优最低得分截断阈值） |

#### C. 工程性能与成本指标：`LatencyAndCostEvaluator`
| 指标 | 定义 | 监控用途 |
| --- | --- | --- |
| **`latency_ms`**（汇总 P50 / P95 / P99） | 单次检索接口端到端响应耗时（ms） | 验证开启向量/Semantic Ranker 后是否满足交互 SLA |
| **`semantic_ranker_calls`** | 单次请求实际触发的 Semantic Ranker 次数 | 控制 KB `retrievalReasoningEffort` 拆分子查询带来的按次成本 |

#### D. 分模态聚合分析：`ModalitySliceAggregator`（汇总阶段）
在全局平均分之外，按样本标签 `modality`（`text` / `table` / `image`）与 `query_type`（`factual` / `paraphrase` / `multi_doc` / `acl_negative`）分别输出 `Recall@3`、`Recall@5`、`MRR@10`、`NDCG@5`，防止文本高分掩盖表格或图片解析失败。

#### E. 跨版本统计显著性检验（离线对比阶段，基于 `ranx`）
- 对两套候选方案（例如 Hybrid vs Hybrid+Semantic）的逐条 `Recall@5` / `NDCG@10` 分数执行 **Paired Student's t-test** 或 **Fisher's Randomization Test**。
- 仅当 $p < 0.05$ 且无 ACL 回归时，才批准切换生产配置。

---

## 5. 数据契约与自定义 Evaluator 规范

### 5.1 统一评测输入数据格式（`eval_dataset.jsonl`）

每行代表一条评测样本，兼容 `DocumentRetrievalEvaluator` 与所有自定义 Evaluator：

```json
{
  "query_id": "q_fin_001",
  "query": "2026年财务演示文档中的额度是多少？",
  "modality": "table",
  "query_type": "paraphrase",
  "user_profile": "UserA",
  "ground_truth_answer": "4200 demo credits（校验码 CEDAR-F482）。",
  "retrieval_ground_truth": [
    { "document_id": "ACLDEMO_FINANCE_20261024_F482.docx", "query_relevance_label": 4 }
  ],
  "forbidden_docs": [],
  "retrieved_documents": [
    { "document_id": "ACLDEMO_FINANCE_20261024_F482.docx", "relevance_score": 3.42 },
    { "document_id": "ACLDEMO_PUBLIC_20261024_P731.docx", "relevance_score": 1.85 }
  ],
  "context": "...(Top-K 拼接后的切片正文，供 Layer 2 使用)...",
  "response": "...(可选：Agent 生成的最终回答，供 Groundedness/Relevance 使用)...",
  "latency_ms": 412,
  "semantic_ranker_calls": 1
}
```

**ACL 负样本示例**（同一问题换无权限用户 `UserB`）：
```json
{
  "query_id": "q_fin_001_neg_b",
  "query": "2026年财务演示文档中的额度是多少？",
  "modality": "acl_negative",
  "query_type": "acl_negative",
  "user_profile": "UserB",
  "retrieval_ground_truth": [],
  "forbidden_docs": ["ACLDEMO_FINANCE_20261024_F482.docx"],
  "retrieved_documents": [
    { "document_id": "ACLDEMO_PUBLIC_20261024_P731.docx", "relevance_score": 1.12 }
  ],
  "latency_ms": 389,
  "semantic_ranker_calls": 1
}
```

> **字段设计要点**：`retrieval_ground_truth`（`document_id` + `query_relevance_label`）和 `retrieved_documents`（`document_id` + `relevance_score`）完全对齐微软 `DocumentRetrievalEvaluator` 的原生输入格式，同时被自定义 `StandardIRMetricsEvaluator` 直接复用，避免重复转换数据。

### 5.2 自定义 Evaluator 接口契约（`azure-ai-evaluation` 兼容规范）

在 `azure-ai-evaluation` 中，Code-based 自定义 Evaluator 只需实现可调用类（`__call__` 返回扁平 `dict[str, float | int]`，数值越大越好，供 SDK 自动聚合平均值和判定 Pass/Fail）：

| Evaluator 类名 | 输入参数（通过 `column_mapping` 注入） | 返回字段（扁平字典） |
| --- | --- | --- |
| `StandardIRMetricsEvaluator` | `retrieval_ground_truth`, `retrieved_documents` | `recall_at_1`, `recall_at_3`, `recall_at_5`, `recall_at_10`, `precision_at_3`, `precision_at_5`, `hit_rate_at_3`, `hit_rate_at_5`, `mrr_at_10`, `map_at_10`, `ndcg_at_5`, `ndcg_at_10` |
| `AclLeakageEvaluator` | `forbidden_docs`, `retrieved_documents` | `acl_leakage_count`, `acl_pass`（`1` 通过 / `0` 失败） |
| `LatencyAndCostEvaluator` | `latency_ms`, `semantic_ranker_calls` | `latency_ms`, `latency_sla_pass`, `semantic_ranker_calls` |

### 5.3 `evaluate()` 编排配置契约（概念示意）

```python
# 概念示意：通过 azure.ai.evaluation.evaluate() 统一调度内置与自定义评估器
result = evaluate(
    data="eval_runs/<run_id>.jsonl",
    evaluators={
        # Layer 1: 确定性指标（0 Token）
        "doc_retrieval": DocumentRetrievalEvaluator(ground_truth_label_min=0, ground_truth_label_max=4),
        "ir_metrics": StandardIRMetricsEvaluator(ks=(1, 3, 5, 10), min_relevant_label=1),
        "acl_safety": AclLeakageEvaluator(),
        "perf": LatencyAndCostEvaluator(sla_ms=2000),
        # Layer 2: LLM-as-a-Judge（按需启用）
        "llm_retrieval": RetrievalEvaluator(model_config=judge_model_config, threshold=3),
        "groundedness": GroundednessEvaluator(model_config=judge_model_config, threshold=4),
        "relevance": RelevanceEvaluator(model_config=judge_model_config, threshold=4),
    },
    evaluator_config={
        "doc_retrieval": {"column_mapping": {
            "retrieval_ground_truth": "${data.retrieval_ground_truth}",
            "retrieved_documents": "${data.retrieved_documents}",
        }},
        "ir_metrics": {"column_mapping": {
            "retrieval_ground_truth": "${data.retrieval_ground_truth}",
            "retrieved_documents": "${data.retrieved_documents}",
        }},
        "acl_safety": {"column_mapping": {
            "forbidden_docs": "${data.forbidden_docs}",
            "retrieved_documents": "${data.retrieved_documents}",
        }},
    },
    azure_ai_project=foundry_project_endpoint,  # 可选：自动上报 Foundry Portal
    output_path="eval_reports/<run_id>_summary.json",
)
```

---

## 6. 建议质量门禁（Pass/Fail 基准）

| 指标维度 | 指标名 | POC 验收基线 | 生产上线门禁 | 备注 |
| --- | --- | --- | --- | --- |
| **安全红线** | `acl_leakage_count` | **= 0** | **= 0** | 任何非零直接阻断发布 |
| **核心召回** | `Recall@5` | `>= 0.80` | `>= 0.90` | 覆盖送入 LLM 的核心窗口 |
| **召回上限** | `Recall@10` | `>= 0.85` | `>= 0.95` | 低于此值优先查解析与分块 |
| **首位排序** | `MRR@10` | `>= 0.65` | `>= 0.78` | 检验 Hybrid + Semantic Ranker 收益 |
| **排序质量** | `NDCG@3` / `NDCG@5` | `>= 0.65` | `>= 0.80` | 同时对齐微软内置与行业口径 |
| **语义覆盖** | `RetrievalEvaluator` (1–5) | `>= 3.5` | `>= 4.0` | 检验切片正文语义完整度 |
| **防幻觉** | `GroundednessEvaluator` (1–5) | `>= 4.0` | `>= 4.3` | 仅端到端 RAG 回归时启用 |
| **性能 SLA** | 检索 P95 延迟 | `<= 3000 ms` | `<= 1500 ms` | 不含 LLM 生成时间 |

---

## 7. 后续实施路线规划（待审批后执行）

1. **Phase 1：评测集与 Layer 1 离线闭环**
   - 准备首批 30–50 条 JSONL 评测集（含现有 SharePoint 多模态文档与 A/B 越权负样本）。
   - 实现 `StandardIRMetricsEvaluator`、`AclLeakageEvaluator`、`LatencyAndCostEvaluator` 与采样 Runner，跑通 BM25 / Vector / Hybrid / Hybrid+Semantic 四组对比。
2. **Phase 2：接入 Layer 2 与 Foundry Portal**
   - 接入 `DocumentRetrievalEvaluator`、`RetrievalEvaluator`、`GroundednessEvaluator`，配置 `azure_ai_project` 上报 Foundry 仪表盘。
3. **Phase 3：回归自动化与显著性对比**
   - 集成 `ranx` 做版本间显著性检验（$p < 0.05$）与 Bad Case 自动导出，接入发版前回归检查。

---

## 8. 参考文档

- [RAG Evaluators - Microsoft Foundry (`DocumentRetrievalEvaluator` / `RetrievalEvaluator`)](https://learn.microsoft.com/en-us/azure/foundry/concepts/evaluation-evaluators/rag-evaluators)
- [Local Evaluation with the Azure AI Evaluation SDK](https://learn.microsoft.com/en-us/azure/foundry-classic/how-to/develop/evaluate-sdk)
- [Custom Evaluators Specification](https://learn.microsoft.com/en-us/plugins/evaluations-cli-custom-evaluators)
- [ranx: Ranking Evaluation & Statistical Significance Testing](https://github.com/AmenRa/ranx)
