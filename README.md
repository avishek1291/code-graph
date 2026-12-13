# Code Graph

Code Graph builds and queries a static graph of a microservices codebase. Graphify
produces service-level `graph.json` files, `ingest-graph.py` loads the TypeScript
service graphs into Neo4j, and `chat-backend.py` provides an interactive
LangGraph/Groq assistant that queries Neo4j through MCP tools.

The graph is static source-code evidence, not a runtime trace. In particular,
`CALLS` relationships can be incomplete, especially for TypeScript.

## Neo4j graph screenshot

Example graph visualization of the `tickets` service and its related code nodes:

![Neo4j graph visualization of the tickets service](./assets/neo4j-database.png)

## Repository contents

| File or directory | Purpose |
| --- | --- |
| `chat-backend.py` | Interactive LangGraph chat client; starts the MCP tool server automatically. |
| `graph_tools.py` | Read-only Neo4j query tools exposed over MCP stdio. |
| `ingest-graph.py` | Ingests existing Graphify JSON for `microservices-typescript` and adds API, event, and HTTP-client relationships. |
| `knowledge.py` | Generates `graphify-out/graph.json` files for services in a workspace. By default, it scans `event-driven-microservices-ecosystem`. |
| `requirements.txt` | Python dependencies for graph generation, Neo4j access, MCP, LangGraph, and Groq. |
| `tests/` | Unit tests for error-log normalization and graph ingestion. |
| `microservices-typescript/` | TypeScript services and their generated Graphify output. |
| `event-driven-microservices-ecosystem/` | Python event-driven services and generated Graphify output. |

## Requirements

- Python with the packages in `requirements.txt`.
- A reachable Neo4j database.
- A Groq API key for the chat model.

The Python scripts load `.env` from the workspace directory one level above
`code-graph/`. Create that file there; do not commit credentials:

```dotenv
GROQ_API_KEY=your-groq-api-key
NEO4J_URI=bolt://localhost:7687
NEO4J_USER=neo4j
NEO4J_PASSWORD=your-neo4j-password
NEO4J_DATABASE=neo4j
```

`GRAPH_PASSWORD` can be used instead of `NEO4J_PASSWORD`. `REPO_ROOT` is optional;
set it to the directory containing the service folders if source code is not stored
on the Neo4j nodes. For the TypeScript services, that is typically the
`microservices-typescript/` directory.

## Install

From the `code-graph/` directory:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

If PowerShell blocks activation, use the Python executable in `.venv\Scripts`
directly, or activate the environment using your normal Python workflow.

## Generate and ingest graphs

`knowledge.py` writes Graphify output beneath each discovered service directory.
Its default workspace is `event-driven-microservices-ecosystem/`:

```powershell
python knowledge.py
```

To generate output for another workspace, pass its path:

```powershell
python knowledge.py .\microservices-typescript
```

`ingest-graph.py` ingests the existing Graphify JSON files under
`microservices-typescript/` into Neo4j. Generate those files first if they are
missing, then run:

```powershell
python ingest-graph.py
```

The ingester also derives Express route mappings, event relationships, and HTTP
client relationships from the service source. Ensure Neo4j is running and the
credentials above are configured before ingestion.

## Run the chat backend

From `code-graph/`, after configuring `.env` and ingesting the graph:

```powershell
python chat-backend.py
```

The client starts an interactive prompt. Ask questions about services, symbols,
routes, dependencies, events, or pasted error logs. Use `Ctrl+C` to exit. You do
not need to start `graph_tools.py` separately; the chat client launches it as an
MCP stdio subprocess using the same Python interpreter.

To run the MCP server separately under an MCP host:

```powershell
python graph_tools.py
```

To print its advertised tool schemas instead:

```powershell
python graph_tools.py show
```

## How the tools work

The chat model receives the MCP tool schemas and may request a tool call. LangGraph's
`ToolNode` executes the requested `graph_tools.py` function; the result is added to
the conversation and sent back to the model. The model can then answer or request
another tool. Queries use Neo4j read-only sessions.

Available tools include:

- **Orient:** `graph_schema`, `service_info`
- **Find and inspect code:** `find_symbol`, `file_outline`, `get_symbol`, `class_methods`
- **Trace routes and relationships:** `api_flows`, `event_flows`, `callers_of`,
  `callees_of`, `importers_of`, `file_dependencies`, `impact_of`, `find_path`
- **Architecture and maintenance:** `services_using_package`,
  `unreferenced_candidates`, `find_todos`
- **Error logs:** `normalize_error_log` extracts exception details and the first
  application stack frame from pasted CloudWatch JSON or a Node.js stack trace.
- **Advanced queries:** `run_cypher` accepts read-only Cypher and limits results.

`normalize_error_log` does **not** connect to AWS or fetch CloudWatch logs; paste
the log into the chat. It normalizes the log so the model can use the reported
file and line to inspect the code graph. For error investigations, the assistant
uses `api_flows` when it needs to identify the matching route.

The chat limits each user turn to five tool results to prevent unbounded tool
loops, and calls `service_info` at most once per turn. After an error log is
normalized and a matching API route is found, the assistant stops further
investigation and summarizes the evidence. If Groq returns an invalid tool call
during final summarization, the backend falls back to displaying collected tool
evidence rather than failing the turn.

## Example: CloudWatch error summary

For example, a user can paste this structured log:

```json
{"timestamp":"2026-12-13T13:14:22.481Z","level":"ERROR","service":"orders","requestId":"cw-test-001","method":"POST","path":"/api/orders","message":"Failed to fetch ticket","error":{"name":"MongoServerSelectionError","message":"Server selection timed out after 30000 ms","stack":"MongoServerSelectionError: Server selection timed out after 30000 ms\n    at ... (node_modules/mongodb/...)\n    at async /app/src/routes/new.ts:34:20"}}
```

After normalizing the log and inspecting the route, an evidence-based response
should be structured like this:

### What the logs tell us

- The failed request was `POST /api/orders` in the `orders` service.
- The application frame is `/app/src/routes/new.ts:34:20`.
- The exception is `MongoServerSelectionError`: MongoDB did not select a suitable
  server within 30 seconds.

### What the code is doing at that point

The route is implemented in
[`microservices-typescript/orders/src/routes/new.ts`](./microservices-typescript/orders/src/routes/new.ts).
At line 34, it awaits `Ticket.findById(ticketId)` to read the ticket from MongoDB.

### Likely cause and uncertainty

The timeout points to a MongoDB server-selection problem during that query. Common
possibilities include network or DNS reachability, replica-set/topology or URI
configuration, TLS, or database availability. The error alone does not identify
which one, and it does not prove that the route code is correct or that MongoDB
was completely unreachable.

### What to check next

1. Check MongoDB health and its logs around the request timestamp.
2. Verify the orders service's MongoDB URI and deployment configuration without
   printing credentials.
3. Check DNS, TLS, replica-set settings, and network access from the orders
   service to MongoDB.
4. Review connection-pool and server-selection metrics if the issue occurs under
   load.
5. Consider retries only if the failure is confirmed to be transient.

### Bottom line

The request reached the ticket lookup, but the MongoDB driver timed out while
selecting a server. Investigate MongoDB reachability and connection/topology
configuration first; confirm the underlying cause with database and service
telemetry.

**Evidence:** `src/routes/new.ts:34` contains the ticket lookup; the exception
message reports a 30-second MongoDB server-selection timeout.

## Tests

From `code-graph/`:

```powershell
python -m unittest discover -s tests
```
