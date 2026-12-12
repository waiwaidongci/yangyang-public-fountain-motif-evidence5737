"""Upgrade stores written before content-bound copies without losing live copies."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError
from service.scenario import load_steps, play


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "legacy.sqlite3"
        self.sample = json.loads((FIXTURES / "intake.json").read_text(encoding="utf-8"))
        self.steps = load_steps(FIXTURES / "demo.json")

    def _app(self):
        return Application(self.db, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def test_legacy_store_gains_basis_columns_and_keeps_pending_copy_issuable(self):
        app = self._app()
        play(app, self.steps[:9])  # through prepare-evidence-copy (a pending, legacy-shaped copy)
        # Simulate a pre-migration store: drop the new columns by rebuilding the tables
        # through the old layout while preserving the prepared row's identity.
        with app.storage.connection() as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("ALTER TABLE evidence_copies RENAME TO evidence_copies_old")
            db.execute("ALTER TABLE saved_questions RENAME TO saved_questions_old")
            db.execute("""CREATE TABLE saved_questions (
                file TEXT NOT NULL, turn INTEGER NOT NULL, request TEXT NOT NULL, proof TEXT NOT NULL,
                edition TEXT, epoch INTEGER NOT NULL, PRIMARY KEY(file,turn))""")
            db.execute("INSERT INTO saved_questions SELECT file,turn,request,proof,edition,epoch FROM saved_questions_old")
            db.execute("""CREATE TABLE evidence_copies (
                id TEXT PRIMARY KEY, file TEXT NOT NULL, turn INTEGER NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','issued','withdrawn')), proof TEXT NOT NULL,
                FOREIGN KEY(file,turn) REFERENCES saved_questions(file,turn))""")
            db.execute("INSERT INTO evidence_copies SELECT id,file,turn,status,proof FROM evidence_copies_old")
            db.execute("DROP TABLE evidence_copies_old")
            db.execute("DROP TABLE saved_questions_old")
            db.execute("PRAGMA foreign_keys=ON")
        # Reopening runs the migration against the legacy layout.
        migrated = self._app()
        with migrated.storage.connection() as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(evidence_copies)")}
        self.assertIn("basis", columns)
        self.assertIn("issued_snapshot", columns)
        # The legacy prepared copy cannot be backfilled (no stored basis existed), but it
        # still issues because its legacy proof matches the unchanged live answer.
        result = migrated.dispatch("issue-evidence-copy", self.sample["handoff"])[0]
        self.assertEqual(result["status"], "issued")
        self.assertTrue(result["receipt"])

    def test_legacy_copy_goes_stale_after_a_real_cited_change(self):
        app = self._app()
        play(app, self.steps[:9])
        with app.storage.connection() as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("ALTER TABLE evidence_copies RENAME TO evidence_copies_old")
            db.execute("ALTER TABLE saved_questions RENAME TO saved_questions_old")
            db.execute("""CREATE TABLE saved_questions (
                file TEXT NOT NULL, turn INTEGER NOT NULL, request TEXT NOT NULL, proof TEXT NOT NULL,
                edition TEXT, epoch INTEGER NOT NULL, PRIMARY KEY(file,turn))""")
            db.execute("INSERT INTO saved_questions SELECT file,turn,request,proof,edition,epoch FROM saved_questions_old")
            db.execute("""CREATE TABLE evidence_copies (
                id TEXT PRIMARY KEY, file TEXT NOT NULL, turn INTEGER NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','issued','withdrawn')), proof TEXT NOT NULL,
                FOREIGN KEY(file,turn) REFERENCES saved_questions(file,turn))""")
            db.execute("INSERT INTO evidence_copies SELECT id,file,turn,status,proof FROM evidence_copies_old")
            db.execute("DROP TABLE evidence_copies_old")
            db.execute("DROP TABLE saved_questions_old")
            db.execute("PRAGMA foreign_keys=ON")
        migrated = self._app()
        revised = self.sample["revised"]
        migrated.dispatch("stage-fountain-survey-edition", revised)
        migrated.dispatch("publish-fountain-survey-edition",
                          {key: revised[key] for key in ("shelf", "edition", "expected_generation")})
        with self.assertRaises(ServiceError) as caught:
            migrated.dispatch("issue-evidence-copy", self.sample["handoff"])
        self.assertEqual(caught.exception.code, "copy_stale")


if __name__ == "__main__":
    unittest.main()
