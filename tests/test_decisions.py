"""Validate concrete source-backed decisions and case-specific degradation."""
from service.domain import decisions
from tests.test_cycle import EvidenceCase


class SharedDecisionTests(EvidenceCase):
    def test_validation_rejects_bad_fixture_document(self):
        with self.assertRaises(ValueError):
            decisions.validate(self.sample["initial"]["rows"][-1]["record"])

    def test_foreign_question_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            decisions.query(self.sample["request"]["query"] | {"secret": "not-a-question"})

    def test_issued_quotes_are_exact_indexed_text(self):
        self.seed()
        result = self.find()
        originals = {entry["document"]: entry["record"] for entry in self.sample["initial"]["rows"]}
        self.assertEqual(result["decision"], self.sample["first"])
        self.assertTrue(result["citations"])
        for citation in result["citations"]:
            with self.subTest(document=citation["document"]):
                self.assertEqual(citation["quotation"], originals[citation["document"]]["quotation"])
                self.assertEqual(len(citation["reference"]), 64)
                self.assertEqual(citation["edition"], "morning-edition")

    def test_business_constraints_cannot_be_replaced_with_keywords(self):
        self.seed()
        value = self.find(words="unrelated lexical wording")
        self.assertEqual(value["decision"], self.sample["first"])
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        current = self.find(words="unrelated lexical wording")
        self.assertEqual(current["decision"], self.sample["second"])

    def test_first_query_and_follow_up_differ_after_refinement(self):
        self.seed()
        request = self.sample["request"]
        result = self.call("compare-evidence-questions", request | {"against": request["query"] | self.sample["changes"]})
        self.assertNotEqual(result["first"], result["second"])


class TileCoverageTests(EvidenceCase):
    def test_adjacent_rectangles_have_no_overlap(self):
        rows = [{"x": [10, 16], "y": [20, 25]}, {"x": [16, 22], "y": [20, 25]}]
        self.assertEqual(decisions._measure(rows), 60)
        rows.append({"x": [14, 20], "y": [22, 25]})
        self.assertEqual(decisions._measure(rows), 60)

    def test_outside_zone_reports_observed_rectangles(self):
        self.seed()
        base = self.sample["initial"]["rows"][2]
        damaged = base | {"record": base["record"] | {"x": [35, 41]}}
        self.patch("out-of-bounds", [damaged])
        metrics = self.find()["decision"]["diagnostic"]
        self.assertEqual(metrics["observed"]["out_of_zone"], 1)
        self.assertEqual(metrics["failed"], ["scope_inside_zone"])

    def test_subset_language_permissions_cannot_be_borrowed_from_neighbors(self):
        self.seed()
        guide = self.find(language="fr")
        self.assertEqual(guide["decision"]["state"], "guide_language_unlicensed")
        self.assertEqual(guide["citations"], [])

    def test_same_union_cannot_hide_incorrect_strip_declared_count(self):
        self.seed()
        base = self.sample["initial"]["rows"][2]
        damaged = base | {"record": base["record"] | {"tiles": 29}}
        self.patch("off-by-one-record", [damaged])
        metrics = self.find()["decision"]["diagnostic"]
        self.assertEqual(metrics["observed"]["listed_tiles"], 59)
        self.assertEqual(metrics["observed"]["unique_tiles"], 60)
        self.assertEqual(metrics["failed"], ["strip_count"])
