#!/usr/bin/env python3
"""Check a node graph against the source it claims to show, lay it out, write one HTML page.

Usage: python3 render.py graph.json --root <repo> --out flow.html [--check]
Exit 0 when the graph is valid, 1 when it has errors. Format: ../references/graph-format.md
"""
import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

# kind -> default execution outputs. `value` is pure: data pins only.
KINDS = {
    "event": ["then"], "call": ["then"], "branch": ["true", "false"], "loop": ["each", "done"],
    "query": ["then"], "external": ["then"], "queue": ["then"], "value": [], "return": [], "error": [],
}
DECISIONS = ("branch", "loop")
MAX_NODES = 60
MAX_SNIPPET = 80
MAX_FUNCTION = 400
WIDTH, HEAD, ROW, FOOT = 250, 46, 24, 10
GAP_X, GAP_Y, BAND_GAP = 110, 34, 150
CODE_LINE, SHEET_WIDTH, SHEET_GAP = 6, 330, 50  # source is drawn at one third size; zooming in makes it readable
TEMPLATE = Path(__file__).resolve().parents[1] / "assets" / "viewer.html"


def data_pins(items):
    pins = []
    for item in items or []:
        name, _, type_ = str(item).partition(":")
        pins.append({"name": name.strip(), "type": type_.strip(), "exec": False})
    return pins


def split_ref(ref, default):
    node, _, pin = str(ref).partition(".")
    return node, pin or default


def read_source(root, src, limit=MAX_SNIPPET):
    """Return (path, first line number, lines) for "path:10-20", or raise ValueError."""
    path, _, span = str(src).rpartition(":")
    try:
        first, _, last = span.partition("-")
        start, end = int(first), int(last or first)
    except ValueError:
        raise ValueError(f"src {src!r} is not path:start-end")
    target = (root / path).resolve()
    if root not in target.parents:
        raise ValueError(f"src {path!r} is outside the root")
    if not path or not target.is_file():
        raise ValueError(f"src file {path!r} does not exist")
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    if not 1 <= start <= end <= len(lines):
        raise ValueError(f"src {src!r} is out of range (file has {len(lines)} lines)")
    if end - start + 1 > limit:
        raise ValueError(f"src {src!r} covers more than {limit} lines; point at the part that matters")
    return path, start, lines[start - 1:end]


def build(graph, root):
    """Normalize the graph. Returns (nodes by id, edges, groups, errors, warnings)."""
    errors, warnings = [], []
    root = Path(root).resolve()
    groups = {}
    for raw in graph.get("groups", []):
        group = groups[raw["id"]] = {"id": raw["id"], "title": str(raw.get("title", raw["id"])),
                                     "src": "", "line": 0, "code": []}
        if raw.get("src"):
            try:
                group["src"], group["line"], group["code"] = read_source(root, raw["src"], MAX_FUNCTION)
            except ValueError as error:
                errors.append(f"group {raw['id']}: {error}")
    nodes = {}
    for raw in graph.get("nodes", []):
        nid = str(raw.get("id", ""))
        kind = raw.get("kind")
        if not nid or "." in nid:
            errors.append(f"node id {nid!r} must be non-empty and contain no dot")
            continue
        if nid in nodes:
            errors.append(f"{nid}: duplicate id")
            continue
        if kind not in KINDS:
            errors.append(f"{nid}: unknown kind {kind!r}; use one of {', '.join(KINDS)}")
            continue
        outs = raw.get("exec", KINDS[kind])
        if kind == "value" and outs:
            errors.append(f"{nid}: a value node has no execution pins")
            outs = []
        ins = [] if kind in ("event", "value") else [{"name": "exec", "type": "", "exec": True}]
        node = {
            "id": nid, "kind": kind, "title": str(raw.get("title") or nid), "note": str(raw.get("note", "")),
            "group": raw.get("group"), "match": str(raw.get("match", "")), "src": "", "line": 0, "code": [],
            "in": ins + data_pins(raw.get("in")),
            "out": [{"name": str(p), "type": "", "exec": True} for p in outs] + data_pins(raw.get("out")),
        }
        for side in ("in", "out"):
            names = [p["name"] for p in node[side]]
            if len(names) != len(set(names)):
                errors.append(f"{nid}: duplicate {side} pin name")
        if node["group"] is not None and node["group"] not in groups:
            errors.append(f"{nid}: unknown group {node['group']!r}")
            node["group"] = None
        if raw.get("src"):
            try:
                node["src"], node["line"], node["code"] = read_source(root, raw["src"])
                if not node["match"]:
                    errors.append(f"{nid}: add match, text copied from the src lines")
                elif node["match"] not in "\n".join(node["code"]):
                    errors.append(f"{nid}: match {node['match']!r} is not in {raw['src']}")
            except ValueError as error:
                errors.append(f"{nid}: {error}")
        elif kind != "external":
            errors.append(f"{nid}: add src (only external nodes may omit it)")
        home = groups.get(node["group"])
        if home and home["code"] and node["code"]:
            inside = home["src"] == node["src"] and home["line"] <= node["line"] \
                and node["line"] + len(node["code"]) <= home["line"] + len(home["code"])
            if not inside:
                errors.append(f"{nid}: {raw['src']} is outside its group's src; move the node or fix the group")
        nodes[nid] = node
    if not nodes:
        errors.append("the graph has no nodes")
    if len(nodes) > MAX_NODES:
        errors.append(f"{len(nodes)} nodes; the limit is {MAX_NODES}. Collapse helpers or split the flow")

    edges, used, seen = [], defaultdict(int), set()
    for raw in graph.get("edges", []):
        a, out_pin = split_ref(raw.get("from", ""), "then")
        b, in_pin = split_ref(raw.get("to", ""), "exec")
        name = f"{a}.{out_pin} -> {b}.{in_pin}"
        if a not in nodes or b not in nodes:
            errors.append(f"{name}: unknown node")
            continue
        source = next((p for p in nodes[a]["out"] if p["name"] == out_pin), None)
        target = next((p for p in nodes[b]["in"] if p["name"] == in_pin), None)
        if source is None or target is None:
            side, nid, options = ("output", a, nodes[a]["out"]) if source is None else ("input", b, nodes[b]["in"])
            listed = ", ".join(p["name"] for p in options) or "none"
            errors.append(f"{name}: {nid} has no such {side} pin (it has: {listed})")
            continue
        if source["exec"] != target["exec"]:
            errors.append(f"{name}: joins an execution pin to a data pin")
            continue
        if name in seen:
            errors.append(f"{name}: duplicate edge")
            continue
        seen.add(name)
        used[(a, out_pin)] += 1
        via = str(raw.get("via", ""))
        # A hop into another group is a claim about who calls whom: the caller's lines must name it.
        if source["exec"] and nodes[a]["group"] != nodes[b]["group"] and not via \
                and nodes[a]["code"] and nodes[b]["code"]:
            if not nodes[b]["match"] or nodes[b]["match"] not in "\n".join(nodes[a]["code"]):
                errors.append(f"{name}: {a}'s lines never mention {nodes[b]['match']!r}. "
                              "Fix the edge, or set via to the mechanism (signal, queue, HTTP route)")
        edges.append({"a": a, "ap": out_pin, "b": b, "bp": in_pin, "exec": source["exec"], "via": via})

    for (nid, pin), count in used.items():
        if count > 1 and any(p["exec"] and p["name"] == pin for p in nodes[nid]["out"]):
            errors.append(f"{nid}.{pin}: {count} wires leave one execution pin; "
                          "use a branch, or name one exec pin per target")
    for node in nodes.values():
        for pin in node["out"]:
            if pin["exec"] and node["kind"] in DECISIONS and not used[(node["id"], pin["name"])]:
                warnings.append(f"{node['id']}.{pin['name']} is not wired; confirm the flow really ends there")

    if nodes and not any(n["kind"] == "event" for n in nodes.values()):
        errors.append("no event node: the flow needs an entry point")
    reached = {n["id"] for n in nodes.values() if n["kind"] == "event"}
    stack = list(reached)
    while stack:
        here = stack.pop()
        for e in edges:
            if e["exec"] and e["a"] == here and e["b"] not in reached:
                reached.add(e["b"])
                stack.append(e["b"])
    feeds = {e["a"] for e in edges if not e["exec"]}
    for node in nodes.values():
        if node["kind"] == "value":
            if node["id"] not in feeds:
                errors.append(f"{node['id']}: value feeds nothing")
        elif node["id"] not in reached:
            errors.append(f"{node['id']}: not reachable from any event")
    return nodes, edges, groups, errors, warnings


def layout(nodes, edges, groups):
    """Layered left-to-right layout per group; groups stack as bands, so frames never overlap.

    Wires between groups don't affect layers: the page routes them through the strip between bands."""
    order = list(nodes)
    succ = defaultdict(list)
    local = [nodes[e["a"]]["group"] == nodes[e["b"]]["group"] for e in edges]
    for i, e in enumerate(edges):
        if local[i]:
            succ[e["a"]].append((e["b"], i))
    # Depth-first from the events; an edge to a node still on the stack closes a loop.
    state, finished = {}, []
    for start in sorted(order, key=lambda n: nodes[n]["kind"] != "event"):
        if start in state:
            continue
        state[start] = 1
        stack = [(start, iter(succ[start]))]
        while stack:
            here, following = stack[-1]
            for target, i in following:
                if state.get(target) == 1:
                    edges[i]["back"] = True
                elif target not in state:
                    state[target] = 1
                    stack.append((target, iter(succ[target])))
                    break
            else:
                state[here] = 2
                finished.append(here)
                stack.pop()
    layer = dict.fromkeys(order, 0)
    for here in reversed(finished):
        for target, i in succ[here]:
            if not edges[i].get("back"):
                layer[target] = max(layer[target], layer[here] + 1)
    for nid in order:  # sit a value next to what it feeds
        ahead = [layer[t] for t, i in succ[nid] if not edges[i].get("back")]
        if nodes[nid]["kind"] == "value" and ahead and not any(e["b"] == nid for e in edges):
            layer[nid] = max(0, min(ahead) - 1)

    bands = []
    for nid in order:
        if nodes[nid]["group"] not in bands:
            bands.append(nodes[nid]["group"])
    # Cells are nodes plus a thin placeholder wherever a long wire crosses a layer.
    cells = {}
    for nid, n in nodes.items():
        n["h"] = HEAD + ROW * max(len(n["in"]), len(n["out"]), 1) + FOOT \
            + (CODE_LINE * len(n["code"]) + 8 if n["code"] else 0)
        cells[nid] = {"layer": layer[nid], "band": bands.index(n["group"]), "h": n["h"], "prev": []}
    for i, e in enumerate(edges):
        e["chain"] = []
        if e.get("back") or not local[i]:
            continue
        last = e["a"]
        for step in range(layer[e["a"]] + 1, layer[e["b"]]):
            key = (i, step)
            cells[key] = {"layer": step, "band": cells[e["a"]]["band"], "h": 14, "prev": [last]}
            e["chain"].append(key)
            last = key
        cells[e["b"]]["prev"].append(last)

    top = 0
    for band in range(len(bands)):
        columns = defaultdict(list)
        for key, cell in cells.items():
            if cell["band"] == band:
                columns[cell["layer"]].append(key)
        bottom = top
        for index in sorted(columns):
            def wish(key):
                known = [cells[p]["y"] + cells[p]["h"] / 2 for p in cells[key]["prev"] if "y" in cells[p]]
                return sum(known) / len(known) - cells[key]["h"] / 2 if known else top
            y = top
            for key in sorted(columns[index], key=wish):
                cells[key]["y"] = y = max(y, wish(key))
                y += cells[key]["h"] + GAP_Y
            bottom = max(bottom, y - GAP_Y)
        home = groups.get(bands[band])
        if home and home["code"]:  # the whole function sits left of its steps
            home.update(x=-SHEET_GAP - SHEET_WIDTH, y=top, w=SHEET_WIDTH,
                        h=HEAD + CODE_LINE * len(home["code"]) + FOOT)
            bottom = max(bottom, top + home["h"])
        top = bottom + BAND_GAP

    for nid, n in nodes.items():
        n["x"], n["y"], n["w"] = layer[nid] * (WIDTH + GAP_X), round(cells[nid]["y"]), WIDTH
    for e in edges:
        e["points"] = [[cells[k]["layer"] * (WIDTH + GAP_X) + WIDTH / 2, round(cells[k]["y"] + 7)]
                       for k in e.pop("chain")]
        e["back"] = bool(e.get("back"))


def page(graph, nodes, edges, groups, root):
    data = {
        "title": str(graph.get("title", "Catwalk")), "summary": str(graph.get("summary", "")),
        "root": str(Path(root).resolve()), "nodes": list(nodes.values()), "edges": edges,
        "groups": list(groups.values()),
        "head": HEAD, "row": ROW,
    }
    # Source text can contain </script>; keep it inert inside the JSON block.
    blob = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    return TEMPLATE.read_text(encoding="utf-8").replace("__GRAPH__", blob)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("graph")
    parser.add_argument("--root", default=".", help="folder that src paths are relative to")
    parser.add_argument("--out", default="catwalk.html")
    parser.add_argument("--check", action="store_true", help="validate only, write nothing")
    args = parser.parse_args(argv)
    try:
        graph = json.loads(Path(args.graph).read_text(encoding="utf-8"))
        nodes, edges, groups, errors, warnings = build(graph, args.root)
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as error:
        print(f"error: cannot read the graph: {error!r}", file=sys.stderr)
        return 1
    for text in warnings:
        print(f"warning: {text}", file=sys.stderr)
    for text in errors:
        print(f"error: {text}", file=sys.stderr)
    if errors:
        return 1
    print(f"valid: {len(nodes)} nodes, {len(edges)} wires, {len({n['src'] for n in nodes.values() if n['src']})} files")
    if not args.check:
        layout(nodes, edges, groups)
        out = Path(args.out).resolve()
        out.write_text(page(graph, nodes, edges, groups, args.root), encoding="utf-8")
        print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
