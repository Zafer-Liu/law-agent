"""Validate and atomically activate a civil-case graph in PostgreSQL graph tables."""

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from uuid import UUID

# Railway's Nix environment needs Python's libz loaded before psycopg2-binary.
import zlib  # noqa: F401

import psycopg2
from psycopg2.extras import Json, execute_values

BACKEND = "postgresql-graph-tables"


def graph_settings():
    # Keep the importer standalone: python -I needs no project imports or cwd.
    dsn = os.getenv("CASE_GRAPH_DSN", "").strip() or os.getenv("CASE_VECTOR_DSN", "").strip()
    corpus = (os.getenv("CASE_GRAPH_CORPUS", "").strip()
              or os.getenv("CASE_VECTOR_CORPUS", "").strip()).lower()
    return dsn, corpus


SCHEMA_VERSION = "civil-case-kg-v1"
KINDS = {"Dataset", "Case", "Court", "Cause", "Party", "Decision", "Law", "Article",
         "Feature", "Mention", "RetrievalQuery"}
ENDPOINT_KINDS = {
    "CONTAINS": ("Dataset", "Case"), "ADJUDICATED_BY": ("Case", "Court"),
    "HAS_CAUSE": ("Case", "Cause"), "PARTY_IN": ("Party", "Case"),
    "HAS_DECISION": ("Case", "Decision"), "CITES": ("Case", "Article"),
    "BELONGS_TO": ("Article", "Law"), "HAS_MENTION": ("Case", "Mention"),
    "OF_FEATURE": ("Mention", "Feature"), "VECTOR_CANDIDATE": ("RetrievalQuery", "Case"),
}
DDL = (
    "CREATE SCHEMA IF NOT EXISTS civil_case_graph",
    """CREATE TABLE IF NOT EXISTS civil_case_graph.snapshots (
        snapshot_id text PRIMARY KEY CHECK (snapshot_id ~ '^[0-9a-f]{64}$'),
        corpus_sha256 text NOT NULL CHECK (corpus_sha256 ~ '^[0-9a-f]{64}$'),
        schema_version text NOT NULL,
        node_count integer NOT NULL CHECK (node_count > 0),
        edge_count integer NOT NULL CHECK (edge_count >= 0),
        case_count integer NOT NULL CHECK (case_count > 0),
        node_types jsonb NOT NULL, edge_types jsonb NOT NULL, statistics jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (corpus_sha256, snapshot_id)
    )""",
    """CREATE TABLE IF NOT EXISTS civil_case_graph.nodes (
        snapshot_id text NOT NULL REFERENCES civil_case_graph.snapshots (snapshot_id),
        id text NOT NULL, kind text NOT NULL, case_no integer, data jsonb NOT NULL,
        PRIMARY KEY (snapshot_id, id),
        CHECK (jsonb_typeof(data) = 'object' AND data->>'id' = id AND data->>'kind' = kind)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS graph_case_number
       ON civil_case_graph.nodes (snapshot_id, case_no) WHERE kind = 'Case'""",
    """CREATE INDEX IF NOT EXISTS graph_node_kind
       ON civil_case_graph.nodes (snapshot_id, kind)""",
    """CREATE TABLE IF NOT EXISTS civil_case_graph.edges (
        snapshot_id text NOT NULL, id text NOT NULL, type text NOT NULL,
        source text NOT NULL, target text NOT NULL, data jsonb NOT NULL,
        PRIMARY KEY (snapshot_id, id),
        FOREIGN KEY (snapshot_id, source) REFERENCES civil_case_graph.nodes (snapshot_id, id),
        FOREIGN KEY (snapshot_id, target) REFERENCES civil_case_graph.nodes (snapshot_id, id),
        CHECK (jsonb_typeof(data) = 'object' AND data->>'id' = id AND data->>'type' = type
               AND data->>'source' = source AND data->>'target' = target)
    )""",
    """CREATE INDEX IF NOT EXISTS graph_edges_outgoing
       ON civil_case_graph.edges (snapshot_id, source, type, id)""",
    """CREATE INDEX IF NOT EXISTS graph_edges_incoming
       ON civil_case_graph.edges (snapshot_id, target, type, source)""",
    """CREATE TABLE IF NOT EXISTS civil_case_graph.active_snapshots (
        corpus_sha256 text PRIMARY KEY, snapshot_id text NOT NULL,
        activated_at timestamptz NOT NULL DEFAULT now(),
        FOREIGN KEY (corpus_sha256, snapshot_id)
            REFERENCES civil_case_graph.snapshots (corpus_sha256, snapshot_id)
    )""",
)


class GraphImportError(RuntimeError):
    """Messages in this exception are safe for command-line output."""


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def is_hash(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def positive_int(value, *, maximum=None):
    return type(value) is int and value > 0 and (maximum is None or value <= maximum)


def reject_constant(_value):
    raise GraphImportError("图谱包含非有限 JSON 数值")


def validate_graph(graph, expected_corpus):
    if not is_hash(expected_corpus):
        raise GraphImportError("请配置有效的 CASE_GRAPH_CORPUS 或 CASE_VECTOR_CORPUS")
    if not isinstance(graph, dict) or graph.get("schema_version") != SCHEMA_VERSION:
        raise GraphImportError("图谱结构版本不受支持")
    if graph.get("corpus_sha256") != expected_corpus:
        raise GraphImportError("图谱语料 SHA-256 与配置不一致")
    nodes, edges, statistics = (graph.get(key) for key in ("nodes", "edges", "statistics"))
    if not isinstance(nodes, list) or not nodes or not isinstance(edges, list) or not isinstance(statistics, dict):
        raise GraphImportError("图谱缺少节点、关系或统计")
    try:
        json_text(graph)
    except (ValueError, TypeError, RecursionError):
        raise GraphImportError("图谱必须是有限的 JSON 数据") from None
    indexed, cases = {}, {}
    for node in nodes:
        if (not isinstance(node, dict) or not isinstance(node.get("id"), str) or not node["id"]
                or not isinstance(node.get("kind"), str) or node["kind"] not in KINDS
                or not isinstance(node.get("name"), str) or not node["name"]):
            raise GraphImportError("图谱节点字段无效")
        if node["id"] in indexed:
            raise GraphImportError("图谱包含重复节点标识")
        if "case_no" in node and not positive_int(node["case_no"], maximum=1000):
            raise GraphImportError("图谱案例编号须为 1 至 1000 的整数")
        indexed[node["id"]] = node
        if node["kind"] == "Case":
            number = node.get("case_no")
            if not positive_int(number, maximum=1000) or number in cases:
                raise GraphImportError("图谱案例编号缺失或重复")
            try:
                original_id = str(UUID(node["id"].removeprefix("case:")))
            except (ValueError, AttributeError):
                raise GraphImportError("图谱案例标识须保留原始 UUID") from None
            if node["id"] != "case:" + original_id or node.get("case_id", original_id) != original_id:
                raise GraphImportError("图谱案例标识与原始 UUID 不一致")
            cases[number] = original_id
    if not cases:
        raise GraphImportError("图谱没有案例节点")
    datasets = [node for node in nodes if node["kind"] == "Dataset"]
    if (len(datasets) != 1 or datasets[0]["id"] != "dataset:" + expected_corpus
            or datasets[0].get("corpus_sha256") != expected_corpus):
        raise GraphImportError("图谱数据集节点与语料不一致")
    if any("case_no" in node and node["case_no"] not in cases for node in nodes):
        raise GraphImportError("图谱节点引用了不存在的案例")
    edge_ids = set()
    for edge in edges:
        if (not isinstance(edge, dict) or not isinstance(edge.get("id"), str) or not edge["id"]
                or not isinstance(edge.get("type"), str) or edge["type"] not in ENDPOINT_KINDS
                or not isinstance(edge.get("method"), str) or not edge["method"]
                or not isinstance(edge.get("source"), str) or not isinstance(edge.get("target"), str)):
            raise GraphImportError("图谱关系字段无效")
        if edge["id"] in edge_ids:
            raise GraphImportError("图谱包含重复关系标识")
        edge_ids.add(edge["id"])
        source, target = indexed.get(edge["source"]), indexed.get(edge["target"])
        if source is None or target is None:
            raise GraphImportError("图谱关系端点不存在")
        if (source["kind"], target["kind"]) != ENDPOINT_KINDS[edge["type"]]:
            raise GraphImportError("图谱关系端点类型不一致")
        evidence = edge.get("evidence")
        if not isinstance(evidence, dict) or not positive_int(evidence.get("case_no"), maximum=1000):
            raise GraphImportError("图谱关系缺少案例出处")
        number = evidence["case_no"]
        if number not in cases or any(n.get("case_no", number) != number for n in (source, target)):
            raise GraphImportError("图谱关系出处与案例不一致")
        if edge["type"] != "VECTOR_CANDIDATE":
            if (not isinstance(evidence.get("field"), str)
                    or evidence["field"] not in {"uniqid", "QW", "TITLE", "SS", "LY", "JG"}
                    or type(evidence.get("start")) is not int or evidence["start"] < 0
                    or type(evidence.get("end")) is not int or evidence["end"] <= evidence["start"]
                    or not is_hash(evidence.get("sha256"))
                    or not isinstance(evidence.get("quote"), str) or not evidence["quote"]):
                raise GraphImportError("图谱关系原文定位信息无效")
    node_types = dict(Counter(node["kind"] for node in nodes))
    edge_types = dict(Counter(edge["type"] for edge in edges))
    for key in ("node_types", "edge_types"):
        declared = statistics.get(key)
        if not isinstance(declared, dict) or any(not positive_int(value) for value in declared.values()):
            raise GraphImportError("图谱分类统计须为正整数")
    if (type(statistics.get("nodes")) is not int or statistics["nodes"] != len(nodes)
            or type(statistics.get("edges")) is not int or statistics["edges"] != len(edges)
            or statistics.get("node_types") != node_types or statistics.get("edge_types") != edge_types):
        raise GraphImportError("图谱统计与节点或关系的实际数量不一致")
    return cases


def load_graph(path, expected_corpus):
    try:
        raw = Path(path).read_bytes()
        graph = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise GraphImportError("无法读取有效的 UTF-8 图谱 JSON") from None
    validate_graph(graph, expected_corpus)
    return graph, hashlib.sha256(raw).hexdigest()


def _legacy_counts(cur):
    cur.execute("SELECT to_regclass('civil_case_lab.cases'), to_regclass('civil_case_lab.case_embeddings')")
    cases_present, vectors_present = cur.fetchone()
    counts = {"cases": None, "vectors": None}
    if cases_present:
        # These locks protect comparison counts; the importer never writes either table.
        cur.execute("LOCK TABLE civil_case_lab.cases IN SHARE MODE")
        cur.execute("""SELECT corpus_sha256, count(*) FROM civil_case_lab.cases
                       GROUP BY corpus_sha256 ORDER BY corpus_sha256""")
        counts["cases"] = cur.fetchall()
    if vectors_present:
        cur.execute("LOCK TABLE civil_case_lab.case_embeddings IN SHARE MODE")
        cur.execute("""SELECT corpus_sha256, model, text_version, count(*)
                       FROM civil_case_lab.case_embeddings
                       GROUP BY corpus_sha256, model, text_version
                       ORDER BY corpus_sha256, model, text_version""")
        counts["vectors"] = cur.fetchall()
    return counts


def publish(graph, revision, dsn):
    corpus = graph["corpus_sha256"]
    cases = validate_graph(graph, corpus)
    if not is_hash(revision):
        raise GraphImportError("图谱快照 SHA-256 无效")
    stats = graph["statistics"]
    expected = (corpus, graph["schema_version"], len(graph["nodes"]), len(graph["edges"]),
                len(cases), stats["node_types"], stats["edge_types"])
    with closing(psycopg2.connect(dsn, connect_timeout=10,
                                  application_name="civil-case-graph-import")) as conn:
        # Schema creation, all rows, checks, and the active pointer commit together.
        with conn, conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '10s'")
            cur.execute("SET LOCAL statement_timeout = '120s'")
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('civil_case_graph.import'))")
            before = _legacy_counts(cur)
            if before["cases"] is not None:
                cur.execute("SELECT case_no, case_id::text FROM civil_case_lab.cases WHERE corpus_sha256 = %s",
                            (corpus,))
                if dict(cur.fetchall()) != cases:
                    raise GraphImportError("现有案例库的语料、案例编号或 UUID 与图谱不一致")
            for statement in DDL:
                cur.execute(statement)
            cur.execute("""INSERT INTO civil_case_graph.snapshots
                           (snapshot_id, corpus_sha256, schema_version, node_count, edge_count, case_count,
                            node_types, edge_types, statistics)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT (snapshot_id) DO NOTHING""",
                        (revision, *expected[:5], Json(expected[5]), Json(expected[6]), Json(stats)))
            reimport = cur.rowcount == 0
            execute_values(cur, """INSERT INTO civil_case_graph.nodes (snapshot_id, id, kind, case_no, data)
                                   VALUES %s ON CONFLICT (snapshot_id, id) DO NOTHING""",
                           [(revision, n["id"], n["kind"], n.get("case_no"), Json(n, dumps=json_text))
                            for n in graph["nodes"]], page_size=250)
            execute_values(cur, """INSERT INTO civil_case_graph.edges (snapshot_id, id, type, source, target, data)
                                   VALUES %s ON CONFLICT (snapshot_id, id) DO NOTHING""",
                           [(revision, e["id"], e["type"], e["source"], e["target"], Json(e, dumps=json_text))
                            for e in graph["edges"]], page_size=250)
            cur.execute("""SELECT corpus_sha256, schema_version, node_count, edge_count, case_count,
                                  node_types, edge_types FROM civil_case_graph.snapshots WHERE snapshot_id = %s""",
                        (revision,))
            if cur.fetchone() != expected:
                raise GraphImportError("已有图谱快照元数据不一致，已取消激活")
            cur.execute("SELECT kind, count(*) FROM civil_case_graph.nodes WHERE snapshot_id = %s GROUP BY kind",
                        (revision,))
            if dict(cur.fetchall()) != stats["node_types"]:
                raise GraphImportError("数据库图谱节点数量校验失败，已取消激活")
            cur.execute("SELECT type, count(*) FROM civil_case_graph.edges WHERE snapshot_id = %s GROUP BY type",
                        (revision,))
            if dict(cur.fetchall()) != stats["edge_types"]:
                raise GraphImportError("数据库图谱关系数量校验失败，已取消激活")
            after = _legacy_counts(cur)
            if before != after:
                raise GraphImportError("原案例或向量数量发生变化，已取消激活")
            cur.execute("""INSERT INTO civil_case_graph.active_snapshots (corpus_sha256, snapshot_id)
                           VALUES (%s, %s) ON CONFLICT (corpus_sha256) DO UPDATE
                           SET snapshot_id = EXCLUDED.snapshot_id, activated_at = now()""", (corpus, revision))
    vector_count = None if before["vectors"] is None else sum(row[-1] for row in before["vectors"])
    return {"backend": BACKEND, "corpus_sha256": corpus, "snapshot_id": revision, "revision": revision,
            "node_count": len(graph["nodes"]), "edge_count": len(graph["edges"]), "case_count": len(cases),
            "node_types": stats["node_types"], "edge_types": stats["edge_types"], "activated": True,
            "reimport": reimport, "vector_count_before": vector_count, "vector_count_after": vector_count}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--graph", required=True, type=Path)
    parser.add_argument("--out", type=Path, help="Optional new JSON file for sanitized import counts")
    args = parser.parse_args(argv)
    try:
        if args.out is not None and args.out.exists():
            raise GraphImportError("结果文件已存在，请使用新的 --out 路径")
        dsn, corpus = graph_settings()
        if not dsn:
            raise GraphImportError("请配置 CASE_GRAPH_DSN 或 CASE_VECTOR_DSN")
        graph, revision = load_graph(args.graph, corpus)
        result = publish(graph, revision, dsn)
    except GraphImportError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 1
    except Exception:
        # Driver errors can contain credentials, hosts, SQL, or source data.
        print(json.dumps({"error": "图谱导入失败，请检查数据库连接、权限及图谱文件"}, ensure_ascii=True), file=sys.stderr)
        return 1
    encoded = json.dumps(result, ensure_ascii=True, sort_keys=True)
    if args.out is not None:
        try:
            with args.out.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(encoded + "\n")
        except OSError:
            print(json.dumps({"error": "图谱已激活，但无法写入新的结果文件"}, ensure_ascii=True), file=sys.stderr)
            print(encoded)
            return 1
    print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
