import importlib.util
import json
import unittest
from pathlib import Path


CODE_GRAPH = Path(__file__).resolve().parents[1]
SCRIPT = CODE_GRAPH / "graph_tools.py"
SPEC = importlib.util.spec_from_file_location("graph_tools", SCRIPT)
graph_tools = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(graph_tools)


class ErrorLogNormalizationTests(unittest.TestCase):
    def test_extracts_first_application_frame_from_cloudwatch_json(self):
        error_log = json.dumps({
            "level": "ERROR",
            "service": "orders",
            "requestId": "cw-test-001",
            "method": "POST",
            "path": "/api/orders",
            "message": "Unhandled error while creating order",
            "error": {
                "name": "MongoServerError",
                "message": "simulated database failure",
                "stack": (
                    "MongoServerError: simulated database failure\n"
                    "    at Collection.findOne (node_modules/mongodb/lib/collection.js:1:2)\n"
                    "    at async /app/src/routes/new.ts:34:5"
                ),
            },
        })

        result = graph_tools._normalize_error_log(error_log)

        self.assertEqual(result["event"]["service"], "orders")
        self.assertEqual(result["event"]["request_id"], "cw-test-001")
        self.assertIn("Unhandled error while creating order", result["summary"])
        self.assertEqual(result["exception"]["name"], "MongoServerError")
        self.assertEqual(
            result["application_frame"],
            {
                "function": None,
                "file": "/app/src/routes/new.ts",
                "line": 34,
                "column": 5,
                "is_async": True,
                "is_application_frame": True,
            },
        )
        self.assertTrue(any("does not name its function" in warning for warning in result["warnings"]))

    def test_parses_named_frame_and_redacts_credentials(self):
        error_log = (
            "MongoServerError: Authentication failed for "
            "mongodb://dbuser:secret-value@db.example/orders\n"
            "    at async createOrder (/app/src/routes/new.ts:34:5)"
        )

        result = graph_tools._normalize_error_log(error_log)

        self.assertEqual(result["exception"]["name"], "MongoServerError")
        self.assertIn("<redacted>", result["exception"]["message"])
        self.assertNotIn("secret-value", result["exception"]["message"])
        self.assertEqual(result["application_frame"]["function"], "createOrder")
        self.assertEqual(result["application_frame"]["line"], 34)

    def test_reports_when_no_stack_location_is_available(self):
        result = graph_tools._normalize_error_log("Database request failed")

        self.assertIsNone(result["application_frame"])
        self.assertIn("No parseable Node.js stack frames", result["warnings"][0])


if __name__ == "__main__":
    unittest.main()
