"""Targeted checks of the executable DF94 presales workflow."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from ops_engine import OpsEngine


class OperationsTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "operations.sqlite"
        self.engine = OpsEngine(self.path)

    @staticmethod
    def find(state, ident):
        return next(item for item in state["orders"] if item["id"] == ident)

    def test_sample_reconciles_and_runs_before_review(self):
        state = self.engine.load_sample()
        self.assertEqual({"sap", "crm"}, {source["kind"] for source in state["sources"]})
        self.assertEqual(17, state["totals"]["new"])
        self.assertEqual(15, state["totals"]["aliases"])
        original = self.find(state, "SAP-2012")
        self.assertEqual("000000014", original["raw"]["EQUNR"])
        self.assertEqual("DOOR-N-014", original["asset"])
        self.assertEqual({}, original["fields"])
        self.assertEqual(state, self.engine.load_sample())

        state = self.engine.run(state["revision"])
        self.assertEqual(6, state["totals"]["ready"])
        self.assertEqual(10, state["totals"]["exception"])
        self.assertEqual(1, state["totals"]["closed"])
        self.assertIn("6 ready · 10 exceptions · 1 closed in source", state["audit"][0]["reason"])
        self.assertEqual(3, state["totals"]["urgent"])
        door = self.find(state, "SAP-2012")
        self.assertEqual("exception", door["status"])
        self.assertEqual(["CRM-1008"], [item["id"] for item in door["candidates"]])
        self.assertTrue({"source", "equipment", "location", "team", "provider", "work_order"}
                        <= {entity["type"] for entity in door["entities"]})

        state = self.engine.act("link", ["SAP-2012"], state["revision"],
                                "Compared both reports.", candidate="CRM-1008")
        self.assertEqual("CRM-1008", self.find(state, "SAP-2012")["review"]["candidate"])
        self.assertEqual(state, OpsEngine(self.path).state())

    def test_bulk_guard_is_atomic_and_rejects_stale_revision(self):
        initial = self.engine.load_sample()["revision"]
        state = self.engine.run(initial)
        with self.assertRaisesRegex(ValueError, "workspace changed"):
            self.engine.run(initial)
        with self.assertRaisesRegex(ValueError, "held"):
            self.engine.act("dispatch", ["SAP-2011", "SAP-2015"], state["revision"])
        self.assertEqual(state, self.engine.state())
        state = self.engine.act("dispatch", ["SAP-2011", "SAP-2021"], state["revision"])
        self.assertEqual(2, state["totals"]["dispatched"])
        self.assertEqual(["SAP-2011", "SAP-2021"], state["audit"][0]["ids"])
        self.assertEqual("Demo Electrical North", self.find(state, "SAP-2011")["review"]["provider"])

    def test_urgent_signals_override_lower_source_codes(self):
        state = self.engine.run(self.engine.load_sample()["revision"])
        for ident in ("SAP-2015", "SAP-2023", "CRM-1023"):
            with self.subTest(ident=ident):
                item = self.find(state, ident)
                self.assertEqual("P1", item["priority"])
                self.assertEqual("exception", item["status"])
                self.assertEqual([], item["provider_options"])
                self.assertIsNone(item["provider"])
                self.assertIn("triggers P1 escalation", item["fields"]["priority"]["reason"])
        with self.assertRaisesRegex(ValueError, "unresolved"):
            self.engine.act("assign", ["SAP-2023"], state["revision"], "Manual", provider="Demo Electrical North")
        finished = self.engine.act("escalate", ["SAP-2023"], state["revision"], "Contacted the duty supervisor offline.")
        self.assertEqual("escalated", self.find(finished, "SAP-2023")["status"])
        self.assertIsNone(self.find(finished, "SAP-2023")["review"]["provider"])

    def test_explicit_electrical_hazards_are_held_even_when_intake_says_p3(self):
        extract = (
            "QMNUM,RECEIVED_AT,WERK,QMTXT,EQUNR,TPLNR,PRIOK\n"
            "NEW-1,2026-11-28T08:00:00+01:00,DEMO-CAMPUS,Exposed live wire near flickering lighting,EQ-N-018,NORTH-LOBBY,3\n"
            "NEW-2,2026-11-28T08:10:00+01:00,DEMO-CAMPUS,Funken am Schaltschrank und Licht flackert,EQ-N-031,NORTH-SERVICE,3\n"
        )
        imported = self.engine.import_csv("sap", "electrical.csv", extract)
        state = self.engine.run(imported["revision"])
        for order in state["orders"]:
            self.assertEqual(("exception", "P1", None),
                             (order["status"], order["priority"], order["provider"]))
            self.assertEqual([], order["provider_options"])

    def test_upload_is_input_and_provider_choices_are_guarded(self):
        csv_text = (
            "caseNumber,createdAt,site,description,assetId,severity\n"
            "UPLOAD-1,2026-11-25T10:01:00+01:00,DEMO-CAMPUS,Tap dripping in south lobby,south-tap-11,P3\n"
            "UPLOAD-2,2026-11-25T10:02:00+01:00,DEMO-CAMPUS,Light flickering in north lobby,EQ-X,P3\n"
            "UPLOAD-3,2026-11-25T10:03:00+01:00,DEMO-CAMPUS,Inspect switchboard,north-cabinet-51,01\n"
        )
        state = self.engine.import_csv("crm", "new_extract.csv", csv_text)
        self.assertEqual(3, state["totals"]["orders"])
        self.assertEqual("new_extract.csv", state["sources"][0]["name"])
        state = self.engine.run(state["revision"])
        choices = self.find(state, "CRM-UPLOAD-1")["provider_options"]
        self.assertEqual(["Demo Plumbing A", "Demo Plumbing B"], choices)
        self.assertEqual([], self.find(state, "CRM-UPLOAD-2")["provider_options"])
        urgent = self.find(state, "CRM-UPLOAD-3")
        self.assertEqual("P1", urgent["priority"])
        self.assertIn("01", urgent["fields"]["priority"]["reason"])
        with self.assertRaisesRegex(ValueError, "eligible"):
            self.engine.act("assign", ["CRM-UPLOAD-1"], state["revision"], "Confirmed", provider="Wrong supplier")
        state = self.engine.act("assign", ["CRM-UPLOAD-1"], state["revision"], "Operator selected supplier", provider=choices[1])
        self.assertEqual(choices[1], self.find(state, "CRM-UPLOAD-1")["provider"])
        with self.assertRaisesRegex(ValueError, "different"):
            self.engine.import_csv("crm", "conflict.csv", csv_text.replace("Tap dripping", "Pipe leaking"))
        self.assertEqual(state, self.engine.state())
