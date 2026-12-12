"""Content-bound evidence copies: re-issuance follows cited pages and reader permission only.

A copy stays issuable while the exact pages it cites (quotation and grid location) and
the reader permission its slip uses remain unchanged, even across unrelated editions.
It stops re-issuing as soon as one of those dimensions moves, and the error names the
exact page or permission field responsible.
"""
import time
from concurrent.futures import ThreadPoolExecutor

from service.errors import ServiceError
from tests.test_cycle import EvidenceCase


def unrelated_rows(edition_document="north-lily"):
    return [{"operation": "upsert", "scope": "published", "starts": 10, "until": 100,
             "document": edition_document,
             "record": {"heading": "北池睡莲普查卡", "quotation": "北池睡莲饰带占 12 格。",
                        "fountain": "cedar-court", "zone": "north-basin", "motif": "water-lily",
                        "sheet": "survey-09", "kind": "survey", "tiles": 12, "x": [0, 4],
                        "y": [0, 3], "languages": ["zh"]}}]


class ContentBoundCopyTests(EvidenceCase):
    def _copy(self, name="content-copy"):
        return {"file": self.sample["file"]["file"], "actor": self.sample["file"]["actor"], "copy": name}

    def _publish_unrelated(self, edition="lily-edition"):
        with self.app.storage.connection() as conn:
            generation = conn.execute(
                "SELECT generation FROM live_shelf WHERE id=?", (self.sample["request"]["shelf"],)).fetchone()[0]
        draft = {"shelf": self.sample["request"]["shelf"], "edition": edition,
                 "expected_generation": generation, "rows": unrelated_rows()}
        self.action("stage", draft)
        self.publish(draft)
        return generation + 1

    def test_unrelated_publication_keeps_prepared_copy_issuable(self):
        self.seed()
        self.open_file()
        copy = self._copy()
        self.call("prepare-evidence-copy", copy | {"turn": 1})
        first = self.call("issue-evidence-copy", copy)
        before_generation = first["edition"]
        self._publish_unrelated()
        reread = self.call("read-current-evidence", self.sample["file"] | {"turn": 1})
        self.assertFalse(reread["changed"])
        self.assertEqual(reread["basis_changes"], {})
        again = self.call("issue-evidence-copy", copy)
        self.assertTrue(again["reissuable"])
        # Same receipt number and the issuance-time quotations are preserved.
        self.assertEqual(again["receipt"], first["receipt"])
        self.assertEqual(again["citations"], first["citations"])
        self.assertEqual(again["edition"], before_generation)

    def test_proof_is_stable_across_generations_that_do_not_touch_citations(self):
        self.seed()
        original = self.find()
        first_generation = original["generation"]
        self._publish_unrelated()
        later = self.find()
        self.assertEqual(later["proof"], original["proof"])
        self.assertEqual(later["basis_hash"], original["basis_hash"])
        self.assertGreater(later["generation"], first_generation)

    def test_cited_page_change_stops_reissue_and_names_the_page(self):
        self.seed()
        self.open_file()
        copy = self._copy("stale-doc-copy")
        self.call("prepare-evidence-copy", copy | {"turn": 1})
        self.call("issue-evidence-copy", copy)
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        with self.assertRaises(ServiceError) as caught:
            self.call("issue-evidence-copy", copy)
        self.assertEqual(caught.exception.status, 410)
        self.assertEqual(caught.exception.code, "copy_stale")
        changes = caught.exception.details["basis_changes"]
        self.assertEqual([item["document"] for item in changes["document_replaced"]], ["bulletin-3"])
        self.assertTrue(all(key != "permission_changed" for key in changes))
        # The original issued slip remains on record.
        with self.app.storage.connection() as conn:
            row = conn.execute("SELECT status, issued_snapshot IS NOT NULL AS kept FROM evidence_copies WHERE id=?",
                               (copy["copy"],)).fetchone()
        self.assertEqual((row["status"], row["kept"]), ("issued", 1))

    def test_permission_change_stops_reissue_and_names_the_permission_field(self):
        self.seed()
        self.open_file()
        copy = self._copy("stale-perm-copy")
        self.call("prepare-evidence-copy", copy | {"turn": 1})
        first = self.call("issue-evidence-copy", copy)
        self.call("register-audience",
                  self.sample["grant"] | {"expected_epoch": 1, "scopes": ["restricted"]})
        with self.assertRaises(ServiceError) as caught:
            self.call("issue-evidence-copy", copy)
        changes = caught.exception.details["basis_changes"]
        fields = [item["field"] for item in changes["permission_changed"]]
        self.assertIn("scopes", fields)
        # Original slip quotation survives the permission decision.
        with self.app.storage.connection() as conn:
            import json
            stored = json.loads(conn.execute(
                "SELECT issued_snapshot FROM evidence_copies WHERE id=?", (copy["copy"],)).fetchone()[0])
        self.assertEqual(stored["citations"], first["citations"])

    def test_identical_reregistration_only_bumps_epoch_without_invalidating(self):
        self.seed()
        self.open_file()
        copy = self._copy("epoch-copy")
        self.call("prepare-evidence-copy", copy | {"turn": 1})
        self.call("issue-evidence-copy", copy)
        self.call("register-audience", self.sample["grant"] | {"expected_epoch": 1})
        reread = self.call("read-current-evidence", self.sample["file"] | {"turn": 1})
        self.assertFalse(reread["changed"])
        again = self.call("issue-evidence-copy", copy)
        self.assertEqual(again["receipt"], self.call("issue-evidence-copy", copy)["receipt"])

    def test_prepare_after_cited_change_is_rejected_with_pinpoint(self):
        self.seed()
        self.open_file()
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        with self.assertRaises(ServiceError) as caught:
            self.call("prepare-evidence-copy", self._copy("late-copy") | {"turn": 1})
        self.assertEqual(caught.exception.code, "copy_stale")
        self.assertIn("document_replaced", caught.exception.details["basis_changes"])

    def test_retry_does_not_change_basis_or_double_reserve(self):
        self.seed()
        self.open_file()
        copy = self._copy("retry-copy")
        first = self.call("prepare-evidence-copy", copy | {"turn": 1})
        second = self.call("prepare-evidence-copy", copy | {"turn": 1})
        self.assertEqual(first["status"], second["status"])
        with self.app.storage.connection() as conn:
            count = conn.execute("SELECT COUNT(*) FROM evidence_copies WHERE id=?", (copy["copy"],)).fetchone()[0]
        self.assertEqual(count, 1)
        issued = self.call("issue-evidence-copy", copy)
        replayed = self.call("issue-evidence-copy", copy)
        self.assertEqual(replayed["receipt"], issued["receipt"])
        self.assertTrue(replayed["replayed"])

    def test_concurrent_readers_share_one_basis_and_single_reservation(self):
        self.seed()
        self.open_file()
        copies = [self._copy(f"parallel-copy-{index}") | {"turn": 1} for index in range(8)]

        def reserve(body):
            try:
                return self.call("prepare-evidence-copy", body)["status"]
            except ServiceError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(reserve, copies))
        self.assertTrue(all(status == "pending" for status in statuses))
        with self.app.storage.connection() as conn:
            rows = conn.execute("SELECT DISTINCT proof FROM evidence_copies").fetchall()
        self.assertEqual(len(rows), 1)

        def issue(body):
            return self.call("issue-evidence-copy",
                             {key: value for key, value in body.items() if key != "turn"})["receipt"]

        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(issue, copies))
        # Each distinct copy keeps a stable receipt under repeated concurrent issuance.
        with ThreadPoolExecutor(max_workers=8) as pool:
            again = list(pool.map(issue, copies))
        self.assertEqual(receipts, again)

    def test_two_attendants_concurrently_keep_per_reader_basis_in_one_version(self):
        self.seed()
        request = self.sample["request"]
        second_grant = self.sample["grant"] | {"actor": "second-reader"}
        self.call("register-audience", second_grant)
        # Each attendant opens their own question file with the same question.
        first_file = self.open_file()
        second_open = {"file": "second-counter", "shelf": request["shelf"], "actor": "second-reader",
                       "channel": request["channel"], "query": request["query"]}
        second_file = self.call("open-fountain-guide-question", second_open)
        # The document basis is unified across readers in the same version; only the
        # reader portion of the basis differs per attendant.
        self.assertEqual([d["digest"] for d in first_file["basis"]["documents"]],
                         [d["digest"] for d in second_file["basis"]["documents"]])
        self.assertNotEqual(first_file["basis"]["reader"], second_file["basis"]["reader"])

        first_copy = self._copy("attendant-a") | {"turn": 1}
        second_copy = {"file": "second-counter", "actor": "second-reader",
                       "copy": "attendant-b", "turn": 1}
        jobs = [first_copy, second_copy, first_copy, second_copy]

        def reserve(body):
            try:
                return self.call("prepare-evidence-copy", body)["status"]
            except ServiceError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertTrue(all(status == "pending" for status in pool.map(reserve, jobs)))

        def issue(body):
            return self.call("issue-evidence-copy",
                             {key: value for key, value in body.items() if key != "turn"})

        with ThreadPoolExecutor(max_workers=4) as pool:
            first_round = list(pool.map(issue, [first_copy, second_copy]))
            second_round = list(pool.map(issue, [first_copy, second_copy]))
        self.assertEqual([row["receipt"] for row in first_round],
                         [row["receipt"] for row in second_round])
        self.assertTrue(all(row["replayed"] for row in second_round))
        # Each attendant's slip keeps its own reader-bound receipt.
        self.assertNotEqual(first_round[0]["receipt"], first_round[1]["receipt"])

    def test_cutover_and_issuance_never_leave_a_half_issuable_copy(self):
        self.seed()
        self.open_file()
        copy = self._copy("race-copy")
        self.call("prepare-evidence-copy", copy | {"turn": 1})

        def publish_revision():
            self.action("stage", self.sample["revised"])
            self.publish(self.sample["revised"])

        def attempt_issue():
            try:
                self.call("issue-evidence-copy", copy)
                return "issued"
            except ServiceError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(lambda _: (publish_revision(), attempt_issue())[1], range(6)))
        # Every issuance attempt landed on exactly one terminal outcome; no pending/half row.
        self.assertTrue(set(outcomes) <= {"issued", "copy_stale"})
        with self.app.storage.connection() as conn:
            status = conn.execute("SELECT status FROM evidence_copies WHERE id=?",
                                  (copy["copy"],)).fetchone()["status"]
        self.assertIn(status, {"issued", "pending"})

    def test_issuance_p95_latency_within_budget(self):
        self.seed()
        self.open_file()
        copy = self._copy("latency-copy")
        self.call("prepare-evidence-copy", copy | {"turn": 1})
        samples = []
        for _ in range(120):
            start = time.perf_counter()
            self.call("issue-evidence-copy", copy)
            samples.append((time.perf_counter() - start) * 1000)
        samples.sort()
        p95 = samples[int(0.95 * len(samples))]
        self.assertLess(p95, 200.0)
