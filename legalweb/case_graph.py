"""Read the versioned civil-case source graph without model or embedding calls."""

from contextlib import closing, contextmanager
import os
import re

# Load Python's libz before the PostgreSQL wheel, including on Railway Nix.
import zlib  # noqa: F401


BACKEND = "postgresql-graph-tables"
FACETS = frozenset({"evidence", "law", "metadata"})
FEATURE_PRIORITY = ("settled", "reconciliation", "iou", "no-interest", "principal",
                    "signature", "couple", "divorce")
GRAPH_TABLES = ("civil_case_graph.snapshots", "civil_case_graph.nodes",
                "civil_case_graph.edges", "civil_case_graph.active_snapshots")


class CaseGraphError(RuntimeError):
    """A public, credential-free error that Flask can return directly."""

    def __init__(self, message="案例图谱暂不可用，请稍后重试", status_code=503):
        super().__init__(message)
        self.status_code = status_code


def graph_settings():
    """Graph-specific settings override the case library's connection and corpus."""
    dsn = os.getenv("CASE_GRAPH_DSN", "").strip() or os.getenv("CASE_VECTOR_DSN", "").strip()
    corpus = (os.getenv("CASE_GRAPH_CORPUS", "").strip()
              or os.getenv("CASE_VECTOR_CORPUS", "").strip()).lower()
    return dsn, corpus


def validate_case_no(case_no):
    if type(case_no) is not int or not 1 <= case_no <= 1000:
        raise CaseGraphError("案例编号须为 1 至 1000 的整数", 400)


class CaseGraph:
    def __init__(self):
        self.dsn, self.corpus = graph_settings()

    @property
    def configured(self):
        return bool(self.dsn and re.fullmatch(r"[0-9a-f]{64}", self.corpus))

    def _not_ready(self):
        return {"ready": False, "node_count": 0, "edge_count": 0, "case_count": 0,
                "node_types": {}, "edge_types": {}, "corpus_sha256": self.corpus,
                "revision": "", "backend": BACKEND}

    @contextmanager
    def _reader(self):
        if not self.configured:
            raise CaseGraphError("案例图谱尚未配置")
        try:
            import psycopg2
        except ImportError:
            raise CaseGraphError("案例图谱数据库驱动不可用") from None
        try:
            with closing(psycopg2.connect(self.dsn, connect_timeout=5,
                                          application_name="civil-case-graph")) as conn:
                # All reads in a response must use one snapshot, even during activation.
                conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
                with conn, conn.cursor() as cur:
                    cur.execute("SET LOCAL statement_timeout = '5s'")
                    yield cur
        except (psycopg2.OperationalError, psycopg2.InterfaceError,
                psycopg2.errors.QueryCanceled, psycopg2.errors.InsufficientPrivilege):
            raise CaseGraphError() from None

    def _snapshot(self, cur, *, required=True):
        # Probe only our tables. An absent deployment is expected; SQL programming
        # errors elsewhere must remain visible to the caller rather than look empty.
        cur.execute("SELECT " + ", ".join("to_regclass(%s)" for _ in GRAPH_TABLES), GRAPH_TABLES)
        if all(cur.fetchone()):
            cur.execute("""SELECT s.snapshot_id, s.node_count, s.edge_count, s.case_count,
                                  s.node_types, s.edge_types
                           FROM civil_case_graph.active_snapshots a
                           JOIN civil_case_graph.snapshots s
                             ON s.snapshot_id = a.snapshot_id AND s.corpus_sha256 = a.corpus_sha256
                           WHERE a.corpus_sha256 = %s""", (self.corpus,))
            snapshot = cur.fetchone()
            if snapshot:
                return snapshot
        if required:
            raise CaseGraphError("当前案例语料的图谱尚未导入完成")
        return None

    @staticmethod
    def _case(cur, revision, case_no):
        cur.execute("""SELECT data FROM civil_case_graph.nodes
                       WHERE snapshot_id = %s AND kind = 'Case' AND case_no = %s""",
                    (revision, case_no))
        row = cur.fetchone()
        if row is None:
            raise CaseGraphError("未找到该案例的图谱", 404)
        return row[0]

    def summary(self):
        if not self.configured:
            return self._not_ready()
        with self._reader() as cur:
            snapshot = self._snapshot(cur, required=False)
        if snapshot is None:
            return self._not_ready()
        revision, nodes, edges, cases, node_types, edge_types = snapshot
        return {"ready": True, "node_count": nodes, "edge_count": edges, "case_count": cases,
                "node_types": node_types, "edge_types": edge_types, "corpus_sha256": self.corpus,
                "revision": revision, "backend": BACKEND}

    def neighborhood(self, case_no: int, facet: str):
        validate_case_no(case_no)
        if not isinstance(facet, str) or facet not in FACETS:
            raise CaseGraphError("关系视图须为 evidence、law 或 metadata", 400)
        with self._reader() as cur:
            revision = self._snapshot(cur)[0]
            case = self._case(cur, revision, case_no)
            if facet == "evidence":
                # Match the static viewer: feature rank plus a judicial-reasoning bonus.
                priority_sql = " ".join(f"WHEN %s THEN {rank}" for rank in range(len(FEATURE_PRIORITY)))
                cur.execute(f"""SELECT e.data FROM civil_case_graph.edges e
                                JOIN civil_case_graph.nodes n
                                  ON n.snapshot_id = e.snapshot_id AND n.id = e.target
                                WHERE e.snapshot_id = %s AND e.source = %s AND e.type = 'HAS_MENTION'
                                ORDER BY (CASE n.data->>'feature' {priority_sql} ELSE 99 END
                                          + CASE WHEN n.data->>'section' = '裁判理由' THEN -2 ELSE 0 END),
                                         e.id
                                LIMIT 8""", (revision, case["id"], *FEATURE_PRIORITY))
                direct = [row[0] for row in cur.fetchall()]
                truncated = len(direct) > 7
                direct = direct[:7]
                edges = direct + self._extensions(cur, revision, direct, "OF_FEATURE")
            elif facet == "law":
                cur.execute("""SELECT data FROM civil_case_graph.edges
                               WHERE snapshot_id = %s AND source = %s AND type = 'CITES'
                               ORDER BY id LIMIT 9""", (revision, case["id"]))
                direct = [row[0] for row in cur.fetchall()]
                truncated = len(direct) > 8
                direct = direct[:8]
                edges = direct + self._extensions(cur, revision, direct, "BELONGS_TO")
            else:
                cur.execute("""SELECT data FROM civil_case_graph.edges
                               WHERE snapshot_id = %s AND source = %s
                                 AND type IN ('HAS_CAUSE', 'ADJUDICATED_BY', 'HAS_DECISION')
                               ORDER BY id""", (revision, case["id"]))
                direct = [row[0] for row in cur.fetchall()]
                cur.execute("""SELECT data FROM civil_case_graph.edges
                               WHERE snapshot_id = %s AND target = %s AND type = 'PARTY_IN'
                               ORDER BY id LIMIT 6""", (revision, case["id"]))
                parties = [row[0] for row in cur.fetchall()]
                truncated = len(parties) > 5
                edges = direct + parties[:5]
            node_ids = {case["id"]}
            for edge in edges:
                node_ids.update((edge["source"], edge["target"]))
            cur.execute("""SELECT data FROM civil_case_graph.nodes
                           WHERE snapshot_id = %s AND id = ANY(%s) ORDER BY id""",
                        (revision, sorted(node_ids)))
            nodes_by_id = {row[0]["id"]: row[0] for row in cur.fetchall()}
            if set(nodes_by_id) != node_ids:
                raise CaseGraphError("案例图谱版本不完整，请稍后重试")
            nodes = [case] + [nodes_by_id[ident] for ident in sorted(node_ids - {case["id"]})]
        return {"case": case, "nodes": nodes, "edges": edges, "revision": revision,
                "case_no": case_no, "facet": facet, "truncated": truncated}

    @staticmethod
    def _extensions(cur, revision, direct, edge_type):
        if not direct:
            return []
        cur.execute("""SELECT data FROM civil_case_graph.edges
                       WHERE snapshot_id = %s AND source = ANY(%s) AND type = %s ORDER BY id""",
                    (revision, [edge["target"] for edge in direct], edge_type))
        return [row[0] for row in cur.fetchall()]

    def related(self, case_no, limit=12):
        validate_case_no(case_no)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise CaseGraphError("关联案例数量须为 1 至 50 的整数", 400)
        with self._reader() as cur:
            revision = self._snapshot(cur)[0]
            case = self._case(cur, revision, case_no)
            # Distinct article IDs prevent duplicate citations inflating shared_count.
            cur.execute("""WITH shared AS (
                               SELECT DISTINCT other.source AS case_id, article.id AS article_id,
                                               article.data->>'name' AS article_name
                               FROM civil_case_graph.edges mine
                               JOIN civil_case_graph.nodes article
                                 ON article.snapshot_id = mine.snapshot_id AND article.id = mine.target
                                AND article.kind = 'Article'
                               JOIN civil_case_graph.edges other
                                 ON other.snapshot_id = mine.snapshot_id AND other.target = article.id
                                AND other.type = 'CITES'
                               WHERE mine.snapshot_id = %s AND mine.source = %s AND mine.type = 'CITES'
                                 AND other.source <> mine.source
                           )
                           SELECT n.case_no, n.data->>'name', COALESCE(n.data->>'cause', ''),
                                  array_agg(shared.article_name ORDER BY shared.article_name, shared.article_id),
                                  count(*) AS shared_count
                           FROM shared JOIN civil_case_graph.nodes n
                             ON n.snapshot_id = %s AND n.id = shared.case_id AND n.kind = 'Case'
                           GROUP BY n.id, n.case_no, n.data
                           ORDER BY shared_count DESC, n.case_no ASC LIMIT %s""",
                        (revision, case["id"], revision, limit))
            matches = [{"case_no": row[0], "name": row[1], "cause": row[2],
                        "shared_articles": row[3], "shared_count": row[4]} for row in cur.fetchall()]
        return {"matches": matches, "revision": revision}
