"""Offline graph regression tests: real SQL selection, atomic imports, and authenticated HTTP."""

from collections import Counter
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from uuid import UUID

import zlib  # noqa: F401 — load before the PostgreSQL wheel on Railway.

import psycopg2

from evals.civil_knowledge_graph import publish_postgres as publisher
from legalweb import app as app_module
from legalweb.case_graph import BACKEND, CaseGraph, CaseGraphError
from test_trust import make_app, register


CORPUS = "a" * 64
REVISION = "b" * 64
SETTINGS = {"CASE_GRAPH_DSN": "", "CASE_GRAPH_CORPUS": "",
            "CASE_VECTOR_DSN": "test-local-dsn", "CASE_VECTOR_CORPUS": CORPUS}


def case_id(number):
    return "case:" + str(UUID(int=number))


def update_statistics(graph):
    graph["statistics"] = {"nodes": len(graph["nodes"]), "edges": len(graph["edges"]),
                           "node_types": dict(Counter(n["kind"] for n in graph["nodes"])),
                           "edge_types": dict(Counter(e["type"] for e in graph["edges"]))}
    return graph


def add_edge(graph, ident, kind, source, target, case_no=1, **extra):
    edge = {"id": ident, "type": kind, "source": source, "target": target,
            "method": "explicit_source", "evidence": {
                "case_no": case_no, "field": "LY", "start": 0, "end": 2,
                "sha256": hashlib.sha256("原文".encode()).hexdigest(), "quote": "原文", "section": "裁判理由"},
            **extra}
    graph["edges"].append(edge)
    return edge


def small_graph():
    graph = {"schema_version": publisher.SCHEMA_VERSION, "corpus_sha256": CORPUS, "nodes": [
        {"id": "dataset:" + CORPUS, "kind": "Dataset", "name": "案例集", "corpus_sha256": CORPUS},
        {"id": "law:l", "kind": "Law", "name": "历史引用法律", "currency": "not_verified"},
        {"id": "article:a", "kind": "Article", "name": "历史引用法律 第1条", "currency": "not_verified"},
        {"id": "article:b", "kind": "Article", "name": "历史引用法律 第2条", "currency": "not_verified"},
    ], "edges": []}
    for no in (1, 2, 3):
        graph["nodes"].append({"id": case_id(no), "case_id": str(UUID(int=no)), "kind": "Case", "case_no": no,
                               "name": f"案例 {no:04}", "cause": "民间借贷纠纷", "reasoning": "仅为历史文书原文。"})
        add_edge(graph, f"contains-{no}", "CONTAINS", "dataset:" + CORPUS, case_id(no), no)
        add_edge(graph, f"cite-{no}-a", "CITES", case_id(no), "article:a", no)
        if no != 3:
            add_edge(graph, f"cite-{no}-b", "CITES", case_id(no), "article:b", no)
    for article in ("a", "b"):
        add_edge(graph, f"law-{article}", "BELONGS_TO", "article:" + article, "law:l")
    return update_statistics(graph)


class ArrayAgg:
    def __init__(self):
        self.values = []

    def step(self, value):
        self.values.append(value)

    def finalize(self):
        return json.dumps(self.values, ensure_ascii=False)


class SQLiteCursor:
    """Execute production selection SQL locally, adapting only PostgreSQL syntax."""

    def __init__(self, cursor):
        self.cursor = cursor

    def execute(self, statement, parameters=()):
        values, parameters = [], iter(parameters)

        def replace(match):
            value = next(parameters)
            if match.group().startswith("="):
                values.extend(value)
                return "IN (" + ",".join("?" for _ in value) + ")"
            values.append(value)
            return "?"

        statement = re.sub(r"=\s*ANY\(%s\)|%s", replace, statement)
        self.cursor.execute(statement, values)

    @staticmethod
    def decode(row):
        if row is None:
            return None
        return tuple(json.loads(value) if isinstance(value, str) and value[:1] in {"{", "["} else value
                     for value in row)

    def fetchone(self):
        return self.decode(self.cursor.fetchone())

    def fetchall(self):
        return [self.decode(row) for row in self.cursor.fetchall()]


class GraphSelectionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.create_aggregate("array_agg", 1, ArrayAgg)
        self.db.execute("ATTACH DATABASE ':memory:' AS civil_case_graph")
        self.db.execute("CREATE TABLE civil_case_graph.nodes (snapshot_id TEXT, id TEXT, kind TEXT, case_no INT, data TEXT)")
        self.db.execute("CREATE TABLE civil_case_graph.edges (snapshot_id TEXT, id TEXT, type TEXT, source TEXT, target TEXT, data TEXT)")
        with patch.dict(os.environ, SETTINGS):
            self.graph = CaseGraph()
        self.patch_reader = patch.object(self.graph, "_reader", side_effect=lambda: nullcontext(SQLiteCursor(self.db.cursor())))
        self.patch_snapshot = patch.object(self.graph, "_snapshot", return_value=(REVISION,))
        self.patch_reader.start()
        self.patch_snapshot.start()
        self.addCleanup(self.patch_reader.stop)
        self.addCleanup(self.patch_snapshot.stop)

    def store(self, graph, revision=REVISION):
        self.db.executemany("INSERT INTO civil_case_graph.nodes VALUES (?,?,?,?,?)", [
            (revision, n["id"], n["kind"], n.get("case_no"), json.dumps(n, ensure_ascii=False)) for n in graph["nodes"]])
        self.db.executemany("INSERT INTO civil_case_graph.edges VALUES (?,?,?,?,?,?)", [
            (revision, e["id"], e["type"], e["source"], e["target"], json.dumps(e, ensure_ascii=False)) for e in graph["edges"]])

    def assert_endpoints_only(self, result):
        endpoints = {result["case"]["id"]}
        for edge in result["edges"]:
            endpoints.update((edge["source"], edge["target"]))
        self.assertEqual({node["id"] for node in result["nodes"]}, endpoints)
        self.assertEqual(len(result["nodes"]), len(endpoints))
        self.assertEqual(result["nodes"][0], result["case"])

    def test_evidence_priority_limit_boundaries_and_complete_endpoints(self):
        graph = small_graph()
        samples = [("interest", "诉方陈述"), ("couple", "裁判理由"), ("settled", "诉方陈述"),
                   ("reconciliation", "裁判理由"), ("iou", "裁判理由"), ("no-interest", "诉方陈述"),
                   ("principal", "裁判理由"), ("signature", "诉方陈述"), ("divorce", "裁判理由"), ("settled", "裁判理由")]
        for feature in {feature for feature, _ in samples}:
            graph["nodes"].append({"id": "feature:" + feature, "kind": "Feature", "name": feature})
        for index, (feature, section) in enumerate(samples):
            mention = f"mention:{index:02}"
            graph["nodes"].append({"id": mention, "kind": "Mention", "name": feature, "case_no": 1,
                                   "feature": feature, "section": section, "quote": "明确的原文片段",
                                   "assertion_status": "text_mention_only"})
            add_edge(graph, f"mention-edge:{index:02}", "HAS_MENTION", case_id(1), mention)
            add_edge(graph, f"feature-edge:{index:02}", "OF_FEATURE", mention, "feature:" + feature)
        self.store(graph)
        other = deepcopy(graph)
        other["nodes"][0]["name"] = "不应读取的旧版本"
        self.store(other, "c" * 64)
        result = self.graph.neighborhood(1, "evidence")
        self.assertEqual([e["target"] for e in result["edges"] if e["type"] == "HAS_MENTION"],
                         [f"mention:{i:02}" for i in (9, 3, 2, 4, 6, 5, 1)])
        self.assertEqual(len(result["edges"]), 14)
        self.assertTrue(result["truncated"])
        self.assertEqual((result["case_no"], result["facet"], result["revision"]), (1, "evidence", REVISION))
        self.assertTrue(all(n["assertion_status"] == "text_mention_only" for n in result["nodes"] if n["kind"] == "Mention"))
        self.assert_endpoints_only(result)

    def test_law_limit_and_extensions_preserve_citation_status(self):
        graph = small_graph()
        for no in range(9):
            ident = f"article:extra-{no}"
            graph["nodes"].append({"id": ident, "kind": "Article", "name": f"引用 {no}", "currency": "not_verified"})
            add_edge(graph, f"extra-cite-{no}", "CITES", case_id(1), ident)
            add_edge(graph, f"extra-law-{no}", "BELONGS_TO", ident, "law:l")
        self.store(graph)
        result = self.graph.neighborhood(1, "law")
        self.assertEqual(Counter(e["type"] for e in result["edges"]), {"CITES": 8, "BELONGS_TO": 8})
        self.assertTrue(result["truncated"])
        self.assertTrue(all(n["currency"] == "not_verified" for n in result["nodes"] if n["kind"] in {"Law", "Article"}))
        self.assert_endpoints_only(result)

    def test_metadata_incoming_parties_limit_and_outgoing_metadata(self):
        graph = small_graph()
        for kind, relation in (("Cause", "HAS_CAUSE"), ("Court", "ADJUDICATED_BY"), ("Decision", "HAS_DECISION")):
            ident = kind.lower() + ":test"
            graph["nodes"].append({"id": ident, "kind": kind, "name": kind})
            add_edge(graph, "metadata-" + kind, relation, case_id(1), ident)
        for no in range(6):
            ident = f"party:{no}"
            graph["nodes"].append({"id": ident, "kind": "Party", "name": "案内主体", "case_no": 1})
            add_edge(graph, f"party-edge-{no}", "PARTY_IN", ident, case_id(1), role="被告")
        self.store(graph)
        result = self.graph.neighborhood(1, "metadata")
        self.assertEqual(len(result["edges"]), 8)
        self.assertEqual(sum(e["type"] == "PARTY_IN" for e in result["edges"]), 5)
        self.assertTrue(result["truncated"])
        self.assert_endpoints_only(result)

    def test_empty_facet_and_untruncated_law(self):
        self.store(small_graph())
        empty = self.graph.neighborhood(1, "evidence")
        self.assertEqual((empty["nodes"], empty["edges"], empty["truncated"]), ([empty["case"]], [], False))
        law = self.graph.neighborhood(1, "law")
        self.assertFalse(law["truncated"])
        self.assert_endpoints_only(law)

    def test_related_joins_shared_articles_deduplicates_excludes_self_and_orders(self):
        graph = small_graph()
        add_edge(graph, "duplicate-cite", "CITES", case_id(2), "article:a", 2)
        graph["nodes"].append({"id": case_id(4), "case_id": str(UUID(int=4)), "kind": "Case", "case_no": 4,
                               "name": "案例 0004", "cause": "买卖合同纠纷"})
        add_edge(graph, "cite-4-a", "CITES", case_id(4), "article:a", 4)
        self.store(graph)
        self.store(graph, "c" * 64)
        result = self.graph.related(1)
        self.assertEqual([(m["case_no"], m["shared_count"]) for m in result["matches"]], [(2, 2), (3, 1), (4, 1)])
        self.assertEqual(result["matches"][0]["shared_articles"], ["历史引用法律 第1条", "历史引用法律 第2条"])
        self.assertEqual(len(self.graph.related(1, 1)["matches"]), 1)
        self.assertEqual(result["revision"], REVISION)

    def test_missing_case_is_404_in_both_queries(self):
        self.store(small_graph())
        for method, args in ((self.graph.neighborhood, (999, "law")), (self.graph.related, (999,))):
            with self.subTest(method=method.__name__), self.assertRaises(CaseGraphError) as raised:
                method(*args)
            self.assertEqual(raised.exception.status_code, 404)

    def test_backend_rejects_booleans_and_invalid_selectors_before_reading(self):
        for value in (True, False, "15", 0, 1001, 1.5, None):
            for method, args in ((self.graph.neighborhood, (value, "law")), (self.graph.related, (value,))):
                with self.subTest(value=value), self.assertRaises(CaseGraphError) as raised:
                    method(*args)
                self.assertEqual(raised.exception.status_code, 400)
        for value in (True, False, "evidence;DROP", [], None):
            with self.assertRaises(CaseGraphError):
                self.graph.neighborhood(1, value)
        for value in (True, 0, 51, "12"):
            with self.assertRaises(CaseGraphError):
                self.graph.related(1, value)
        self.graph._reader.assert_not_called()


class GraphAvailabilityTests(unittest.TestCase):
    def test_configuration_fallback_overrides_and_unconfigured_summary(self):
        with patch.dict(os.environ, SETTINGS):
            self.assertTrue(CaseGraph().configured)
            with patch.dict(os.environ, {"CASE_GRAPH_DSN": "graph-only", "CASE_GRAPH_CORPUS": "C" * 64}):
                graph = CaseGraph()
                self.assertEqual((graph.dsn, graph.corpus), ("graph-only", "c" * 64))
                self.assertEqual(publisher.graph_settings(), ("graph-only", "c" * 64))
            with patch.dict(os.environ, {"CASE_VECTOR_DSN": "", "CASE_VECTOR_CORPUS": "bad"}):
                graph = CaseGraph()
                with patch("psycopg2.connect") as connect:
                    result = graph.summary()
                self.assertFalse(result["ready"])
                self.assertEqual(result["node_count"], 0)
                self.assertEqual(result["backend"], BACKEND)
                connect.assert_not_called()

    def test_missing_tables_or_active_snapshot_are_not_ready(self):
        with patch.dict(os.environ, SETTINGS):
            graph = CaseGraph()
        for table_result in ((None,) * 4, ("s", "n", "e", "a")):
            cur = MagicMock()
            cur.fetchone.side_effect = [table_result, None]
            with patch.object(graph, "_reader", return_value=nullcontext(cur)):
                result = graph.summary()
            self.assertFalse(result["ready"])
            self.assertEqual((result["case_count"], result["edge_count"], result["revision"]), (0, 0, ""))

    def test_ready_summary_and_programming_errors_are_not_hidden(self):
        with patch.dict(os.environ, SETTINGS):
            graph = CaseGraph()
        cur = MagicMock()
        cur.fetchone.side_effect = [("s", "n", "e", "a"), (REVISION, 100, 200, 3, {"Case": 3}, {"CITES": 2})]
        with patch.object(graph, "_reader", return_value=nullcontext(cur)):
            result = graph.summary()
        self.assertTrue(result["ready"])
        self.assertEqual((result["node_count"], result["edge_count"], result["case_count"]), (100, 200, 3))
        self.assertEqual(result["corpus_sha256"], CORPUS)
        with patch("psycopg2.connect", side_effect=psycopg2.ProgrammingError("unexpected SQL bug")):
            with self.assertRaises(psycopg2.ProgrammingError):
                graph.summary()

    def test_connection_error_is_safe_and_has_503(self):
        with patch.dict(os.environ, SETTINGS):
            graph = CaseGraph()
        with patch("psycopg2.connect", side_effect=psycopg2.OperationalError("password=do-not-expose host=private")):
            with self.assertRaises(CaseGraphError) as raised:
                graph.summary()
        self.assertEqual(raised.exception.status_code, 503)
        self.assertNotIn("private", str(raised.exception))
        self.assertNotIn("do-not-expose", str(raised.exception))


class GraphImporterTests(unittest.TestCase):
    def test_graph_validation_and_file_hash(self):
        graph = small_graph()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "graph.json"
            raw = json.dumps(graph, ensure_ascii=False).encode("utf-8")
            path.write_bytes(raw)
            loaded, revision = publisher.load_graph(path, CORPUS)
        self.assertEqual(loaded, graph)
        self.assertEqual(revision, hashlib.sha256(raw).hexdigest())

    def test_bad_corpus_counts_endpoints_duplicates_and_boolean_numbers_rejected(self):
        original = small_graph()
        mutations = [lambda g: g.update(corpus_sha256="c" * 64),
                     lambda g: g["statistics"].update(nodes=999),
                     lambda g: g["statistics"]["edge_types"].update(CITES=999),
                     lambda g: g["statistics"]["node_types"].update(Dataset=True),
                     lambda g: g["edges"][0]["evidence"].update(field=[]),
                     lambda g: g["edges"][0].update(target="case:absent"),
                     lambda g: g["nodes"].append(deepcopy(g["nodes"][0])),
                     lambda g: g["edges"].append(deepcopy(g["edges"][0])),
                     lambda g: next(n for n in g["nodes"] if n["kind"] == "Case").update(case_no=True),
                     lambda g: g["edges"][0]["evidence"].update(start=True),
                     lambda g: g["edges"][0].update(target="law:l")]
        for index, mutate in enumerate(mutations):
            graph = deepcopy(original)
            mutate(graph)
            with self.subTest(mutation=index), self.assertRaises(publisher.GraphImportError):
                publisher.validate_graph(graph, CORPUS)

    def mock_database(self, *, node_counts=None, vector_after=3, legacy_match=True, reimport=False):
        graph = small_graph()
        stats = graph["statistics"]
        expected = (CORPUS, graph["schema_version"], len(graph["nodes"]), len(graph["edges"]), 3,
                    stats["node_types"], stats["edge_types"])
        cur, conn = MagicMock(), MagicMock()
        conn.__enter__.return_value = conn
        conn.cursor.return_value.__enter__.return_value = cur
        cur.rowcount = 0 if reimport else 1
        cur.fetchone.side_effect = [("cases", "embeddings"), expected, ("cases", "embeddings")]
        case_rows = [(no, str(UUID(int=no))) for no in (1, 2, 3)] if legacy_match else []
        cur.fetchall.side_effect = [[(CORPUS, 3)], [(CORPUS, "existing-model", "v1", 3)], case_rows,
                                   list(stats["node_types"].items()) if node_counts is None else node_counts,
                                   list(stats["edge_types"].items()), [(CORPUS, 3)],
                                   [(CORPUS, "existing-model", "v1", vector_after)]]
        return graph, conn, cur

    def test_bulk_import_checks_before_activation_preserves_legacy_tables_and_is_idempotent(self):
        for reimport in (False, True):
            graph, conn, cur = self.mock_database(reimport=reimport)
            with patch.object(publisher.psycopg2, "connect", return_value=conn), patch.object(publisher, "execute_values") as bulk:
                result = publisher.publish(graph, REVISION, "not-a-real-dsn")
            self.assertEqual(bulk.call_count, 2)
            for call in bulk.call_args_list:
                self.assertEqual(call.kwargs["page_size"], 250)
                self.assertIn("ON CONFLICT", call.args[1])
            statements = [call.args[0] for call in cur.execute.call_args_list]
            self.assertIn("INSERT INTO civil_case_graph.active_snapshots", statements[-1])
            self.assertFalse(any(re.search(r"\b(?:DELETE|TRUNCATE|DROP)\b", statement) for statement in statements))
            self.assertFalse(any(re.search(r"\b(?:INSERT INTO|UPDATE|ALTER TABLE) civil_case_lab\.", statement) for statement in statements))
            self.assertEqual((result["vector_count_before"], result["vector_count_after"]), (3, 3))
            self.assertEqual(result["reimport"], reimport)
            self.assertEqual(result["snapshot_id"], REVISION)
            conn.__exit__.assert_called_once_with(None, None, None)
            conn.close.assert_called_once()

    def test_count_mismatch_or_wrong_legacy_corpus_rolls_back_without_activation(self):
        for options in ({"node_counts": []}, {"vector_after": 4}, {"legacy_match": False}):
            graph, conn, cur = self.mock_database(**options)
            with patch.object(publisher.psycopg2, "connect", return_value=conn), patch.object(publisher, "execute_values"):
                with self.assertRaises(publisher.GraphImportError):
                    publisher.publish(graph, REVISION, "not-a-real-dsn")
            self.assertFalse(any("INSERT INTO civil_case_graph.active_snapshots" in call.args[0] for call in cur.execute.call_args_list))
            self.assertIs(conn.__exit__.call_args.args[0], publisher.GraphImportError)
            conn.close.assert_called_once()

    def test_cli_sanitizes_database_errors_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "graph.json"
            path.write_text(json.dumps(small_graph()), encoding="utf-8", newline="\n")
            output = Path(directory) / "existing.json"
            output.write_text("keep", encoding="utf-8", newline="\n")
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, SETTINGS), redirect_stderr(stderr), redirect_stdout(stdout), \
                    patch.object(publisher, "publish", side_effect=psycopg2.OperationalError("password=secret host=internal")):
                self.assertEqual(publisher.main(["--graph", str(path)]), 1)
            self.assertNotIn("secret", stderr.getvalue())
            self.assertNotIn("internal", stderr.getvalue())
            self.assertEqual(stdout.getvalue(), "")
            with patch.object(publisher, "publish") as publish, redirect_stderr(io.StringIO()):
                self.assertEqual(publisher.main(["--graph", str(path), "--out", str(output)]), 1)
            publish.assert_not_called()
            self.assertEqual(output.read_text(encoding="utf-8"), "keep")

    def test_cli_is_standalone_under_isolated_python(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "publish_postgres.py"
            shutil.copyfile(publisher.__file__, script)
            result = subprocess.run([sys.executable, "-I", str(script), "--help"], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--graph", result.stdout)
        self.assertNotIn("CASE_VECTOR_DSN=", result.stdout)


class CaseGraphRouteTests(unittest.TestCase):
    def setUp(self):
        app_module._auth_attempts.clear()
        self.addCleanup(app_module._auth_attempts.clear)
        with patch.dict(os.environ, SETTINGS):
            self.app, _ = make_app()
        self.admin, self.member, self.guest = (self.app.test_client() for _ in range(3))
        self.assertEqual(register(self.admin, "graph_admin").status_code, 200)
        self.assertEqual(register(self.member, "graph_member").status_code, 200)

    def test_all_graph_routes_require_login_without_calling_backend(self):
        with patch.object(CaseGraph, "summary") as summary, patch.object(CaseGraph, "neighborhood") as neighborhood, \
                patch.object(CaseGraph, "related") as related:
            for path in ("config", "neighborhood?case_no=15&facet=evidence", "related?case_no=11"):
                self.assertEqual(self.guest.get("/api/case-graph/" + path).status_code, 401)
        summary.assert_not_called()
        neighborhood.assert_not_called()
        related.assert_not_called()

    def test_registered_non_admin_receives_summary_and_no_store(self):
        result = {"ready": True, "node_count": 13044, "edge_count": 24332, "case_count": 1000,
                  "node_types": {"Case": 1000}, "edge_types": {"CITES": 3650}, "corpus_sha256": CORPUS,
                  "revision": REVISION, "backend": BACKEND}
        with patch.object(CaseGraph, "summary", return_value=result):
            response = self.member.get("/api/case-graph/config")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, result)
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_successful_neighborhood_for_each_facet_and_related_default(self):
        case = {"id": case_id(15), "kind": "Case", "case_no": 15, "name": "案例 0015"}
        for facet in ("evidence", "law", "metadata"):
            result = {"case": case, "nodes": [case], "edges": [], "revision": REVISION,
                      "case_no": 15, "facet": facet, "truncated": False}
            with patch.object(CaseGraph, "neighborhood", return_value=result) as neighborhood:
                response = self.member.get("/api/case-graph/neighborhood", query_string={"case_no": 15, "facet": facet})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json, result)
            neighborhood.assert_called_once_with(15, facet)
        result = {"matches": [{"case_no": 12, "name": "案例 0012", "cause": "借贷纠纷",
                               "shared_articles": ["历史法律 第1条"], "shared_count": 1}], "revision": REVISION}
        with patch.object(CaseGraph, "related", return_value=result) as related:
            response = self.member.get("/api/case-graph/related?case_no=11")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, result)
        related.assert_called_once_with(11, 12)

    def test_malformed_bool_and_out_of_range_selectors_are_http_400(self):
        with patch.object(CaseGraph, "neighborhood") as neighborhood, patch.object(CaseGraph, "related") as related:
            for value in ("", "true", "false", "True", "0", "-1", "1001", "1.0", "1e1", "１２", " 15", "15x", "1;DROP TABLE x"):
                for path in ("neighborhood", "related"):
                    with self.subTest(path=path, value=value):
                        response = self.member.get("/api/case-graph/" + path, query_string={"case_no": value})
                        self.assertEqual(response.status_code, 400)
            for facet in ("", "true", "other", "LAW", "law;DROP"):
                self.assertEqual(self.member.get("/api/case-graph/neighborhood", query_string={"case_no": 15, "facet": facet}).status_code, 400)
            for value in ("", "true", "false", "0", "51", "1.2", "１２", "-1"):
                self.assertEqual(self.member.get("/api/case-graph/related", query_string={"case_no": 11, "limit": value}).status_code, 400)
        neighborhood.assert_not_called()
        related.assert_not_called()

    def test_not_ready_unavailable_missing_case_and_unexpected_error_sanitization(self):
        not_ready = {"ready": False, "node_count": 0, "edge_count": 0, "case_count": 0,
                     "node_types": {}, "edge_types": {}, "corpus_sha256": CORPUS, "revision": "", "backend": BACKEND}
        with patch.object(CaseGraph, "summary", return_value=not_ready):
            response = self.member.get("/api/case-graph/config")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json["ready"])
        for method, path in (("summary", "config"), ("neighborhood", "neighborhood?case_no=15"), ("related", "related?case_no=11")):
            with patch.object(CaseGraph, method, side_effect=CaseGraphError("图谱尚未导入")):
                self.assertEqual(self.member.get("/api/case-graph/" + path).status_code, 503)
            with patch.object(CaseGraph, method, side_effect=RuntimeError("password=secret host=internal")):
                response = self.member.get("/api/case-graph/" + path)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("secret", response.get_data(as_text=True))
            self.assertNotIn("internal", response.get_data(as_text=True))
        with patch.object(CaseGraph, "neighborhood", side_effect=CaseGraphError("未找到该案例", 404)):
            self.assertEqual(self.member.get("/api/case-graph/neighborhood?case_no=999").status_code, 404)


if __name__ == "__main__":
    unittest.main()
