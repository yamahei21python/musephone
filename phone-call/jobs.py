#!/usr/bin/env python3
"""用件ジョブキュー (Phase 1.5)

状態遷移: queued -> dialing -> talking -> done / failed
ガード: approved=False のジョブは dialing に進めない (例外)。
結果 (文字起こし+要約) は SQLite に保存。再発信は1回まで (attempts<=2)。
"""
import json
import sqlite3
import time

STATES = ("queued", "dialing", "talking", "done", "failed")
TRANSITIONS = {
    "queued": {"dialing", "failed"},
    "dialing": {"talking", "failed", "queued"},   # queued戻し=再試行
    "talking": {"done", "failed"},
    "done": set(),
    "failed": set(),
}
MAX_ATTEMPTS = 2  # 初回+かけ直し1回


class ApprovalRequired(Exception):
    pass


class InvalidTransition(Exception):
    pass


class JobQueue:
    def __init__(self, db_path=":memory:"):
        self.db = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
        # 並行接続時の待機上限を明示 (BEGIN IMMEDIATE と併用)
        self.db.execute("PRAGMA busy_timeout = 5000")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            destination TEXT NOT NULL,
            purpose TEXT NOT NULL,
            questions TEXT NOT NULL,
            approved INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0,
            transcript TEXT,
            summary TEXT,
            error TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL)""")
        # 想定語彙 (店舗名・商品名) の明示指定用。既存DBへ後付け
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(jobs)")]
        if "vocabulary" not in cols:
            self.db.execute(
                "ALTER TABLE jobs ADD COLUMN vocabulary TEXT")
        self.db.commit()

    def enqueue(self, destination, purpose, questions, approved=False,
                vocabulary=None):
        now = time.time()
        cur = self.db.execute(
            "INSERT INTO jobs (destination,purpose,questions,approved,"
            "vocabulary,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
            (destination, purpose, json.dumps(questions, ensure_ascii=False),
             int(approved),
             json.dumps(vocabulary or [], ensure_ascii=False), now, now))
        self.db.commit()
        return cur.lastrowid

    def get(self, job_id):
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        d = dict(row)
        d["questions"] = json.loads(d["questions"])
        d["vocabulary"] = json.loads(d.get("vocabulary") or "[]")
        d["approved"] = bool(d["approved"])
        return d

    def approve(self, job_id):
        self.db.execute("UPDATE jobs SET approved=1, updated_at=? WHERE id=?",
                        (time.time(), job_id))
        self.db.commit()

    def transition(self, job_id, new_state, **fields):
        # 書き込みロックを最初に取る (並行遷移の直列化)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute(
                "SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            job = dict(row)
            job["approved"] = bool(job["approved"])
            if new_state not in TRANSITIONS[job["state"]]:
                raise InvalidTransition(f"{job['state']} -> {new_state} は不可")
            if new_state == "dialing":
                if not job["approved"]:
                    raise ApprovalRequired(
                        "本人の発信前承認がないジョブは発信できない")
                if job["attempts"] >= MAX_ATTEMPTS:
                    raise InvalidTransition("かけ直し上限 (1回) を超えている")
                fields["attempts"] = job["attempts"] + 1
            sets = ", ".join(f"{k}=?" for k in fields) + (", " if fields else "")
            cur = self.db.execute(
                f"UPDATE jobs SET {sets}state=?, updated_at=? "
                "WHERE id=? AND state=? AND attempts=?",
                (*fields.values(), new_state, time.time(), job_id,
                 job["state"], job["attempts"]))
            if cur.rowcount != 1:
                raise InvalidTransition("並行更新により遷移が失われた")
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        return self.get(job_id)

    def complete(self, job_id, transcript, summary):
        return self.transition(job_id, "done", transcript=transcript, summary=summary)

    def fail(self, job_id, error):
        return self.transition(job_id, "failed", error=error)

    def close(self):
        try:
            self.db.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
