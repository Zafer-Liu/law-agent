# 第十讲：民事案例知识图谱

按课件第 108 页方案 B，在上一讲本地 PostgreSQL + pgvector 中增加 Apache AGE。采用人工定义模式、确定性原文抽取和逐条出处校验。本地构建实验不调用云模型，也不运行课程示例目录中的代码。法晓网页功能复用同一份图数据，生产适配说明见下文。

## 已运行的路径

1. `build_graph.py` 读取第九讲 1,000 份民事案例和已保存的 Qwen Top 5，生成节点、边、CSV 与统计。
2. `run_age.mjs` 为这份图谱创建独立的 AGE 图名，使用 AGE 创建的原生标签表及原生 graphid 批量导入，在事务中提交。所有查询实际执行 `ag_catalog.cypher()`。
3. `verify_graph.py` 核对每条文本关系的原始字段范围与 SHA-256，并检查关键法律建模边界。
4. `export_viewer.py` 导出可离线打开的 HTML，显示局部关系、原文片段和保存的 Cypher 实测结果。

图谱导入只增加 AGE 扩展、命名图和 `civil_kg.imports`，没有清空数据库。图名依赖图谱产物哈希；相同图谱重跑会复用已提交的图，变化图谱另建版本。导入前后逐模型核对已有向量数量。

## 复现

Python 使用系统自带模块即可。Node.js 需支持 `Map.groupBy`（建议 Node 22+），工具目录中安装兼容的包：

```powershell
npm install --prefix $toolRoot --ignore-scripts --no-audit --no-fund --save-exact @electric-sql/pglite@0.5.16 @electric-sql/pglite-age@0.0.17 @electric-sql/pglite-pgvector@0.0.17
```

将 `$dataset` 设为 `civil_database_1k.json`，`$retrieval` 设为第九讲 Qwen 查询结果 JSON，`$out` 设为新的输出目录。原始文件与排名中的 `corpus_sha256` 必须一致。

```powershell
python -I -B -X utf8 evals/civil_knowledge_graph/build_graph.py --data $dataset --retrieval $retrieval --out $out
```

将 `CASE_PGLITE_TOOL_ROOT` 配置到已有工具目录。`$database` 可指向前一讲的 PGlite 数据目录，或使用一个新目录；同一数据目录不能由多个进程同时打开。

```powershell
$env:CASE_PGLITE_TOOL_ROOT = $toolRoot
node evals/civil_knowledge_graph/run_age.mjs "$out/graph.json" $database "$out/age-query-results.json"
```

```powershell
python -I -B -X utf8 evals/civil_knowledge_graph/verify_graph.py --data $dataset --graph "$out/graph.json" --database-results "$out/age-query-results.json" --out "$out/validation.json"
```

```powershell
python -I -B -X utf8 evals/civil_knowledge_graph/export_viewer.py --graph "$out/graph.json" --queries "$out/age-query-results.json" --validation "$out/validation.json" --out $viewerOutput
```

打开 `$viewerOutput/knowledge-graph.html` 即可离线查看。查看器显示保存的查询结果，不声称在浏览器里重新执行了数据库查询。

## 法晓网页功能

`/app` 的「知识图谱」栏目使用 `legalweb/case_graph.py` 查询生产 PostgreSQL 中独立的 `civil_case_graph` 节点、关系及版本表。注册用户均可访问；类案命中结果的「在图谱中查看关系」可打开对应案件。

网页接口：`GET /api/case-graph/config`、`GET /api/case-graph/neighborhood?case_no=15&facet=evidence`、`GET /api/case-graph/related?case_no=11`。关系视图支持 `evidence`、`law`、`metadata`。关联案件查询在服务端实际连接共同引用的法条，属于只读的关系查询，不调用模型。

生产导入脚本为 `publish_postgres.py`，从 `CASE_GRAPH_DSN`（或 `CASE_VECTOR_DSN`）和 `CASE_GRAPH_CORPUS`（或 `CASE_VECTOR_CORPUS`）读取配置。使用 `--graph` 指定经核验的 `graph.json`，原子写入完整版本后再切换活动快照。该网页适配使用普通 PostgreSQL 邻接表，不要求生产数据库安装 AGE；上面的 AGE 导入与 Cypher 实验仍保留为独立复现路径。

## 模式与边界

节点类型：Dataset、Case、Court、Cause、Party、Decision、Law、Article、Feature、Mention、RetrievalQuery。

关系类型：CONTAINS、ADJUDICATED_BY、HAS_CAUSE、PARTY_IN、HAS_DECISION、CITES、BELONGS_TO、HAS_MENTION、OF_FEATURE、VECTOR_CANDIDATE。

- `Mention` 的 `section` 保留诉方陈述、辩方陈述、查明事实、裁判理由等区别，`assertion_status` 始终是 `text_mention_only`。
- 文本边的出处保留 `case_no / field / start / end / sha256`；展示引文会对本案已解析出的当事人姓名和长号码作处理。它不等于经完备审核的匿名数据，公开前仍应检查。
- 自然人只在本案范围标识，不能据同名把不同案件的人合并。
- `Law/Article` 是引用名称与条号索引，具体修订版本和现行效力未核验。不自动把历史《合同法》《婚姻法》条号改成《民法典》。
- `procedural_cue` 是文书类型与结果文本触发的程序线索，不能适用于所有检索目标。
- `VECTOR_CANDIDATE` 复用前一讲保存的 50 条 Qwen 候选，包含原始排名与余弦分数；它不表示法院认定两个案件属于类案。

本地实际运行：PostgreSQL 18.6（PGlite 0.5.16）、Apache AGE 1.7.0、pgvector 0.8.7。PGlite 是 PostgreSQL 的 WebAssembly 实现，本次没有在 Railway 上安装 AGE，也没有部署 LightRAG 或 Neo4j。生产扩展到原生 PostgreSQL 时应先核对 AGE 对应主版本，再在独立测试库验证迁移。
