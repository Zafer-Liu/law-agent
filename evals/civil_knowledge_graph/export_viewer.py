"""Create a self-contained HTML graph viewer and portable query snapshots."""
import argparse
import json
from pathlib import Path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--graph", required=True, type=Path)
    p.add_argument("--queries", required=True, type=Path)
    p.add_argument("--validation", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--overwrite", action="store_true", help="Replace a previously generated viewer")
    args = p.parse_args()
    graph = json.loads(args.graph.read_text(encoding="utf-8"))
    database = json.loads(args.queries.read_text(encoding="utf-8"))
    assert graph["corpus_sha256"] == database["corpus_sha256"]
    # Render-time copies contain the fields shown by the UI; full exports stay separate.
    keep = {"id", "kind", "name", "case_no", "cause", "doc_type", "section", "feature", "category", "law",
            "article", "currency", "assertion_status", "identity_scope", "text", "procedural_cue"}
    nodes = [{key: value for key, value in n.items() if key in keep} for n in graph["nodes"]]
    edges = [{key: e[key] for key in ("id", "type", "source", "target", "evidence", "method")}
             | ({"role": e["role"]} if "role" in e else {}) for e in graph["edges"]]
    payload = {"nodes": nodes, "edges": edges, "statistics": graph["statistics"],
               "corpus_sha256": graph["corpus_sha256"], "database": database}
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace("&", "\\u0026")
    template = Path(__file__).with_name("viewer.html").read_text(encoding="utf-8")
    assert template.count("__GRAPH_DATA__") == 1
    args.out.mkdir(parents=True, exist_ok=True)
    html = args.out / "knowledge-graph.html"
    if html.exists() and not args.overwrite:
        p.error("The viewer already exists; use --overwrite or a new output directory")
    html.write_text(template.replace("__GRAPH_DATA__", encoded), encoding="utf-8", newline="\n")
    for name, src in (("age-query-results.json", args.queries), ("validation.json", args.validation),
                      ("build-statistics.json", args.graph.with_name("build_statistics.json"))):
        (args.out / name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    print(f"Exported {html}: {html.stat().st_size:,} bytes")


if __name__ == "__main__":
    main()
