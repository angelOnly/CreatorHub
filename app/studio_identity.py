"""工作台用户、服务端会话与投稿令牌，独立于各用户的业务库。"""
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
                    salt BLOB NOT NULL, password BLOB NOT NULL, token TEXT UNIQUE, mcp_token TEXT UNIQUE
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

    def identify(self, secret, *, bearer=False, mcp=False):
        if not secret:
            return None
        with self.connect() as db:
            if mcp:
                row = db.execute("SELECT id,name FROM users WHERE mcp_token=?", (digest(secret),)).fetchone()
            elif bearer:
                row = db.execute("SELECT id,name FROM users WHERE token=?", (digest(secret),)).fetchone()
            else:
                row = db.execute("""SELECT id,name FROM users JOIN sessions ON user_id=id
                                    WHERE key=? AND expires>?""", (digest(secret), time.time())).fetchone()
            return dict(row) if row else None

    def logout(self, secret):
        with self.connect() as db:
            db.execute("DELETE FROM sessions WHERE key=?", (digest(secret),))

    def token(self, uid, purpose):
        raw = ("mcp_" if purpose == "mcp" else "inbox_") + secrets.token_urlsafe(32)
        with self.connect() as db:
            column = "mcp_token" if purpose == "mcp" else "token"
            db.execute(f"UPDATE users SET {column}=? WHERE id=?", (digest(raw), uid))
        return raw
