"""Verify graph structure/source spans and selected legal interpretation boundaries."""
import argparse
from collections import Counter
import hashlib
import importlib.util
import json
from pathlib import Path
import sys


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--graph", required=True, type=Path)
    p.add_argument("--database-results", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    args = p.parse_args()
    raw = args.data.read_bytes()
    rows = json.loads(raw.decode("utf-8-sig"))
    graph = json.loads(args.graph.read_text(encoding="utf-8"))
    database = json.loads(args.database_results.read_text(encoding="utf-8"))
    assert hashlib.sha256(raw).hexdigest() == graph["corpus_sha256"] == database["corpus_sha256"]
    nodes = {n["id"]: n for n in graph["nodes"]}
    assert len(nodes) == len(graph["nodes"])
    assert len({e["id"] for e in graph["edges"]}) == len(graph["edges"])
    textual = 0
    for edge in graph["edges"]:
        assert edge["source"] in nodes and edge["target"] in nodes
        ev = edge["evidence"]
        if "field" in ev:
            original = rows[ev["case_no"] - 1][ev["field"]][ev["start"]:ev["end"]]
            assert original and hashlib.sha256(original.encode()).hexdigest() == ev["sha256"]
            textual += 1
    assert database["nodes"] == len(nodes)
    assert database["edges"] == len(graph["edges"])
    assert database["previous_vectors_before"] == database["previous_vectors_after"]
    cases = {n["case_no"]: n for n in nodes.values() if n["kind"] == "Case"}
    checks = []

    def check(description, condition):
        assert condition, description
        checks.append({"check": description, "passed": True})

    for no, cause in ((11, "民间借贷纠纷"), (15, "买卖合同纠纷"), (106, "民间借贷纠纷"),
                      (322, "追索劳动报酬纠纷"), (382, "离婚纠纷"), (654, "买卖合同纠纷")):
        check(f"案例{no}标题案由：{cause}", cases[no]["cause"] == cause)
    for no, court in ((15, "阜新市海州区人民法院"), (106, "山西省阳泉市城区人民法院"),
                      (654, "广东省江门市江海区人民法院")):
        names = [nodes[e["target"]]["name"] for e in graph["edges"] if e["source"] == cases[no]["id"] and e["type"] == "ADJUDICATED_BY"]
        check(f"案例{no}法院与文首一致", names == [court])
    check("案例106保留为程序性裁定线索", cases[106]["doc_type"] == "裁定书" and cases[106]["procedural_cue"])
    check("案例15结果为驳回原告诉讼请求", "驳回原告" in cases[15]["outcome"])
    check("案例654存在被告2，未强行压成一名主体", any(n["kind"] == "Party" and n["case_no"] == 654 and "被告2" in n["name"] for n in nodes.values()))
    check("所有要素均标记为文本提及，不被改写为已证事实", all(n["assertion_status"] == "text_mention_only" for n in nodes.values() if n["kind"] == "Mention"))
    check("所有法条引用均保留效力未核验状态", all(n["currency"] == "not_verified" for n in nodes.values() if n["kind"] in {"Law", "Article"}))
    citation = [nodes[e["target"]] for e in graph["edges"] if e["source"] == cases[11]["id"] and e["type"] == "CITES"]
    check("案例11引用合同法206/207/211条，没有替换为民法典", {206, 207, 211} <= {n["article"] for n in citation if n["law"] == "中华人民共和国合同法"})
    citation = [nodes[e["target"]] for e in graph["edges"] if e["source"] == cases[382]["id"] and e["type"] == "CITES"]
    check("案例382保留婚姻法32条引用", any(n["law"] == "中华人民共和国婚姻法" and n["article"] == 32 for n in citation))
    q = {item["id"]: item["rows"] for item in database["queries"]}
    check("Q3实际Cypher保留诉辩和裁判理由两种以上文本归属", len({item["section"] for item in q["Q3"]}) >= 2)
    check("Q4通过合同法211条连接到案例839", any(item["case_no"] == 839 for item in q["Q4"]))
    check("Q5识别上讲第4问首位106及第9问首位83的程序线索", {83,106} <= {item["case_no"] for item in q["Q5"] if item["procedural_cue"]})
    check("Q8存在Qwen候选到合同法109条的三段路径", any(item["case_no"] == 654 for item in q["Q8"]))

    file = Path(__file__).with_name("build_graph.py")
    spec = importlib.util.spec_from_file_location("course_graph_extractor", file)
    extractor = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = extractor
    spec.loader.exec_module(extractor)
    check("中文条号转换211和1079", extractor.chinese_int("二百一十一") == 211 and extractor.chinese_int("一千零七十九") == 1079)
    title = "依据《最高人民法院关于适用《中华人民共和国婚姻法》若干问题的解释（二）》第二十四条。"
    mentions = list(extractor.quoted_laws(title))
    check("嵌套书名号不会把解释条号错配给婚姻法", len(mentions) == 1 and "解释" in mentions[0][2])
    check("省略的案由后缀能识别一案、申诉", extractor.cause_of("甲与乙民间借贷纠纷一案二审民事裁定书") == "民间借贷纠纷")
    result = {"structural_checks": {"unique_node_ids": True, "unique_edge_ids": True, "no_dangling_edges": True,
                                   "textual_edges_with_original_span_sha256_verified": textual,
                                   "age_count_matches_export": True, "previous_vector_rows_unchanged": True},
              "focused_checks": checks, "focused_checks_count": len(checks),
              "limitation": "These are source/structure checks and selected boundary examples, not an expert-reviewed precision or recall estimate."}
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
