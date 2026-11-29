"""Profile-local voice credentials. Call these short database operations off the event loop."""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
import uuid

import jwt

IDLE_SECONDS = 365 * 24 * 60 * 60
AUDIENCE = "hermes-converse"


class CredentialStore:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else None
        self._db = None
        self._lock = threading.RLock()

    def _connection(self):
        if self._db is None:
            if self.path is None:
                from plugins.plugin_storage import plugin_data_dir
                self.path = plugin_data_dir("hermes-converse") / "credentials.db"
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            os.fchmod(fd, 0o600)
            os.close(fd)
            self._db = sqlite3.connect(self.path, check_same_thread=False)
            self._db.executescript('''
                CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS credentials (id TEXT PRIMARY KEY, attributes TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS pending (user_code TEXT PRIMARY KEY, attributes TEXT NOT NULL);
            ''')
            with self._db:
                for name, value in (("signing_key", secrets.token_hex(32)),
                                    ("issuer", "urn:hermes-converse:" + uuid.uuid4().hex)):
                    self._db.execute("INSERT OR IGNORE INTO metadata (name, value) VALUES (?, ?)",
                                     (name, value))
        return self._db

    def _metadata(self):
        return dict(self._connection().execute("SELECT name, value FROM metadata"))

    def issue(self, label):
        with self._lock:
            db = self._connection()
            meta = self._metadata()
            identity, now = uuid.uuid4().hex, int(time.time())
            token = jwt.encode({"iss": meta["issuer"], "aud": AUDIENCE, "sub": identity,
                                "jti": uuid.uuid4().hex, "iat": now},
                               bytes.fromhex(meta["signing_key"]), algorithm="HS256")
            with db:
                db.execute("INSERT INTO credentials (id, attributes) VALUES (?, ?)",
                           (identity, json.dumps({"label": label, "created_at": now, "last_used_at": now})))
            return token

    def validate(self, token):
        with self._lock:
            meta = self._metadata()
            try:
                claims = jwt.decode(token, bytes.fromhex(meta["signing_key"]), algorithms=["HS256"],
                                    issuer=meta["issuer"], audience=AUDIENCE,
                                    options={"require": ["iss", "aud", "sub", "iat", "jti"]})
                if not isinstance(claims["jti"], str) or not claims["jti"]:
                    return None
            except jwt.InvalidTokenError:
                return None
            return claims["sub"] if self.touch(claims["sub"]) else None

    def touch(self, identity):
        with self._lock:
            db = self._connection()
            row = db.execute("SELECT attributes FROM credentials WHERE id=?", (identity,)).fetchone()
            if row is None:
                return False
            attrs, now = json.loads(row[0]), int(time.time())
            if now - attrs["last_used_at"] >= IDLE_SECONDS:
                self.revoke(identity)
                return False
            # Keep writes bounded on busy sockets/downloads, while preserving unknown attributes.
            if now - attrs["last_used_at"] >= 60:
                attrs["last_used_at"] = now
                with db:
                    db.execute("UPDATE credentials SET attributes=? WHERE id=?", (json.dumps(attrs), identity))
            return True

    def list(self):
        with self._lock:
            db = self._connection()
            result = []
            for identity, raw in db.execute("SELECT id, attributes FROM credentials").fetchall():
                attrs = json.loads(raw)
                if time.time() - attrs["last_used_at"] >= IDLE_SECONDS:
                    self.revoke(identity)
                else:
                    result.append({"id": identity, **{k: attrs[k] for k in
                                   ("label", "created_at", "last_used_at")}})
            return result

    def revoke(self, identity):
        with self._lock:
            db = self._connection()
            with db:
                return db.execute("DELETE FROM credentials WHERE id=?", (identity,)).rowcount > 0

    # Codes awaiting a decision. The gateway offers them and the dashboard, a separate
    # process, decides them, so they live here and not in either process's memory.
    def offer(self, user_code, expires_at):
        with self._lock:
            db = self._connection()
            with db:
                db.execute("DELETE FROM pending WHERE json_extract(attributes, '$.expires_at') <= ?", (time.time(),))
                db.execute("INSERT OR REPLACE INTO pending (user_code, attributes) VALUES (?, ?)",
                           (user_code, json.dumps({"expires_at": expires_at})))

    def decide(self, user_code, approved, label):
        """True when this call decided the code, False when it was already decided, None when
        no unexpired code matches. One statement, so two deciders cannot both win."""
        with self._lock:
            db = self._connection()
            live = "user_code=? AND json_extract(attributes, '$.expires_at') > ?"
            with db:
                if db.execute("UPDATE pending SET attributes=json_set(attributes, '$.approved', json(?), "
                              f"'$.label', ?) WHERE {live} AND json_extract(attributes, '$.approved') IS NULL",
                              ("true" if approved else "false", label, user_code, time.time())).rowcount:
                    return True
            found = db.execute(f"SELECT 1 FROM pending WHERE {live}", (user_code, time.time())).fetchone()
            return False if found else None

    def decision(self, user_code):
        """``(approved, label)`` once the code is decided, else None."""
        with self._lock:
            row = self._connection().execute("SELECT attributes FROM pending WHERE user_code=?",
                                             (user_code,)).fetchone()
        attrs = json.loads(row[0]) if row else {}
        return (attrs["approved"], attrs.get("label")) if isinstance(attrs.get("approved"), bool) else None

    def forget(self, user_code):
        with self._lock:
            db = self._connection()
            with db:
                db.execute("DELETE FROM pending WHERE user_code=?", (user_code,))

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
