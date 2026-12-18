"""工作台用户、服务端会话与个人 API Key，独立于各用户的业务库。"""
from contextlib import contextmanager
import hashlib
import hmac
from pathlib import Path
import secrets
import sqlite3
import time

from fastapi import HTTPException

COOKIE = "creatorhub_session"
SESSION_SECONDS = 7 * 86400


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 << 20)


class Identities:
    def __init__(self, directory):
        self.path = Path(directory) / "studio-users.db"
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL COLLATE NOCASE,
                    salt BLOB NOT NULL, password BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS api_keys (
                    user_id INTEGER PRIMARY KEY, key_hash TEXT UNIQUE NOT NULL, suffix TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    key TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires INTEGER NOT NULL
                );
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def users(self):
        with self.connect() as db:
            return [row[0] for row in db.execute("SELECT id FROM users ORDER BY id")]

    def create(self, name, password, first=False):
        name = name.strip()
        if not name or len(password) < 6:
            raise HTTPException(422, "请填写用户名和至少 6 位密码")
        salt = secrets.token_bytes(16)
        hashed = password_hash(password, salt)
        with self.connect() as db:
            # 首次配置只允许一次，旧工作区永久对应主账号（编号 1）。
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute("SELECT 1 FROM users LIMIT 1").fetchone()
            if (first and exists) or (not first and not exists):
                raise HTTPException(409, "主账号配置状态已变化，请刷新")
            try:
                return db.execute("INSERT INTO users(name,salt,password) VALUES(?,?,?)",
                                  (name, salt, hashed)).lastrowid
            except sqlite3.IntegrityError:
                raise HTTPException(409, "用户名已存在") from None

    def login(self, name, password):
        with self.connect() as db:
            row = db.execute("SELECT * FROM users WHERE name=?", (name.strip(),)).fetchone()
            if not row or not hmac.compare_digest(row["password"], password_hash(password, row["salt"])):
                raise HTTPException(401, "用户名或密码有误")
            raw = secrets.token_urlsafe(32)
            now = int(time.time())
            db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
            db.execute("INSERT INTO sessions VALUES(?,?,?)", (digest(raw), row["id"], now + SESSION_SECONDS))
            return raw

    def identify(self, secret, *, bearer=False):
        if not secret:
            return None
        with self.connect() as db:
            if bearer:
                row = db.execute("SELECT id,name FROM users JOIN api_keys ON user_id=id WHERE key_hash=?",
                                 (digest(secret),)).fetchone()
            else:
                row = db.execute("SELECT id,name FROM users JOIN sessions ON user_id=id "
                                 "WHERE key=? AND expires>?", (digest(secret), time.time())).fetchone()
            return dict(row) if row else None

    def logout(self, secret):
        with self.connect() as db:
            db.execute("DELETE FROM sessions WHERE key=?", (digest(secret),))

    def key_status(self, uid):
        with self.connect() as db:
            row = db.execute("SELECT suffix FROM api_keys WHERE user_id=?", (uid,)).fetchone()
            return {"suffix": row["suffix"] if row else None}

    def issue_key(self, uid, *, rotate):
        raw = "ch_" + secrets.token_urlsafe(32)
        values = (digest(raw), raw[-4:], uid)
        with self.connect() as db:
            # 区分首次创建和主动轮换，避免重复点击创建时覆盖已配置的密钥。
            if rotate:
                result = db.execute("UPDATE api_keys SET key_hash=?,suffix=? WHERE user_id=?", values)
            else:
                result = db.execute("INSERT INTO api_keys(key_hash,suffix,user_id) VALUES(?,?,?) "
                                    "ON CONFLICT(user_id) DO NOTHING", values)
            if not result.rowcount:
                raise HTTPException(409, "API Key 状态已变化，请刷新设置")
        return {"key": raw, "suffix": raw[-4:]}

    def revoke_key(self, uid):
        with self.connect() as db:
            db.execute("DELETE FROM api_keys WHERE user_id=?", (uid,))
        return {"suffix": None}
