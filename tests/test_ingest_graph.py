import importlib.util
import unittest
from pathlib import Path


CODE_GRAPH = Path(__file__).resolve().parents[1]
SCRIPT = CODE_GRAPH / "ingest-graph.py"
SPEC = importlib.util.spec_from_file_location("ingest_graph", SCRIPT)
ingest_graph = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ingest_graph)


class HttpMappingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        repo = CODE_GRAPH / "microservices-typescript"
        cls.prepared = [
            ingest_graph.prepare(path)
            for path in ingest_graph.find_graphs(repo)
        ]
        ingest_graph.add_http_client_mappings(cls.prepared)
        cls.by_service = {item["service"]: item for item in cls.prepared}

    def test_post_ticket_endpoint_calls_ticket_build(self):
        tickets = self.by_service["tickets"]
        endpoint = next(
            node for node in tickets["nodes"]
            if node.get("kind") == "ApiEndpoint"
            and node.get("method") == "POST"
            and node.get("path") == "/api/tickets"
        )
        calls = [
            edge for edge in tickets["edges"]["CALLS"]
            if edge["src"] == endpoint["id"]
        ]
        self.assertTrue(any(edge["tgt"].endswith("_ticketmodel_build") for edge in calls))
        self.assertTrue(any(
            edge["tgt"].endswith("_ticketcreatedpublisher")
            for edge in calls
        ))

    def test_create_ticket_maps_to_post_ticket_endpoint(self):
        perf_tests = self.by_service["perf-tests"]
        client = next(
            node for node in perf_tests["nodes"]
            if node.get("label") == "createTicket()"
        )
        endpoint_ids = {
            edge["tgt"] for edge in perf_tests["edges"]["HTTP_REQUEST"]
            if edge["src"] == client["id"]
            and edge["props"]["method"] == "POST"
        }
        endpoint = next(
            node for node in self.by_service["tickets"]["nodes"]
            if node.get("kind") == "ApiEndpoint"
            and node.get("path") == "/api/tickets"
            and node.get("method") == "POST"
        )
        self.assertIn(endpoint["id"], endpoint_ids)
        self.assertEqual(client["source_file"], "src/lib/tickets.js")

    def test_ticket_app_mounts_its_router(self):
        tickets = self.by_service["tickets"]
        self.assertTrue(tickets["edges"].get("MOUNTS"))
        self.assertTrue(tickets["edges"].get("EXPOSES"))
        self.assertTrue(tickets["edges"].get("IMPLEMENTED_IN"))

    def test_ticket_created_event_links_publisher_and_registered_consumer(self):
        event_id = "event:TicketCreated"
        tickets = self.by_service["tickets"]
        orders = self.by_service["orders"]

        publisher = next(
            node for node in tickets["nodes"]
            if node.get("label") == "TicketCreatedPublisher"
        )
        self.assertTrue(any(
            edge["src"] == publisher["id"] and edge["tgt"] == event_id
            for edge in tickets["edges"]["PUBLISHES"]
        ))

        consumer = next(
            node for node in orders["nodes"]
            if node.get("label") == "TicketCreatedListener"
        )
        self.assertTrue(any(
            edge["src"] == consumer["id"] and edge["tgt"] == event_id
            for edge in orders["edges"]["CONSUMES"]
        ))
        self.assertTrue(any(
            edge["tgt"] == consumer["id"]
            for edge in orders["edges"]["CALLS"]
        ))


if __name__ == "__main__":
    unittest.main()
