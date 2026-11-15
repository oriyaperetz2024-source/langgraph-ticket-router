import json
from pathlib import Path
import unittest


class TicketRouterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        notebook_path = Path(__file__).resolve().parents[1] / "ticket_router.ipynb"
        notebook = json.loads(notebook_path.read_text(encoding="utf-8"))
        cls.namespace = {}
        for cell in notebook["cells"][1:3]:
            exec("".join(cell["source"]), cls.namespace)

    def test_both_routes_accumulate_history(self):
        for ticket, category, node in [
            ("I was charged twice.", "billing", "handle_billing"),
            ("The app crashes at login.", "technical", "handle_technical"),
        ]:
            with self.subTest(category=category):
                result = self.namespace["ticket_router"].invoke(
                    {"ticket": ticket, "history": []}
                )
                self.assertEqual(result["category"], category)
                self.assertEqual(result["history"], ["classify_ticket", node])
                self.assertTrue(result["reply"])

    def test_existing_history_is_preserved(self):
        result = self.namespace["ticket_router"].invoke(
            {"ticket": "Please refund my payment.", "history": ["received"]}
        )
        self.assertEqual(
            result["history"], ["received", "classify_ticket", "handle_billing"]
        )

    def test_graph_can_generate_mermaid(self):
        mermaid = self.namespace["ticket_router"].get_graph().draw_mermaid()
        self.assertIn("handle_billing", mermaid)
        self.assertIn("handle_technical", mermaid)


if __name__ == "__main__":
    unittest.main()
