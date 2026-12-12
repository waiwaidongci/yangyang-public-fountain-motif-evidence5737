"""Capture follow-up questions and enforce reviewed handoff state transitions."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import audiences, index, releases


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS question_files (
        id TEXT PRIMARY KEY, shelf TEXT NOT NULL REFERENCES live_shelf(id),
        actor TEXT NOT NULL, channel TEXT NOT NULL, last_turn INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS saved_questions (
        file TEXT NOT NULL REFERENCES question_files(id), turn INTEGER NOT NULL,
        request TEXT NOT NULL, proof TEXT NOT NULL, edition TEXT, epoch INTEGER NOT NULL,
        basis TEXT,
        PRIMARY KEY(file,turn)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS evidence_copies (
        id TEXT PRIMARY KEY, file TEXT NOT NULL, turn INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','issued','withdrawn')), proof TEXT NOT NULL,
        basis TEXT, issued_snapshot TEXT,
        FOREIGN KEY(file,turn) REFERENCES saved_questions(file,turn)
    )""")

    db.execute("""CREATE TABLE IF NOT EXISTS evidence_diagnostics (
        file TEXT NOT NULL REFERENCES question_files(id), name TEXT NOT NULL, generation INTEGER NOT NULL,
        epoch INTEGER NOT NULL, proof TEXT NOT NULL, summary TEXT NOT NULL,
        PRIMARY KEY(file,name,generation,epoch,proof)
    )""")
    _migrate(db)


def _columns(db, table):
    return {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}


def _migrate(db):
    """Add basis/issuance columns to stores created before content-bound copies."""
    question_columns = _columns(db, "saved_questions")
    if "basis" not in question_columns:
        db.execute("ALTER TABLE saved_questions ADD COLUMN basis TEXT")
    copy_columns = _columns(db, "evidence_copies")
    if "basis" not in copy_columns:
        db.execute("ALTER TABLE evidence_copies ADD COLUMN basis TEXT")
    if "issued_snapshot" not in copy_columns:
        db.execute("ALTER TABLE evidence_copies ADD COLUMN issued_snapshot TEXT")
    # Backfill the stored basis for rows written before the migration from the turn's
    # basis, so legacy copies are judged by the same content/permission rule.
    legacy = db.execute("""SELECT c.id AS copy, c.file AS file, c.turn AS turn, q.basis AS basis
                           FROM evidence_copies c JOIN saved_questions q
                           ON q.file=c.file AND q.turn=c.turn
                           WHERE c.basis IS NULL AND q.basis IS NOT NULL""").fetchall()
    for row in legacy:
        db.execute("UPDATE evidence_copies SET basis=? WHERE id=?", (row["basis"], row["copy"]))


def own_file(db, name, actor):
    row = db.execute("SELECT * FROM question_files WHERE id=? AND actor=?",
                     (releases.key(name), releases.key(actor))).fetchone()
    if not row:
        raise ServiceError(404, "question_file_unknown", "Question file is unavailable")
    file = dict(row)
    shelf = releases.head(db, file["shelf"])
    audiences.require(db, shelf, file["actor"], file["channel"])
    return file


def _turn(db, file, turn):
    row = db.execute("SELECT * FROM saved_questions WHERE file=? AND turn=?",
                     (file["id"], releases.integer(turn, 1))).fetchone()
    if row is None:
        raise ServiceError(404, "question_unknown", "Question number is unavailable")
    return dict(row)


def _request(file, question):
    return {"shelf": file["shelf"], "actor": file["actor"], "channel": file["channel"], "query": question}


def _save(db, file, answer, turn):
    db.execute("INSERT INTO saved_questions VALUES(?,?,?,?,?,?,?)", (file["id"], turn, encode(answer["query"]),
               answer["proof"], answer["edition"], answer["profile_epoch"], encode(answer["basis"])))
    db.execute("UPDATE question_files SET last_turn=? WHERE id=?", (turn, file["id"]))
    return {"file": file["id"], "turn": turn} | answer


def open_file(db, raw):
    releases.fields(raw, ("file", "shelf", "actor", "channel", "query"))
    name = releases.key(raw["file"])
    request = index.normalize({key: value for key, value in raw.items() if key != "file"})
    answer = index.answer(db, request)
    known = db.execute("SELECT * FROM question_files WHERE id=?", (name,)).fetchone()
    if known:
        file = own_file(db, name, request["actor"])
        first = _turn(db, file, 1)
        if (file["shelf"], file["channel"], first["request"]) != (
                request["shelf"], request["channel"], encode(answer["query"])):
            raise ServiceError(409, "file_conflict", "Question file already has another opening question")
        return {"file": name, "turn": 1} | answer
    db.execute("INSERT INTO question_files VALUES(?,?,?,?,0)", (name, request["shelf"], request["actor"], request["channel"]))
    return _save(db, own_file(db, name, request["actor"]), answer, 1)


def follow(db, data):
    releases.fields(data, ("file", "actor", "expected_turn", "change"))
    file = own_file(db, data["file"], data["actor"])
    expected = releases.integer(data["expected_turn"], 1)
    if expected != file["last_turn"]:
        raise ServiceError(409, "question_moved", "Refresh the latest question")
    base = json.loads(_turn(db, file, expected)["request"])
    patch = data["change"]
    if not isinstance(patch, dict) or not patch or patch.keys() - base.keys():
        raise ValueError("Refine one or more question fields")
    return _save(db, file, index.answer(db, _request(file, base | patch)), expected + 1)


def _refresh(db, file, turn):
    saved = _turn(db, file, turn)
    current = index.answer(db, _request(file, json.loads(saved["request"])))
    return saved, current


def _stored_basis(saved):
    return json.loads(saved["basis"]) if saved["basis"] else None


def _basis_changes(saved, current):
    stored = _stored_basis(saved)
    if stored is None:
        # Legacy rows created before basis tracking: fall back to the proof digest.
        return {} if saved["proof"] == current["proof"] else {"basis_unknown": ["legacy proof no longer matches"]}
    return index.basis_diff(stored, current)


class _StaleCopy(ServiceError):
    def __init__(self, changes):
        super().__init__(410, "copy_stale", "The evidence basis no longer matches the live state",
                         details={"basis_changes": changes})
        self.changes = changes


def reread(db, data):
    releases.fields(data, ("file", "actor", "turn"))
    file = own_file(db, data["file"], data["actor"])
    saved, current = _refresh(db, file, data["turn"])
    changes = _basis_changes(saved, current)
    return {"file": file["id"], "turn": saved["turn"], "changed": bool(changes),
            "basis_changes": changes,
            "original_edition": saved["edition"], "original_epoch": saved["epoch"]} | current


def prepare(db, data):
    releases.fields(data, ("file", "actor", "turn", "copy"))
    file = own_file(db, data["file"], data["actor"])
    copy = releases.key(data["copy"])
    saved, current = _refresh(db, file, data["turn"])
    changes = _basis_changes(saved, current)
    if not current["decision"]["issuable"] and not changes:
        stored = _stored_basis(saved)
        changes = {"decision_changed": [
            {"previous_state": stored.get("state") if stored else None,
             "current_state": current["decision"]["state"]}]}
    if changes:
        raise _StaleCopy(changes)
    previous = db.execute("SELECT * FROM evidence_copies WHERE id=?", (copy,)).fetchone()
    if previous:
        if (previous["file"], previous["turn"], previous["proof"]) != (file["id"], saved["turn"], saved["proof"]):
            raise ServiceError(409, "copy_conflict", "Copy identifier already reserved")
        return {"copy": copy, "status": previous["status"]}
    # The copy is bound to the exact basis its citations rely on, not to the edition
    # label. Re-issuance later is decided solely against this stored basis.
    db.execute("INSERT INTO evidence_copies VALUES(?,?,?,'pending',?,?,NULL)",
               (copy, file["id"], saved["turn"], saved["proof"], encode(current["basis"])))
    return {"copy": copy, "status": "pending"}


def _copy(db, data):
    releases.fields(data, ("file", "actor", "copy"))
    file = own_file(db, data["file"], data["actor"])
    row = db.execute("SELECT * FROM evidence_copies WHERE file=? AND id=?",
                     (file["id"], releases.key(data["copy"]))).fetchone()
    if row is None:
        raise ServiceError(404, "copy_unknown", "Evidence copy is unavailable")
    return file, row


def issue(db, data):
    file, row = _copy(db, data)
    if row["status"] == "withdrawn":
        raise ServiceError(410, "copy_withdrawn", "This evidence copy has been withdrawn")
    _, current = _refresh(db, file, row["turn"])
    stored_basis = json.loads(row["basis"]) if row["basis"] else None
    changes = index.basis_diff(stored_basis, current) if stored_basis is not None else (
        {} if row["proof"] == current["proof"] else {"basis_unknown": ["legacy proof no longer matches"]})
    if not current["decision"]["issuable"] and not changes:
        changes = {"decision_changed": [
            {"previous_state": stored_basis.get("state") if stored_basis else None,
             "current_state": current["decision"]["state"]}]}
    # Re-issuance is decided solely by whether the stored basis still holds. A moved
    # page or permission stops every further issuance and names the exact dimension.
    if changes:
        raise _StaleCopy(changes)
    receipt = payload_hash({"copy": row["id"], "proof": row["proof"]})
    if row["status"] == "issued" and row["issued_snapshot"]:
        # The slip keeps the exact quotations and basis captured at first issuance;
        # later publication or permission decisions never rewrite that original slip.
        return json.loads(row["issued_snapshot"]) | {"replayed": True, "receipt": receipt,
                                                     "reissuable": True}
    # First issuance freezes the citations and basis as they were when the slip was cut.
    snapshot = {"copy": row["id"], "status": "issued", "edition": current["edition"],
                "decision": current["decision"], "citations": current["citations"],
                "basis_hash": row["proof"], "receipt": receipt, "reissuable": True}
    db.execute("UPDATE evidence_copies SET status='issued', issued_snapshot=? WHERE id=?",
               (encode(snapshot), row["id"]))
    return snapshot | {"replayed": False}


def withdraw(db, data):
    _, row = _copy(db, data)
    db.execute("UPDATE evidence_copies SET status='withdrawn' WHERE id=?", (row["id"],))
    return {"copy": row["id"], "status": "withdrawn", "changed": row["status"] != "withdrawn"}


def recent_turns(db, data):
    releases.fields(data, ("file", "actor"), ("limit",))
    file = own_file(db, data["file"], data["actor"])
    limit = releases.integer(data.get("limit", 12), 1, 20)
    rows = db.execute("SELECT turn,edition,epoch FROM saved_questions WHERE file=? ORDER BY turn DESC LIMIT ?",
                      (file["id"], limit)).fetchall()
    shelf = releases.head(db, file["shelf"])
    return {"file": file["id"], "current_edition": shelf["active"], "turns": [dict(row) for row in rows]}


def record_diagnostic(db, data):
    """Compare the current evidence with a file turn and retain a diagnostic checkpoint."""
    releases.fields(data, ("file", "actor", "turn", "check"))
    file = own_file(db, data["file"], data["actor"])
    check = releases.key(data["check"])
    saved, current = _refresh(db, file, data["turn"])
    decision = current["decision"]
    details = {"original_edition": saved["edition"], "current_edition": current["edition"],
               "changed": saved["proof"] != current["proof"], "proof": current["proof"],
               "issuable": decision["issuable"], "state": decision["state"],
               "diagnostic": decision.get("diagnostic")}
    db.execute("INSERT OR IGNORE INTO evidence_diagnostics VALUES(?,?,?,?,?,?)",
               (file["id"], check, current["generation"], current["profile_epoch"], current["proof"], encode(details)))
    return {"check": check} | details


def diagnostic_timeline(db, data):
    releases.fields(data, ("file", "actor", "check"))
    file = own_file(db, data["file"], data["actor"])
    shelf = releases.head(db, file["shelf"])
    reader = audiences.require(db, shelf, file["actor"], file["channel"])
    key = releases.key(data["check"])
    # Historical entries expose status only. Diagnostic metrics may reveal restricted material later.
    history = db.execute("""SELECT generation,proof,summary FROM evidence_diagnostics
                            WHERE file=? AND name=? AND epoch=? ORDER BY generation DESC,proof LIMIT 20""",
                         (file["id"], key, reader.epoch)).fetchall()
    return {"check": key, "profile_epoch": reader.epoch, "runs": [
        {"generation": row["generation"], "state": json.loads(row["summary"])["state"]} for row in history]}
