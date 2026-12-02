"""Serve GitHub and Feishu webhooks with persistent SQLite storage."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request

from .subscriptions import (
    REPOSITORY,
    initialize,
    make_card,
    recipients,
    select_branch,
    sync_branches,
)


APP_ID = "cli_ab87872156b85ce3"
FEISHU_API = "https://open.feishu.cn/open-apis/"
logger = logging.getLogger(__name__)


def enqueue(db, event_id, chat_id, push=None):
    key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{event_id}/{chat_id}"))
    db.execute(
        "INSERT OR IGNORE INTO deliveries (id, chat, payload) VALUES (?, ?, ?)",
        (key, chat_id, json.dumps(push, ensure_ascii=False)),
    )


async def refresh_catalog(client, db):
    names = []
    page = 1
    while True:
        response = await client.get(
            f"https://api.github.com/repos/{REPOSITORY}/branches",
            headers={
                "Authorization": f"Bearer {os.environ['GITHUB_BRANCH_READ_TOKEN']}"
            },
            params={"per_page": 100, "page": page},
        )
        response.raise_for_status()
        items = response.json()
        names.extend(branch["name"] for branch in items)
        if len(items) < 100:
            break
        page += 1
    sync_branches(db, names)


async def post_feishu(client, path, payload, headers=None):
    response = await client.post(FEISHU_API + path, json=payload, headers=headers)
    data = response.json()
    if response.is_error or data.get("code") != 0:
        raise RuntimeError(
            f"Feishu HTTP {response.status_code}, code {data.get('code')}"
        )
    return data


async def deliver(client, db, delivery):
    key, chat, body, _ = delivery
    push = json.loads(body)
    if push and chat not in recipients(db, push):
        return
    card = make_card(db, chat, push)
    auth = await post_feishu(
        client,
        "auth/v3/tenant_access_token/internal",
        {"app_id": APP_ID, "app_secret": os.environ["ECHOMIND_FEISHU_APP_SECRET"]},
    )
    await post_feishu(
        client,
        "im/v1/messages?receive_id_type=chat_id",
        {
            "receive_id": chat,
            "uuid": key,
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        },
        {"Authorization": "Bearer " + auth["tenant_access_token"]},
    )


async def worker(client, db):
    refresh_at = 0
    while True:
        if time.monotonic() >= refresh_at:
            try:
                await refresh_catalog(client, db)
                refresh_at = time.monotonic() + 120
            except (httpx.HTTPError, ValueError):
                logger.exception("Could not refresh GitHub branches")
                refresh_at = time.monotonic() + 10
        delivery = db.execute(
            "SELECT id, chat, payload, tries FROM deliveries WHERE due <= ? "
            "AND due > 0 ORDER BY due, rowid LIMIT 1",
            (time.time(),),
        ).fetchone()
        if not delivery or not db.execute("SELECT 1 FROM branches LIMIT 1").fetchone():
            await asyncio.sleep(0.5)
            continue
        key, _, _, tries = delivery
        try:
            await deliver(client, db, delivery)
        except (httpx.HTTPError, RuntimeError, ValueError):
            logger.exception("Delivery %s failed", key)
            with db:
                db.execute(
                    "UPDATE deliveries SET tries=tries+1, due=? WHERE id=?",
                    (time.time() + min(600, 2 ** min(tries + 1, 10)), key),
                )
        else:
            with db:
                db.execute(
                    "UPDATE deliveries SET due=0, payload='null' WHERE id=?", (key,)
                )


@asynccontextmanager
async def lifespan(app):
    for key in (
        "ECHOMIND_FEISHU_APP_SECRET",
        "GITHUB_BRANCH_READ_TOKEN",
        "GITHUB_WEBHOOK_SECRET",
        "FEISHU_VERIFICATION_TOKEN",
        "SUBSCRIPTIONS_DB",
    ):
        if not os.environ.get(key):
            raise RuntimeError(f"Missing {key}")
    path = Path(os.environ["SUBSCRIPTIONS_DB"])
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    initialize(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS deliveries (
            id TEXT PRIMARY KEY, chat TEXT NOT NULL, payload TEXT NOT NULL,
            tries INTEGER DEFAULT 0, due REAL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS sessions (chat TEXT PRIMARY KEY);
    """)
    app.state.db = db
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            task = asyncio.create_task(worker(client, db))
            try:
                yield
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    finally:
        db.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.post("/github")
async def github(request: Request):
    body = await request.body()
    digest = hmac.new(
        os.environ["GITHUB_WEBHOOK_SECRET"].encode(), body, hashlib.sha256
    )
    if not hmac.compare_digest(
        "sha256=" + digest.hexdigest(), request.headers.get("X-Hub-Signature-256", "")
    ):
        raise HTTPException(403)
    if request.headers.get("X-GitHub-Event") == "push":
        push = json.loads(body)
        db = request.app.state.db
        with db:
            for chat in recipients(db, push):
                enqueue(db, request.headers["X-GitHub-Delivery"], chat, push)
    return {}


@app.post("/feishu")
async def feishu(request: Request):
    msg = await request.json()
    header = msg.get("header", {})
    token = header.get("token", msg.get("token", ""))
    if not hmac.compare_digest(token, os.environ["FEISHU_VERIFICATION_TOKEN"]):
        raise HTTPException(403)
    if msg.get("type") == "url_verification":
        return {"challenge": msg["challenge"]}
    if header.get("app_id") != APP_ID:
        raise HTTPException(403)
    kind, event = header["event_type"], msg["event"]
    db = request.app.state.db
    with db:
        if kind == "card.action.trigger":
            chat = event["context"]["open_chat_id"]
            if not db.execute(
                "SELECT 1 FROM sessions WHERE chat=?", (chat,)
            ).fetchone():
                return {"toast": {"type": "error", "content": "请先在本会话打开机器人"}}
            return select_branch(db, header, event)
        if kind in (
            "im.chat.member.bot.added_v1",
            "im.chat.access_event.bot_p2p_chat_entered_v1",
        ):
            if event.get("external"):
                return {}
            chat = event["chat_id"]
            if db.execute(
                "INSERT OR IGNORE INTO processed_actions VALUES (?)",
                (header["event_id"],),
            ).rowcount:
                db.execute("INSERT OR IGNORE INTO sessions VALUES (?)", (chat,))
                enqueue(db, header["event_id"], chat)
        elif kind == "im.chat.member.bot.deleted_v1":
            if db.execute(
                "INSERT OR IGNORE INTO processed_actions VALUES (?)",
                (header["event_id"],),
            ).rowcount:
                chat = event["chat_id"]
                db.execute("DELETE FROM subscriptions WHERE chat_id=?", (chat,))
                db.execute("DELETE FROM sessions WHERE chat=?", (chat,))
                db.execute(
                    "UPDATE deliveries SET due=0, payload='null' WHERE chat=?", (chat,)
                )
    return {}
