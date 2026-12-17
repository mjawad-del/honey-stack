"""The catwalk renderer must refuse graphs that misstate the source, and lay out the rest cleanly."""
import contextlib
import importlib.util
import io
import json
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills/catwalk"
spec = importlib.util.spec_from_file_location("catwalk_render", SKILL / "scripts/render.py")
render = importlib.util.module_from_spec(spec)
spec.loader.exec_module(render)

SOURCE = """def handle(items):
    for item in items:
        if item.bad:
            raise ValueError("</script><b>")
        save(item)
    return len(items)

def save(item):
    db.write(item)
"""


def flow():
    def node(nid, kind, lines, match, group="h", **extra):
        return dict(id=nid, kind=kind, src=f"app.py:{lines}", match=match, group=group, **extra)
    return {
        "title": "T", "groups": [{"id": "h", "title": "handle", "src": "app.py:1-6"}, {"id": "s", "title": "save", "src": "app.py:8-9"}],
        "nodes": [
            node("start", "event", "1", "def handle", out=["items: list"]),
            node("each", "loop", "2", "for item", **{"in": ["items: list"]}),
            node("bad", "branch", "3", "if item.bad"),
            node("boom", "error", "4", "raise ValueError"),
            node("call", "call", "5", "save(item)", exec=["into", "then"]),
            node("write", "query", "8-9", "save", group="s"),
            node("end", "return", "6", "return len"),
        ],
        "edges": [
            {"from": "start", "to": "each"}, {"from": "start.items", "to": "each.items"},
            {"from": "each.each", "to": "bad"}, {"from": "each.done", "to": "end"},
            {"from": "bad.true", "to": "boom"}, {"from": "bad.false", "to": "call"},
            {"from": "call.into", "to": "write"}, {"from": "call.then", "to": "each"},
        ],
    }


class Catwalk(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "app.py").write_text(SOURCE, encoding="utf-8")

    def check(self, graph):
        return render.build(graph, self.root)[3:]

    def rejects(self, graph, text):
        errors = self.check(graph)[0]
        self.assertTrue(any(text in e for e in errors), errors)

    def by_id(self, graph, nid):
        return next(n for n in graph["nodes"] if n["id"] == nid)

    def test_valid_flow_has_no_findings(self):
        self.assertEqual(self.check(flow()), ([], []))

    def test_source_claims_are_checked(self):
        for src, text in (("app.py:90", "out of range"), ("gone.py:1", "does not exist"),
                          ("../app.py:1", "outside the root"), ("app.py", "not path:start-end"),
                          ("app.py:1", "is not in")):
            with self.subTest(src=src):
                graph = flow()
                self.by_id(graph, "end")["src"] = src
                self.rejects(graph, text)

    def test_source_is_required_except_for_external(self):
        graph = flow()
        for key in ("src", "match"):
            del self.by_id(graph, "end")[key]
        self.rejects(graph, "add src")
        self.by_id(graph, "end")["kind"] = "external"
        self.assertEqual(self.check(graph)[0], [])

    def test_invented_call_needs_a_mechanism(self):
        graph = flow()
        self.by_id(graph, "write")["match"] = "db.write"
        self.rejects(graph, "never mention")
        next(e for e in graph["edges"] if e["to"] == "write")["via"] = "signal"
        self.assertEqual(self.check(graph)[0], [])

    def test_wiring_mistakes_are_rejected(self):
        for edge, text in (({"from": "nope", "to": "end"}, "unknown node"),
                           ({"from": "bad.maybe", "to": "end"}, "no such output pin"),
                           ({"from": "start.items", "to": "end"}, "joins an execution pin"),
                           ({"from": "start", "to": "end"}, "wires leave one execution pin"),
                           ({"from": "start", "to": "each"}, "duplicate edge")):
            with self.subTest(text=text):
                graph = flow()
                graph["edges"].append(edge)
                self.rejects(graph, text)

    def test_step_must_come_from_its_function(self):
        graph = flow()
        self.by_id(graph, "end")["group"] = "s"
        self.rejects(graph, "outside its group's src")
        graph["groups"][1]["src"] = "app.py:8-99"
        self.rejects(graph, "group s: ")

    def test_unreachable_node_and_silent_branch(self):
        graph = flow()
        graph["edges"] = [e for e in graph["edges"] if e["to"] != "boom"]
        errors, warnings = self.check(graph)
        self.assertIn("boom: not reachable from any event", errors)
        self.assertTrue(any("bad.true is not wired" in w for w in warnings))

    def test_layout_never_overlaps_nodes_or_group_bands(self):
        nodes, edges, groups, *_ = render.build(flow(), self.root)
        render.layout(nodes, edges, groups)
        items = [*nodes.values(), *groups.values()]
        for i, a in enumerate(items):
            for b in items[i + 1:]:
                apart = a["x"] + a["w"] <= b["x"] or b["x"] + b["w"] <= a["x"] \
                    or a["y"] + a["h"] <= b["y"] or b["y"] + b["h"] <= a["y"]
                self.assertTrue(apart, (a["id"], b["id"]))
        upper = max(n["y"] + n["h"] for n in [groups["h"], *nodes.values()] if n.get("group", "h") == "h")
        self.assertLess(upper, min(groups["s"]["y"], nodes["write"]["y"]))
        self.assertEqual([(e["a"], e["b"]) for e in edges if e["back"]], [("call", "each")])

    def test_cli_writes_one_inert_page_and_nothing_when_invalid(self):
        graph, out = self.root / "graph.json", self.root / "out.html"
        args = [str(graph), "--root", str(self.root), "--out", str(out)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            graph.write_text(json.dumps({"nodes": [], "edges": []}), encoding="utf-8")
            self.assertEqual(render.main(args), 1)
            graph.write_text("not json", encoding="utf-8")
            self.assertEqual(render.main(args), 1)
            graph.write_text(json.dumps(flow()), encoding="utf-8")
            self.assertEqual(render.main(args + ["--check"]), 0)
            self.assertFalse(out.exists())
            self.assertEqual(render.main(args), 0)
        page = out.read_text(encoding="utf-8")
        self.assertNotIn("</script><b>", page)
        blob = re.search(r'id="graph">(.*?)</script>', page, re.S)[1]
        boom = next(n for n in json.loads(blob)["nodes"] if n["id"] == "boom")
        self.assertIn("</script><b>", boom["code"][0])
        self.assertNotRegex(page, r'(?:src|href)="https?://')

    def test_documented_kinds_match_the_renderer(self):
        text = (SKILL / "references/graph-format.md").read_text(encoding="utf-8")
        for kind in render.KINDS:
            self.assertIn(f"`{kind}`", text)


if __name__ == "__main__":
    unittest.main()
