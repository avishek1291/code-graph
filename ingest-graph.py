import json, os, pathlib, re
from collections import defaultdict
from neo4j import GraphDatabase

ROOT = pathlib.Path("./services")          # services/<name>/graph.json (adjust the filename)
CONFIG_FILES = {"package.json", "tsconfig.json"}
LANG = {".py": "python", ".ts": "typescript", ".js": "javascript"}
HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
IMPORT_RE = re.compile(r"\bimport\s+([\s\S]*?)\s+from\s*(['\"])(.*?)\2\s*;?")
MEMBER_CALL_RE = re.compile(
    r"\b(?P<receiver>[A-Za-z_$][\w$]*)\s*\.\s*"
    r"(?P<method>[A-Za-z_$][\w$]*)\s*\("
)
CONSTRUCTOR_CALL_RE = re.compile(
    r"\bnew\s+(?P<class>[A-Za-z_$][\w$]*)\s*\("
)
EVENT_CLASS_RE = re.compile(
    r"\bclass\s+(?P<class>[A-Za-z_$][\w$]*)\s+extends\s+"
    r"(?P<base>Publisher|Listener)\s*<\s*(?P<event>[A-Za-z_$][\w$]*)\s*>"
)
EVENT_SUBJECT_RE = re.compile(
    r"\bsubject\s*:\s*Subjects\.(?P<subject>[A-Za-z_$][\w$]*)\s*="
    r"\s*Subjects\.(?P<assigned>[A-Za-z_$][\w$]*)"
)

def find_graphs(repo):
    for p in repo.rglob("graph.json"):
        if any(part in {"node_modules", ".git", "venv", ".venv", "package.json"} for part in p.parts):
            continue
        yield p

def clean(d):
    return {k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
            for k, v in d.items() if v is not None}


def code_only(source):
    """Mask strings and comments so syntax scans don't match their contents."""
    chars = list(source)
    state = None
    escaped = False
    i = 0
    while i < len(source):
        char = source[i]
        next_char = source[i + 1] if i + 1 < len(source) else ""
        if state == "line":
            if char == "\n":
                state = None
            else:
                chars[i] = " "
        elif state == "block":
            if char == "*" and next_char == "/":
                chars[i] = chars[i + 1] = " "
                state = None
                i += 1
            elif char != "\n":
                chars[i] = " "
        elif state in ("'", '"', "`"):
            if char != "\n":
                chars[i] = " "
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == state:
                state = None
        elif char == "/" and next_char == "/":
            chars[i] = chars[i + 1] = " "
            state = "line"
            i += 1
        elif char == "/" and next_char == "*":
            chars[i] = chars[i + 1] = " "
            state = "block"
            i += 1
        elif char in ("'", '"', "`"):
            chars[i] = " "
            state = char
        i += 1
    return "".join(chars)


def matching_delimiter(masked, start, opening="(", closing=")"):
    depth = 0
    for i in range(start, len(masked)):
        if masked[i] == opening:
            depth += 1
        elif masked[i] == closing:
            depth -= 1
            if depth == 0:
                return i
    return None


def split_arguments(source):
    masked = code_only(source)
    pairs = {"(": ")", "[": "]", "{": "}"}
    closers = {value: key for key, value in pairs.items()}
    stack = []
    start = 0
    args = []
    for i, char in enumerate(masked):
        if char in pairs:
            stack.append(pairs[char])
        elif char in closers and stack and stack[-1] == char:
            stack.pop()
        elif char == "," and not stack:
            args.append(source[start:i].strip())
            start = i + 1
    tail = source[start:].strip()
    if tail:
        args.append(tail)
    return args


def member_calls(source, methods=None):
    masked = code_only(source)
    for match in MEMBER_CALL_RE.finditer(masked):
        method = match.group("method")
        if methods is not None and method.lower() not in methods:
            continue
        open_paren = masked.find("(", match.start(), match.end())
        close_paren = matching_delimiter(masked, open_paren)
        if close_paren is None:
            continue
        yield {
            "receiver": match.group("receiver"),
            "method": method,
            "args": split_arguments(source[open_paren + 1:close_paren]),
            "start": match.start(),
            "open": open_paren,
        }


def constructor_calls(source):
    masked = code_only(source)
    for match in CONSTRUCTOR_CALL_RE.finditer(masked):
        open_paren = masked.find("(", match.start(), match.end())
        close_paren = matching_delimiter(masked, open_paren)
        if close_paren is None:
            continue
        yield {
            "class": match.group("class"),
            "start": match.start(),
            "open": open_paren,
        }


def relative_imports(source, source_file, source_root):
    bindings = {}
    for match in IMPORT_RE.finditer(source):
        clause, module = match.group(1).strip(), match.group(3)
        if not module.startswith("."):
            continue
        base = source_root / pathlib.Path(source_file).parent / module
        candidates = [base] if base.suffix else [
            base.with_suffix(ext) for ext in (".ts", ".tsx", ".js", ".jsx")
        ]
        candidates.extend(
            base / f"index{ext}" for ext in (".ts", ".tsx", ".js", ".jsx")
        )
        resolved = next((p for p in candidates if p.is_file()), None)
        if resolved is None:
            continue
        target_file = resolved.resolve().relative_to(source_root.resolve()).as_posix()
        named = re.search(r"\{([^}]*)\}", clause)
        if named:
            for item in named.group(1).split(","):
                names = [name.strip() for name in item.strip().split(" as ")]
                if names and names[0]:
                    bindings[names[-1]] = target_file
            clause = clause[:named.start()] + clause[named.end():]
        default = clause.strip().strip(",").split()
        if default and default[0] not in ("type", "*"):
            bindings[default[0]] = target_file
        namespace = re.search(r"\*\s+as\s+([A-Za-z_$][\w$]*)", match.group(1))
        if namespace:
            bindings[namespace.group(1)] = target_file
    return bindings


def string_value(value):
    match = re.fullmatch(r"\s*(['\"])(.*?)\1\s*", value, re.S)
    return match.group(2) if match else None


def url_path(value):
    value = value.strip()
    if value.startswith(("'", '"')):
        raw = string_value(value)
    elif value.startswith("`") and value.endswith("`"):
        raw = value[1:-1]
    else:
        raw = value
    if raw is None:
        return None
    raw = re.sub(r"\$\{([^}]+)\}", lambda m: ":" + m.group(1).split(".")[-1], raw)
    match = re.search(r"/[A-Za-z0-9_./~!$&'()*+,;=:@%:{}-]*", raw)
    return match.group(0).split("?", 1)[0].rstrip(".") if match else None


def normalized_path(path):
    return re.sub(r":[^/]+", ":*", path.rstrip("/") or "/")


def join_paths(prefix, path):
    pieces = [part.strip("/") for part in (prefix, path) if part and part.strip("/")]
    return "/" + "/".join(pieces)


def source_node_id(graph_nodes, idmap, source_file, label):
    for node in graph_nodes:
        if node.get("source_file") == source_file and node.get("label") == label:
            if node["id"] in idmap:
                return idmap[node["id"]]
    return None


def add_edge(edges, relation, source, target, props):
    edges.setdefault(relation, []).append({
        "src": source,
        "tgt": target,
        "props": clean(props),
    })


def callback_body(argument):
    masked = code_only(argument)
    arrow = masked.find("=>")
    if arrow >= 0:
        start = masked.find("{", arrow + 2)
    else:
        function = re.search(r"\bfunction\b", masked)
        start = masked.find("{", function.end()) if function else -1
    if start < 0:
        return "", 0
    end = matching_delimiter(masked, start, "{", "}")
    if end is None:
        return "", 0
    return argument[start + 1:end], start + 1


def _method_target(receiver, method, imports, graph_nodes, idmap):
    source_file = imports.get(receiver)
    if not source_file:
        return None
    candidates = []
    for node in graph_nodes:
        if node.get("source_file") != source_file or node["id"] not in idmap:
            continue
        label = node.get("label", "")
        node_id = node.get("id", "")
        if (re.search(rf"(?<![A-Za-z0-9_$])\.?{re.escape(method)}\s*\(", label)
                or node_id.lower().endswith("_" + method.lower())):
            candidates.append(node)
    if len(candidates) != 1:
        return None
    return idmap[candidates[0]["id"]]


def _imported_class_target(class_name, imports, graph_nodes, idmap):
    source_file = imports.get(class_name)
    if not source_file:
        return None
    candidates = [
        node for node in graph_nodes
        if node.get("source_file") == source_file
        and node.get("label") == class_name
        and node["id"] in idmap
    ]
    if len(candidates) != 1:
        return None
    return idmap[candidates[0]["id"]]


def add_express_mappings(path, graph, service, idmap, nodes, edges):
    source_root = path.parent.parent
    source_files = sorted({
        node.get("source_file") for node in graph["nodes"]
        if node.get("source_file") and pathlib.Path(node["source_file"]).suffix in {".ts", ".js"}
    })
    contents = {
        source_file: (source_root / source_file).read_text(errors="ignore")
        for source_file in source_files
        if (source_root / source_file).is_file()
    }

    router_vars = {}
    for source_file, source in contents.items():
        masked = code_only(source)
        router_vars[source_file] = set(re.findall(
            r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*"
            r"(?:[A-Za-z_$][\w$]*\s*\.\s*)?Router\s*\(",
            masked,
        ))

    mounts_by_file = defaultdict(list)
    for app_file, source in contents.items():
        imports = relative_imports(source, app_file, source_root)
        for call in member_calls(source, {"use"}):
            if not call["args"]:
                continue
            router_name = call["args"][-1].strip()
            target_file = imports.get(router_name)
            if not target_file or not router_vars.get(target_file):
                continue
            router_name_in_module = sorted(router_vars[target_file])[0]
            app_id = source_node_id(graph["nodes"], idmap, app_file, call["receiver"])
            router_id = source_node_id(
                graph["nodes"], idmap, target_file, router_name_in_module
            )
            if not app_id or not router_id:
                continue
            mount_path = string_value(call["args"][0]) if len(call["args"]) > 1 else ""
            line = source.count("\n", 0, call["start"]) + 1
            add_edge(edges, "MOUNTS", app_id, router_id, {
                "source_file": app_file,
                "source_location": f"L{line}",
                "mount_path": mount_path or "",
                "confidence": "EXTRACTED",
            })
            mounts_by_file[target_file].append((router_id, mount_path or ""))

    for route_file, source in contents.items():
        routers = router_vars.get(route_file, set())
        if not routers:
            continue
        imports = relative_imports(source, route_file, source_root)
        file_id = source_node_id(
            graph["nodes"], idmap, route_file, pathlib.Path(route_file).name
        )
        if not file_id:
            continue
        prefixes = mounts_by_file.get(route_file) or [
            (source_node_id(graph["nodes"], idmap, route_file, sorted(routers)[0]), "")
        ]
        for call in member_calls(source, HTTP_METHODS):
            if call["receiver"] not in routers or not call["args"]:
                continue
            route_path = url_path(call["args"][0])
            if not route_path:
                continue
            route_line = source.count("\n", 0, call["start"]) + 1
            router_id = source_node_id(
                graph["nodes"], idmap, route_file, call["receiver"]
            )
            if not router_id:
                continue
            callback = call["args"][-1]
            body, body_offset = callback_body(callback)
            callback_start = source.find(callback, call["open"] + 1)
            for router_id_for_mount, prefix in prefixes:
                full_path = join_paths(prefix, route_path)
                endpoint_id = (
                    f"{service}:api:{route_file}:{call['method'].upper()}:"
                    f"{route_line}:{full_path}"
                )
                endpoint = {
                    "id": endpoint_id,
                    "label": f"{call['method'].upper()} {full_path}",
                    "kind": "ApiEndpoint",
                    "service": service,
                    "method": call["method"].upper(),
                    "path": full_path,
                    "source_file": route_file,
                    "source_location": f"L{route_line}",
                }
                nodes.append(endpoint)
                add_edge(edges, "EXPOSES", router_id_for_mount, endpoint_id, {
                    "source_file": route_file,
                    "source_location": f"L{route_line}",
                    "confidence": "EXTRACTED",
                })
                add_edge(edges, "IMPLEMENTED_IN", endpoint_id, file_id, {
                    "source_file": route_file,
                    "source_location": f"L{route_line}",
                    "confidence": "EXTRACTED",
                })
                if callback_start < 0:
                    continue
                for called in member_calls(body):
                    target_id = _method_target(
                        called["receiver"], called["method"], imports,
                        graph["nodes"], idmap,
                    )
                    if not target_id:
                        continue
                    call_offset = callback_start + body_offset + called["start"]
                    line = source.count("\n", 0, call_offset) + 1
                    add_edge(edges, "CALLS", endpoint_id, target_id, {
                        "source_file": route_file,
                        "source_location": f"L{line}",
                        "confidence": "EXTRACTED",
                    })
                for called in constructor_calls(body):
                    target_id = _imported_class_target(
                        called["class"], imports, graph["nodes"], idmap
                    )
                    if not target_id:
                        continue
                    call_offset = callback_start + body_offset + called["start"]
                    line = source.count("\n", 0, call_offset) + 1
                    add_edge(edges, "CALLS", endpoint_id, target_id, {
                        "source_file": route_file,
                        "source_location": f"L{line}",
                        "confidence": "EXTRACTED",
                    })


def add_event_mappings(path, graph, idmap, nodes, edges):
    source_root = path.parent.parent
    event_ids = {node["id"] for node in nodes if node.get("kind") == "Event"}
    for source_file in {
        node.get("source_file") for node in graph["nodes"]
        if node.get("source_file") and pathlib.Path(node["source_file"]).suffix == ".ts"
    }:
        source_path = source_root / source_file
        if not source_path.is_file():
            continue
        source = source_path.read_text(errors="ignore")
        masked = code_only(source)
        for class_match in EVENT_CLASS_RE.finditer(masked):
            class_name = class_match.group("class")
            class_nodes = [
                node for node in graph["nodes"]
                if node.get("source_file") == source_file
                and node.get("label") == class_name
                and node["id"] in idmap
            ]
            if len(class_nodes) != 1:
                continue
            body_start = masked.find("{", class_match.end())
            if body_start < 0:
                continue
            body_end = matching_delimiter(masked, body_start, "{", "}")
            if body_end is None:
                continue
            subject_match = EVENT_SUBJECT_RE.search(masked, body_start + 1, body_end)
            if not subject_match or subject_match.group("subject") != subject_match.group("assigned"):
                continue

            subject = subject_match.group("subject")
            event_type = class_match.group("event")
            event_id = f"event:{subject}"
            if event_id not in event_ids:
                nodes.append({
                    "id": event_id,
                    "label": event_type,
                    "kind": "Event",
                    "subject": subject,
                    "event_type": event_type,
                })
                event_ids.add(event_id)

            line = source.count("\n", 0, class_match.start()) + 1
            subject_line = source.count("\n", 0, subject_match.start()) + 1
            relation = "PUBLISHES" if class_match.group("base") == "Publisher" else "CONSUMES"
            add_edge(edges, relation, idmap[class_nodes[0]["id"]], event_id, {
                "source_file": source_file,
                "source_location": f"L{line}",
                "subject_location": f"L{subject_line}",
                "confidence": "EXTRACTED",
            })


def named_calls(source, name):
    masked = code_only(source)
    pattern = re.compile(rf"(?<![A-Za-z0-9_$.]){re.escape(name)}\s*\(")
    for match in pattern.finditer(masked):
        open_paren = masked.find("(", match.start(), match.end())
        close_paren = matching_delimiter(masked, open_paren)
        if close_paren is None:
            continue
        yield {
            "args": split_arguments(source[open_paren + 1:close_paren]),
            "start": match.start(),
        }


def call_line_hint(value):
    match = re.fullmatch(r"L(\d+)", value or "")
    return int(match.group(1)) if match else None


def add_http_client_mappings(prepared):
    endpoints = defaultdict(list)
    for item in prepared:
        for node in item["nodes"]:
            if node.get("kind") == "ApiEndpoint":
                key = (node["method"], normalized_path(node["path"]))
                endpoints[key].append(node["id"])

    for item in prepared:
        nodes_by_id = {node["id"]: node for node in item["nodes"]}
        source_cache = {}
        for edge in item["edges"].get("CALLS", []):
            caller = nodes_by_id.get(edge["src"])
            helper = nodes_by_id.get(edge["tgt"])
            if not caller or not helper or not caller.get("source_file"):
                continue
            match = re.fullmatch(r"api(Get|Post|Put|Patch|Delete)\(\)", helper.get("label", ""))
            if not match:
                continue
            method = match.group(1).upper()
            source_file = caller["source_file"]
            if source_file not in source_cache:
                source_path = item["source_root"] / source_file
                source_cache[source_file] = (
                    source_path.read_text(errors="ignore") if source_path.is_file() else ""
                )
            source = source_cache[source_file]
            if not source:
                continue
            line_hint = call_line_hint(edge["props"].get("source_location"))
            calls = list(named_calls(source, helper["label"][:-2]))
            if not calls:
                continue
            call = min(
                calls,
                key=lambda candidate: abs(
                    source.count("\n", 0, candidate["start"]) + 1 - (line_hint or 1)
                ),
            )
            if not call["args"]:
                continue
            path = url_path(call["args"][0])
            if not path:
                continue
            key = (method, normalized_path(path))
            for endpoint_id in endpoints.get(key, []):
                add_edge(item["edges"], "HTTP_REQUEST", edge["src"], endpoint_id, {
                    "method": method,
                    "path": path,
                    "source_file": source_file,
                    "source_location": edge["props"].get("source_location"),
                    "confidence": "EXTRACTED",
                })


def prepare(path):
    g = json.loads(path.read_text())
    svc = g["nodes"][0]["service_name"]
    idmap, nodes, deps = {}, [], {"deps": [], "dev": []}
    by_id = {n["id"]: n for n in g["nodes"]}

    # 1. dependencies from package.json -> Service property; drop config nodes
    for n in g["nodes"]:
        if n.get("source_file") in CONFIG_FILES:
            lbl = n["label"]
            if n["file_type"] == "code" and "@" in lbl[1:]:
                name, ver = lbl.rsplit("@", 1)
                if n["id"].startswith("package_devdependencies_"):
                    deps["dev"].append(f"{name}@{ver}")
                elif n["id"].startswith("package_dependencies_"):
                    deps["deps"].append(f"{name}@{ver}")

    # 2. fold rationale into target
    docs = defaultdict(list)
    for e in g["edges"]:
        if e["relation"] == "rationale_for":
            docs[e["target"]].append(by_id[e["source"]]["label"])

    # 3. build nodes
    for n in g["nodes"]:
        sf = n.get("source_file") or ""
        if sf in CONFIG_FILES or n["file_type"] == "rationale":
            continue
        if n["file_type"] == "concept":                    # external package: global id
            name = n["label"].removeprefix("ref_")
            idmap[n["id"]] = f"ext:{name}"
            nodes.append({"id": f"ext:{name}", "label": name, "kind": "External"})
            continue
        if not sf:                                         # decorator pseudo-nodes (get/post/prop/Session)
            idmap[n["id"]] = f"{svc}:{n['id']}"
            nodes.append({"id": idmap[n["id"]], "label": n["label"], "kind": "External",
                          "service": svc})
            continue
        nid = f"{svc}:{n['id']}"
        idmap[n["id"]] = nid
        props = clean({k: v for k, v in n.items() if k not in ("id", "node_id", "service_name")})
        props.update(id=nid, service=svc, kind="Code",
                     language=LANG.get(pathlib.Path(sf).suffix),
                     deprecated=".old." in sf,
                     doc=" ".join(docs.get(n["id"], [])))
        nodes.append(props)

    # 4. edges: skip rationale/config, remap ids
    edges = defaultdict(list)
    for e in g["edges"]:
        s, t = idmap.get(e["source"]), idmap.get(e["target"])
        if not s or not t or e["relation"] == "rationale_for":
            continue
        props = clean({k: v for k, v in e.items()
                       if k not in ("source", "target", "_src", "_tgt", "relation")})
        edges[e["relation"].upper()].append({"src": s, "tgt": t, "props": props})

    add_express_mappings(path, g, svc, idmap, nodes, edges)
    add_event_mappings(path, g, idmap, nodes, edges)
    return {
        "service": svc,
        "dependencies": deps,
        "nodes": nodes,
        "edges": edges,
        "source_root": path.parent.parent,
    }


def ingest(repo):
    prepared = [prepare(path) for path in find_graphs(repo)]
    add_http_client_mappings(prepared)

    from dotenv import load_dotenv
    load_dotenv(pathlib.Path(__file__).resolve().parents[1] / ".env")
    uri = os.getenv("NEO4J_URI", "bolt://100.54.116.15:7687")
    user = os.getenv("NEO4J_USER", "neo4j")
    password = os.environ.get("NEO4J_PASSWORD") or os.environ.get("GRAPH_PASSWORD", "sewers-appeal-chairpersons")
    if not password:
        raise RuntimeError("Set NEO4J_PASSWORD or GRAPH_PASSWORD before ingesting the graph.")
    database = os.getenv("NEO4J_DATABASE", "neo4j")

    driver = GraphDatabase.driver(uri, auth=(user, password))
    try:
        with driver.session(database=database) as session:
            session.run("CREATE CONSTRAINT node_id IF NOT EXISTS FOR (n:Node) REQUIRE n.id IS UNIQUE")
            for item in prepared:
                dependencies = item["dependencies"]
                session.run(
                    "MERGE (s:Service {name:$n}) "
                    "SET s.dependencies=$d, s.dev_dependencies=$v",
                    n=item["service"],
                    d=dependencies["deps"],
                    v=dependencies["dev"],
                )
                session.run(
                    "UNWIND $rows AS r MERGE (n:Node {id:r.id}) SET n += r",
                    rows=item["nodes"],
                )
                session.run(
                    """MATCH (n:Node {service:$svc, kind:'Code'}), (s:Service {name:$svc})
                       MERGE (n)-[:BELONGS_TO]->(s)""",
                    svc=item["service"],
                )
                for relation, rows in item["edges"].items():
                    session.run(
                        f"""UNWIND $rows AS r
                            MATCH (a:Node {{id:r.src}}), (b:Node {{id:r.tgt}})
                            MERGE (a)-[x:{relation}]->(b) SET x += r.props""",
                        rows=rows,
                    )
            session.run(
                "MATCH (n:Node {kind:'External'}) WHERE NOT (n)--() DETACH DELETE n"
            )
    finally:
        driver.close()


if __name__ == "__main__":
    repo = pathlib.Path(__file__).resolve().parent / "microservices-typescript"
    ingest(repo)