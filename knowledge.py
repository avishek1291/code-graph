from __future__ import annotations

import argparse
import ast
import inspect
import json
from pathlib import Path
from typing import Any

import networkx as nx
from networkx.readwrite import json_graph

TEST_DIRECTORY_NAMES = {"test", "tests", "__test__", "__tests__"}
GRAPHIFY_TEST_EXCLUDES = [f"{name}/" for name in sorted(TEST_DIRECTORY_NAMES)]

try:
    import graphify.detect as g_detect
except ImportError:
    g_detect = None

try:
    import graphify.build as g_build
except ImportError:
    g_build = None

try:
    import graphify.cluster as g_cluster
except ImportError:
    g_cluster = None

try:
    import graphify.export as g_export
except ImportError:
    g_export = None


def discover_service_repos(workspace_dir: Path) -> list[Path]:
    """Discover service directories under a workspace."""
    workspace_dir = workspace_dir.resolve()
    candidates: list[Path] = []

    services_dir = workspace_dir / "services"
    if services_dir.is_dir():
        candidates.extend(
            path
            for path in sorted(services_dir.iterdir())
            if path.is_dir()
            and not path.name.startswith(".")
            and "graphify-out" not in path.name
        )

    if not candidates:
        for path in sorted(workspace_dir.rglob("*")):
            if not path.is_dir() or "graphify-out" in path.parts:
                continue
            if (path / "app").is_dir() or (path / "src").is_dir():
                candidates.append(path)

    unique: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(resolved)
    return unique


def make_service_key(service_dir: Path, workspace_dir: Path) -> str:
    """Create a stable service name relative to the workspace."""
    service_dir = service_dir.resolve()
    workspace_dir = workspace_dir.resolve()
    try:
        relative = service_dir.relative_to(workspace_dir)
    except ValueError:
        return service_dir.name

    if len(relative.parts) > 1 and relative.parts[0].lower() == "services":
        return relative.parts[1]
    return relative.parts[0]


def _call_with_supported_kwargs(func: Any, *args: Any, **candidates: Any) -> Any:
    """Call a helper passing only keyword arguments accepted by its signature."""
    sig = inspect.signature(func)
    accepted = {
        key: value
        for key, value in candidates.items()
        if key in sig.parameters
    }
    return func(*args, **accepted)


def extract_python_ast(
    paths: Any,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Extract Python modules, classes, functions, imports, and call relationships."""
    records: list[dict[str, Any]] = []

    def qualify_function(tree: ast.AST, module_name: str, node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        for class_node in ast.walk(tree):
            if not isinstance(class_node, ast.ClassDef):
                continue
            if any(
                child is node
                for child in ast.iter_child_nodes(class_node)
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            ):
                return f"{module_name}.{class_node.name}.{node.name}"
        return f"{module_name}.{node.name}"

    for item in paths:
        path = Path(item)
        if path.suffix.lower() != ".py":
            continue

        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue

        try:
            relative_path = path.resolve().relative_to(root.resolve()).as_posix()
        except (AttributeError, ValueError):
            relative_path = path.as_posix()

        module_name = relative_path[:-3].replace("/", ".").replace("\\", ".")
        records.append({
            "kind": "module",
            "name": module_name,
            "path": relative_path,
        })

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                names = []

            if names:
                records.append({
                    "kind": "import",
                    "name": ",".join(name for name in names if name),
                    "path": relative_path,
                })
            elif isinstance(node, ast.ClassDef):
                records.append({
                    "kind": "class",
                    "name": f"{module_name}.{node.name}",
                    "path": relative_path,
                    "line": node.lineno,
                })
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                records.append({
                    "kind": "function",
                    "name": qualify_function(tree, module_name, node),
                    "path": relative_path,
                    "line": node.lineno,
                })

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function_name = qualify_function(tree, module_name, node)

                for child in ast.walk(node):
                    if not isinstance(child, ast.Call):
                        continue

                    callee = ast.unparse(child.func)
                    if not callee:
                        continue
                    if callee.startswith(("self.", "cls.")):
                        _, method_name = callee.split(".", 1)
                        class_prefix = function_name.rsplit(".", 1)[0]
                        callee = f"{class_prefix}.{method_name}"

                    records.append({
                        "kind": "call",
                        "caller": function_name,
                        "callee": callee,
                        "path": relative_path,
                        "line": getattr(child, "lineno", node.lineno),
                    })

    return records


def build_python_ast_graph(
    records: Any,
    root: Path | None = None,
    directed: bool = True,
) -> nx.DiGraph:
    """Build a NetworkX graph from extracted Python AST records."""
    graph = nx.DiGraph() if directed else nx.Graph()

    if isinstance(records, dict):
        records = [records]
    elif isinstance(records, nx.DiGraph):
        return records

    if not isinstance(records, (list, tuple)):
        return graph

    record_sets: list[dict[str, Any]] = []
    for item in records:
        if isinstance(item, list):
            record_sets.extend(record for record in item if isinstance(record, dict))
        elif isinstance(item, dict):
            record_sets.append(item)

    for record in record_sets:
        if record["kind"] == "call":
            caller = record["caller"]
            callee = record["callee"]
            graph.add_node(
                caller,
                type="function",
                path=record["path"],
            )
            graph.add_node(
                callee,
                type="call",
                path=record["path"],
                line=record["line"],
            )
            graph.add_edge(caller, callee, relation="calls")
            continue

        node_id = record["name"]
        graph.add_node(
            node_id,
            type=record["kind"],
            **{
                key: value
                for key, value in record.items()
                if key not in {"name", "kind"}
            },
        )

        if record["kind"] != "module":
            module_name = record["name"].rsplit(".", 1)[0]
            if module_name in graph:
                graph.add_edge(module_name, node_id, relation="contains")

    return graph


def find_extraction_and_build_callables() -> tuple[Any | None, Any | None]:
    """Locate Graphify extract/build helpers, with Python AST fallbacks."""
    extract_fn = None
    build_fn = None

    candidate_modules = ["ast_extract", "extract", "code_extract", "build", "graph"]
    for mod_name in candidate_modules:
        try:
            mod = __import__(f"graphify.{mod_name}", fromlist=["*"])
        except ImportError:
            continue

        for attr_name in dir(mod):
            if attr_name.startswith("_"):
                continue
            obj = getattr(mod, attr_name)
            if not callable(obj):
                continue

            lower = attr_name.lower()
            if extract_fn is None and ("extract" in lower or "ast" in lower):
                if "semantic" not in lower:
                    extract_fn = obj
            if build_fn is None and ("build_graph" in lower or lower == "build"):
                build_fn = obj

    return extract_fn or extract_python_ast, build_fn or build_python_ast_graph


def run_cluster_stage(
    graph: nx.DiGraph,
    resolution: float = 1.0,
) -> tuple[nx.DiGraph, Any]:
    """Run Graphify clustering when it is available."""
    if g_cluster is None:
        return graph, None

    for fn_name in ("cluster", "run_cluster", "detect_communities"):
        fn = getattr(g_cluster, fn_name, None)
        if callable(fn):
            result = _call_with_supported_kwargs(
                fn,
                graph,
                resolution=resolution,
            )
            if isinstance(result, nx.DiGraph):
                return result, None
            if isinstance(result, tuple) and len(result) >= 1:
                if isinstance(result[0], nx.DiGraph):
                    return result[0], result[1:] if len(result) > 1 else None
            return graph, result

    return graph, None


def export_service_graph(
    graph: nx.DiGraph,
    out_dir: Path,
    cluster_info: Any = None,
) -> Path:
    """Export graph.json, graph.html, and optional Graphify formats."""
    out_dir.mkdir(parents=True, exist_ok=True)
    graph_json_path = out_dir / "graph.json"

    payload = json_graph.node_link_data(graph)
    if cluster_info is not None:
        payload["clusters_meta"] = cluster_info

    with graph_json_path.open("w", encoding="utf-8") as file:
        json.dump(payload, file, indent=2, default=str)

    graph_html_path = out_dir / "graph.html"
    to_html = getattr(g_export, "to_html", None) if g_export is not None else None
    if not callable(to_html):
        raise RuntimeError("Graphify's HTML exporter is not available.")
    if not isinstance(cluster_info, dict):
        raise RuntimeError("Graphify clustering did not return communities for HTML export.")
    community_labels = {
        community_id: f"Community {community_id}"
        for community_id in cluster_info
    }
    html_written = _call_with_supported_kwargs(
        to_html,
        graph,
        cluster_info,
        str(graph_html_path),
        community_labels=community_labels,
    )
    if not html_written or not graph_html_path.is_file():
        raise RuntimeError(f"Graphify did not generate {graph_html_path}")

    if g_export is not None:
        for fn_name in ("export_graphml", "to_graphml"):
            fn = getattr(g_export, fn_name, None)
            if callable(fn):
                try:
                    _call_with_supported_kwargs(
                        fn,
                        graph,
                        out_dir / "graph.graphml",
                        out_dir=out_dir,
                    )
                except Exception:
                    pass
                break

    return graph_json_path


def process_service_without_cli(
    service_dir: Path,
    service_name: str,
) -> Path | None:
    """Run detection, extraction, graph building, clustering, and export."""
    extract_fn, build_fn = find_extraction_and_build_callables()

    if g_detect is not None:
        detected = _call_with_supported_kwargs(
            g_detect.detect,
            service_dir,
            extra_excludes=GRAPHIFY_TEST_EXCLUDES,
        )
        files_by_kind = (
            detected.get("files")
            if isinstance(detected, dict)
            else None
        )
        if not isinstance(files_by_kind, dict):
            raise TypeError("Graphify detection did not return files grouped by type.")
        code_files = files_by_kind.get("code", [])
    else:
        code_files = [
            str(path)
            for path in sorted(service_dir.rglob("*"))
            if path.is_file()
            and not any(
                part.casefold() in TEST_DIRECTORY_NAMES
                for part in path.parts
            )
            and path.suffix.lower() in {
                ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go"
            }
            and "graphify-out" not in path.parts
        ]

    if not code_files:
        raise RuntimeError(f"No code files found in {service_dir}")

    paths = [Path(path) for path in code_files]
    extraction = _call_with_supported_kwargs(
        extract_fn,
        paths,
        root=service_dir,
    )
    if (
        isinstance(extraction, dict)
        and "nodes" in extraction
        and ("edges" in extraction or "links" in extraction)
        and g_build is not None
        and callable(getattr(g_build, "build_from_json", None))
    ):
        graph = _call_with_supported_kwargs(
            g_build.build_from_json,
            extraction,
            root=service_dir,
            directed=True,
        )
    else:
        graph = _call_with_supported_kwargs(
            build_fn,
            extraction,
            root=service_dir,
            directed=True,
        )

    if not isinstance(graph, nx.DiGraph):
        if isinstance(graph, dict):
            edges_key = "edges" if "edges" in graph else "links"
            graph = json_graph.node_link_graph(graph, edges=edges_key)
        else:
            raise TypeError(
                "Expected DiGraph or node-link dict from build function, "
                f"got {type(graph)}"
            )

    for node_id, attrs in graph.nodes(data=True):
        attrs["service_name"] = service_name
        attrs.setdefault("node_id", str(node_id))

    graph, cluster_info = run_cluster_stage(graph)
    out_dir = service_dir / "graphify-out"
    return export_service_graph(
        graph,
        out_dir=out_dir,
        cluster_info=cluster_info,
    )


def main() -> None:
    default_workspace = (
        Path(__file__).resolve().parent
        / "event-driven-microservices-ecosystem"
    )
    parser = argparse.ArgumentParser(
        description="Generate graph.json files for each service in a workspace."
    )
    parser.add_argument(
        "workspace",
        nargs="?",
        type=Path,
        default=default_workspace,
        help="Workspace directory.",
    )
    args = parser.parse_args()

    workspace_dir = args.workspace.resolve()
    service_dirs = discover_service_repos(workspace_dir)
    if not service_dirs:
        raise RuntimeError(f"No service directories found in {workspace_dir}")

    failures: list[str] = []
    for service_dir in service_dirs:
        service_name = make_service_key(service_dir, workspace_dir)
        try:
            graph_path = process_service_without_cli(service_dir, service_name)
            if graph_path is None or not graph_path.is_file():
                raise RuntimeError("Graph JSON was not created")
        except Exception as exc:
            failures.append(f"{service_name}: {exc}")
            print(f"[{service_name}] Graph build failed: {exc}")
        else:
            print(f"[{service_name}] Saved {graph_path}")

    if failures:
        raise RuntimeError(
            "Graph generation failed for: " + "; ".join(failures)
        )


if __name__ == "__main__":
    main()
