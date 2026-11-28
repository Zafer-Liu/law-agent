"""Build a provenance-bearing case graph from the lecture-nine civil corpus.

No LLM calls, uploaded data, reference-project imports or inferred legal findings.
Run with Python -I; every textual edge is anchored to the original JSON field.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import re
import unicodedata

VERSION = "civil-case-kg-v1"
ROLES = "被上诉人|上诉人|被申请人|申请人|反诉原告|反诉被告|原告|被告|第三人"
HEADER_ROLE = re.compile(r"(?:^|[\s。；;])(" + ROLES + r")(?:[（(][^）)]{0,25}[）)])?\s*[:：]?\s*([^，,。；;：:\s]{1,90})(?=[，,。；;\s])")
LAW_TITLE = re.compile(r"《([^《》\n]{2,140})》")
SHORT_LAWS = {name: "中华人民共和国" + name for name in (
    "合同法", "婚姻法", "民法通则", "民事诉讼法", "劳动法", "劳动合同法", "保险法", "商标法", "侵权责任法",
)}


def quoted_laws(text):
    """Read balanced nested title brackets; abstain on malformed OCR fragments."""
    position = 0
    while (start := text.find("《", position)) >= 0:
        depth, end = 1, start + 1
        while end < min(len(text), start + 210) and depth:
            depth += (text[end] == "《") - (text[end] == "》")
            end += 1
        if depth:
            position = start + 1
            continue
        title = norm(text[start + 1:end - 1])
        # Article numbers inside a would-be title signal a broken outer quote.
        if not ARTICLE.search(title):
            yield start, end, title
        position = end

ARTICLE = re.compile(r"第([一二三四五六七八九十百千万零〇两\d]+)条(?:之([一二三四五六七八九十零\d]+))?")
SECTION = re.compile(r"(?P<finding>经审理查明|本院(?:经审理)?(?:查明|认定)(?:事实)?|本院查明|根据.{0,25}本院认定)|(?P<defense>(?:被告|被上诉人|上诉人).{0,14}?辩称)|(?P<claim>(?:原告|上诉人).{0,14}?(?:诉称|提出诉讼请求))")
# Longest suffix wins; this is a controlled label vocabulary, not entity inference.
CAUSES = """金融借款合同纠纷 信用卡纠纷 民间借贷纠纷 小额借款合同纠纷 借款合同纠纷 买卖合同纠纷
劳务合同纠纷 追索劳动报酬纠纷 拖欠劳动报酬纠纷 提供劳务者受害责任纠纷 劳动争议
房屋租赁合同纠纷 租赁合同纠纷 物业服务合同纠纷 合同纠纷 离婚纠纷 不当得利纠纷
机动车交通事故责任纠纷 健康权纠纷 生命权、健康权、身体权纠纷 生命权、身体权、健康权纠纷
身体权纠纷 生命权纠纷 侵权责任纠纷 侵权纠纷 物权保护纠纷 排除妨害纠纷 返还原物纠纷
财产损害赔偿纠纷 所有权确认纠纷 共有纠纷 相邻关系纠纷 保管合同纠纷 承揽合同纠纷
建设工程施工合同纠纷 建设工程合同纠纷 装饰装修合同纠纷 建设工程分包合同纠纷 委托合同纠纷
运输合同纠纷 保险合同纠纷 责任保险合同纠纷 财产保险合同纠纷 人身保险合同纠纷
商品房销售合同纠纷 商品房预售合同纠纷 房屋买卖合同纠纷 房屋拆迁安置补偿合同纠纷
农村土地承包合同纠纷 农业承包合同纠纷 土地承包经营权纠纷 土地租赁合同纠纷
合伙协议纠纷 合伙纠纷 股权转让纠纷 公司决议纠纷 证券虚假陈述责任纠纷
确认合同无效纠纷 抚养费纠纷 抚养纠纷 赡养纠纷 继承纠纷 法定继承纠纷 遗嘱继承纠纷
赡养费纠纷 赡养义务纠纷 追偿权纠纷 保证合同纠纷 追索抚养费纠纷 执行异议之诉
买卖合同争议 服务合同纠纷 餐饮服务合同纠纷 旅游合同纠纷 医疗损害责任纠纷
教育培训合同纠纷 名誉权纠纷 恢复原状纠纷 劳动合同纠纷 工伤保险待遇纠纷
劳动报酬纠纷 经济补偿金纠纷 债权转让合同纠纷 确认劳动关系纠纷 赠与合同纠纷
劳动争议纠纷 保险纠纷 道路交通事故责任纠纷 土地承包经营权出租合同纠纷 产品责任纠纷
产品生产者责任纠纷 担保物权纠纷 债权人撤销权纠纷 典当纠纷 宅基地使用权纠纷
离婚后财产纠纷 婚约财产纠纷 案外人执行异议之诉 供用水合同纠纷
农村建房施工合同纠纷 合同、无因管理、不当得利纠纷""".split()
CAUSE_SUFFIX = re.compile(r"(?:(?:一审|二审|再审|民事|判决书|裁定书|调解书|再审审查与审判监督|、|，|,|。|申请|其他|一案|案|申诉|管辖))+$")
FEATURES = [
    ("loan-note", "借条／借据", "证据", r"借条|借据"),
    ("iou", "欠条", "证据", r"欠条"),
    ("reconciliation", "对账凭据", "证据", r"对[账帐]单|结算对数函|对[账帐]清单|对[账帐]函"),
    ("delivery-note", "送货凭据", "证据", r"送货单|送货凭条|送货验收单|发货单"),
    ("transfer", "转账凭证／流水", "证据", r"转账|银行流水|转帐|汇款凭证"),
    ("signature", "签名或指印", "证据", r"签名|签字|捺印|指纹|指印"),
    ("expertise", "鉴定", "证据", r"鉴定"),
    ("agreement", "书面合同", "证据", r"借款合同|买卖合同|租赁合同|劳务合同|借款协议"),
    ("lending", "借款行为词", "事件", r"借款|出借"),
    ("payment", "付款／还款行为词", "事件", r"支付|偿还|还款|付款"),
    ("delivery", "交付行为词", "事件", r"交付|供货|交货"),
    ("employment", "提供劳务行为词", "事件", r"雇佣|施工|提供劳务|劳务报酬|工人工资"),
    ("divorce", "离婚／分居表述", "事件", r"离婚|分居"),
    ("interest", "利息及利率", "争点", r"利息|利率|复利|罚息"),
    ("no-interest", "未约定利息表述", "争点", r"(?:未|没有|并未)(?:[^。；]{0,9})约定(?:[^。；]{0,9})(?:利息|利率)|(?:未|没有)约定借款期限和利息"),
    ("principal", "借款实际交付", "争点", r"实际(?:[^。；]{0,6})(?:出借|交付|转款|支付|本金)|现金"),
    ("settled", "清偿／结清表述", "争点", r"结清|账目已清|钱全清|付清|清偿"),
    ("couple", "夫妻／配偶责任", "争点", r"夫妻|配偶|婚姻关系存续"),
    ("guarantee", "保证及连带责任", "争点", r"保证人|担保人|连带(?:清偿|偿还|保证|责任)"),
    ("occupation", "租期后占用", "争点", r"占用费|占用期间|腾退|返还.{0,5}房屋"),
    ("service", "送达问题", "程序", r"无法送达|未能.{0,10}送达|地址不确|住所地信息|公告送达"),
    ("jurisdiction", "管辖问题", "程序", r"管辖"),
]
FEATURES = [(key, label, category, re.compile(pattern)) for key, label, category, pattern in FEATURES]
EDGE_TYPES = {"CONTAINS", "ADJUDICATED_BY", "HAS_CAUSE", "PARTY_IN", "HAS_DECISION", "CITES",
              "BELONGS_TO", "HAS_MENTION", "OF_FEATURE", "VECTOR_CANDIDATE"}
KINDS = {"Dataset", "Case", "Court", "Cause", "Party", "Decision", "Law", "Article", "Feature", "Mention", "RetrievalQuery"}


def digest(value: str | bytes) -> str:
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def norm(text):
    return " ".join(unicodedata.normalize("NFKC", text).split())


def chinese_int(value):
    if value.isdecimal():
        return int(value)
    digits = dict(zip("零〇一二三四五六七八九两", (0, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 2)))
    subtotal = digit = total = 0
    for character in value:
        if character in digits:
            digit = digits[character]
        elif character in {"十", "百", "千"}:
            subtotal += (digit or 1) * {"十": 10, "百": 100, "千": 1000}[character]
            digit = 0
        elif character == "万":
            total += (subtotal + digit) * 10000
            subtotal = digit = 0
        else:
            raise ValueError(f"Invalid article number: {value}")
    return total + subtotal + digit


def cause_of(title):
    trimmed = CAUSE_SUFFIX.sub("", norm(title))
    return next((s for s in sorted(CAUSES, key=lambda s: (-len(s), s)) if trimmed.endswith(s)), None)


def section_at(text, position, field):
    if field == "LY":
        return "裁判理由"
    if field == "JG":
        return "裁判结果"
    state = "事实段（未细分）"
    for match in SECTION.finditer(text, 0, position + 1):
        state = {"finding": "查明事实", "claim": "诉方陈述", "defense": "辩方陈述"}[match.lastgroup]
    return state


def sentence_span(text, start, end):
    left = max(text.rfind(mark, max(0, start - 90), start) for mark in "。；！？\n") + 1
    left = max(left, start - 90)
    ends = [n for mark in "。；！？\n" if (n := text.find(mark, end, end + 100)) >= 0]
    return left, min(ends) + 1 if ends else min(len(text), end + 90)


class Builder:
    def __init__(self, rows, corpus):
        self.rows, self.corpus = rows, corpus
        self.nodes, self.edges = {}, {}
        self.names = {}
        self.counts = Counter()

    def node(self, kind, key, name, **props):
        assert kind in KINDS
        ident = f"{kind.lower()}:{key}"
        candidate = {"id": ident, "kind": kind, "name": name, **props}
        if ident not in self.nodes:
            self.nodes[ident] = candidate
        return ident

    def mask(self, text, no):
        for name, alias in sorted(self.names.get(no, {}).items(), key=lambda item: -len(item[0])):
            text = text.replace(name, alias)
        text = re.sub(r"\b\d{17}[\dXx]\b|(?<!\d)1[3-9]\d{9}(?!\d)", "[号码已隐藏]", text)
        return text

    def evidence(self, no, field, start, end, **extra):
        source = self.rows[no - 1][field]
        raw = source[start:end]
        assert raw
        return {"case_no": no, "field": field, "start": start, "end": end,
                "sha256": digest(raw), "quote": self.mask(raw, no), **extra}

    def edge(self, kind, a, b, evidence, **props):
        assert kind in EDGE_TYPES
        ident = digest(json.dumps([kind, a, b], ensure_ascii=False))[:28]
        if ident not in self.edges:
            self.edges[ident] = {"id": ident, "type": kind, "source": a, "target": b,
                                 "evidence": evidence, **props}

    def add_case(self, no, row, dataset):
        full, title = row["QW"], row["TITLE"]
        header = full[: min(2000, (full.find("一案") + 2) if "一案" in full else 1000)]
        role_matches = list(HEADER_ROLE.finditer(header))
        parties = {}
        role_counts = Counter()
        for match in role_matches:
            role, source_name = match.group(1), match.group(2)
            if len(source_name) < 2 or source_name in {"未答辩", "未到庭", "称", "经", "本院"}:
                continue
            role_counts[role] += 1
            parties.setdefault(source_name, f"{role}{role_counts[role]}")
        self.names[no] = parties
        cause = cause_of(title)
        doc_type = next((t for t in ("判决书", "裁定书", "调解书") if t in title), "未识别文书类型")
        case = self.node("Case", row["uniqid"], f"案例 {no:04} · {cause or '案由待核'}", case_no=no,
                         case_id=row["uniqid"], cause=cause or "未识别", doc_type=doc_type,
                         source_sha256=digest(full), source_order=no,
                         reasoning=self.mask(row["LY"], no), outcome=self.mask(row["JG"], no))
        self.edge("CONTAINS", dataset, case, self.evidence(no, "uniqid", 0, len(row["uniqid"])), method="source_record")
        court = re.match(r"\s*([^\s]{2,65}?(?:人民法院|海事法院|铁路运输法院))(?=\s)", full)
        if court:
            court_node = self.node("Court", digest(court.group(1))[:18], court.group(1))
            self.edge("ADJUDICATED_BY", case, court_node, self.evidence(no, "QW", court.start(1), court.end(1)), method="header_rule")
        else:
            self.counts["court_unparsed"] += 1
        if cause:
            at = title.rfind(cause)
            if at >= 0:
                label = self.node("Cause", digest(cause)[:18], cause)
                self.edge("HAS_CAUSE", case, label, self.evidence(no, "TITLE", at, at + len(cause)), method="longest_title_suffix")
        else:
            self.counts["cause_unparsed"] += 1
        seen_roles = set()
        for match in role_matches:
            role, name = match.group(1), match.group(2)
            if name not in parties or (role, name) in seen_roles:
                continue
            seen_roles.add((role, name))
            actor = self.node("Party", digest(row["uniqid"] + name)[:22], f"案{no:04}·{parties[name]}",
                              case_no=no, identity_scope="one_case_only")
            self.edge("PARTY_IN", actor, case, self.evidence(no, "QW", match.start(1), match.end(2)), role=role, method="header_rule")
        outcome = row["JG"]
        if outcome.strip():
            procedural = doc_type == "裁定书" and bool(re.search(r"驳回.{0,12}(?:起诉|再审申请)|准许.{0,45}撤|撤诉|不予受理|移送|管辖", outcome))
            decision = self.node("Decision", row["uniqid"], f"案{no:04}·裁判结果", case_no=no,
                                 text=self.mask(outcome, no), procedural_cue=procedural, type_status="rule_candidate")
            self.edge("HAS_DECISION", case, decision, self.evidence(no, "JG", 0, min(200, len(outcome))), method="source_field")
            self.nodes[case]["procedural_cue"] = procedural
        else:
            self.counts["outcome_missing"] += 1
        for field in ("SS", "LY"):
            text = row[field]
            for key, label, category, pattern in FEATURES:
                states = set()
                for match in pattern.finditer(text):
                    state = section_at(text, match.start(), field)
                    if state in states:
                        continue
                    states.add(state)
                    left, right = sentence_span(text, match.start(), match.end())
                    evidence = self.evidence(no, field, left, right, section=state,
                                             match_start=match.start(), match_end=match.end(), matched=match.group())
                    feature = self.node("Feature", key, label, category=category)
                    mention = self.node("Mention", digest(f"{row['uniqid']}:{key}:{field}:{state}")[:24],
                                        f"{label} · {state}", case_no=no, feature=key, category=category,
                                        section=state, quote=evidence["quote"], assertion_status="text_mention_only")
                    self.edge("HAS_MENTION", case, mention, evidence, method="literal_span_rule")
                    self.edge("OF_FEATURE", mention, feature, evidence, method="controlled_feature_vocabulary")
        self.add_citations(case, no, row)

    def add_citations(self, case, no, row):
        text = row["LY"]
        if not text:
            self.counts["reasoning_missing"] += 1
            return
        law_matches = list(quoted_laws(text))
        for i, (law_start, law_end, literal_title) in enumerate(law_matches):
            law_title = re.sub(r"[《》〈〉<>\s]", "", literal_title)
            law_title = SHORT_LAWS.get(law_title, law_title)
            if (len(law_title) < 6 or not re.search(r"(?:法|条例|规定|意见|解释|通知|办法|纪要)(?:[（(][^）)]{1,12}[）)])?$", law_title)
                    or law_title in {"最高人民法院关于适用的解释", "关于适用的解释", "关于适用若干问题的解释"}):
                self.counts["ambiguous_law_titles_skipped"] += 1
                continue
            tail_end = law_matches[i + 1][0] if i + 1 < len(law_matches) else len(text)
            tail = text[law_end:tail_end]
            if re.match(r"(?:的|若干问题的)解释[》〉]", tail):
                self.counts["ambiguous_law_titles_skipped"] += 1
                continue
            terminator = re.search(r"[。；]|判决如下|裁定如下", tail)
            if terminator:
                tail = tail[:terminator.start()]
            tail = tail[:350]
            references = list(ARTICLE.finditer(tail))
            if not references:
                continue
            law_id = self.node("Law", digest(law_title)[:22], law_title, currency="not_verified",
                               version_scope="as_cited_in_historical_case")
            for ref in references:
                article = chinese_int(ref.group(1))
                sub = chinese_int(ref.group(2)) if ref.group(2) else None
                key = f"{law_title}:{article}:{sub or 0}"
                name = f"{law_title} 第{article}条" + (f"之{sub}" if sub else "")
                node = self.node("Article", digest(key)[:24], name, law=law_title, article=article,
                                 subarticle=sub, text_status="citation_only_no_article_text", currency="not_verified")
                end = law_end + ref.end()
                evidence = self.evidence(no, "LY", law_start, end, section="裁判理由", literal_law_title=literal_title)
                self.edge("CITES", case, node, evidence, method="explicit_judgment_citation")
                self.edge("BELONGS_TO", node, law_id, evidence, method="citation_structure")

    def add_retrieval(self, previous):
        model = previous["embedding_model"]
        for number, hits in previous["runs"][model].items():
            node = self.node("RetrievalQuery", number, f"第9讲查询 {number} · {previous['queries'][number]['cause']}",
                             query_no=int(number), model=model, excluded_case_nos=previous["queries"][number]["excluded_case_nos"])
            for rank, hit in enumerate(hits, 1):
                self.edge("VECTOR_CANDIDATE", node, f"case:{hit['case_id']}",
                          {"artifact": "lecture9_qwen_results", "json_pointer": f"/runs/{model}/{number}/{rank-1}",
                           "case_no": hit["case_no"]}, model=model, rank=rank, score=hit["score"],
                          method="saved_lecture9_vector_ranking_not_graph_similarity")

    def finish(self):
        for edge in self.edges.values():
            assert edge["source"] in self.nodes and edge["target"] in self.nodes
            evidence = edge["evidence"]
            if "field" in evidence:
                raw = self.rows[evidence["case_no"] - 1][evidence["field"]][evidence["start"]:evidence["end"]]
                assert digest(raw) == evidence["sha256"]
                if "matched" in evidence:
                    assert evidence["matched"] in raw
        return {"schema_version": VERSION, "corpus_sha256": self.corpus,
                "nodes": sorted(self.nodes.values(), key=lambda n: n["id"]),
                "edges": sorted(self.edges.values(), key=lambda e: e["id"]),
                "statistics": {"nodes": len(self.nodes), "edges": len(self.edges),
                               "node_types": dict(Counter(n["kind"] for n in self.nodes.values())),
                               "edge_types": dict(Counter(e["type"] for e in self.edges.values())),
                               "unresolved": dict(self.counts),
                               "textual_edges_source_verified": sum("field" in e["evidence"] for e in self.edges.values())}}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--retrieval", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    args = p.parse_args()
    if args.out.exists():
        p.error("--out must be a new directory")
    raw = args.data.read_bytes()
    rows = json.loads(raw.decode("utf-8-sig"))
    corpus = digest(raw)
    if not isinstance(rows, list) or len(rows) != 1000 or len({r["uniqid"] for r in rows}) != 1000:
        p.error("Expected 1,000 unique course cases")
    previous = json.loads(args.retrieval.read_text(encoding="utf-8"))
    if previous["corpus_sha256"] != corpus:
        p.error("The saved retrieval run belongs to a different corpus")
    graph = Builder(rows, corpus)
    dataset = graph.node("Dataset", corpus, "第9讲民事案例 · 1,000份", corpus_sha256=corpus)
    for no, row in enumerate(rows, 1):
        graph.add_case(no, row, dataset)
    graph.add_retrieval(previous)
    output = graph.finish()
    args.out.mkdir(parents=True)
    for name, value in (("graph.json", output), ("build_statistics.json", output["statistics"])):
        (args.out / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    with (args.out / "nodes.csv").open("x", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(("id", "kind", "name", "properties_json"))
        writer.writerows((n["id"], n["kind"], n["name"], json.dumps(n, ensure_ascii=False)) for n in output["nodes"])
    with (args.out / "relationships.csv").open("x", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(("id", "start_id", "end_id", "type", "properties_json"))
        writer.writerows((e["id"], e["source"], e["target"], e["type"], json.dumps(e, ensure_ascii=False)) for e in output["edges"])
    print(json.dumps(output["statistics"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
