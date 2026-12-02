"""Per-conversation branch preferences and Feishu interactive cards."""

import hashlib
import sqlite3
from collections.abc import Sequence


REPOSITORY = "Pyromind-Dynamics/software-agent-sdk"


def branch_key(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


def initialize(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS branches (
            key TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE
        );
        CREATE TABLE IF NOT EXISTS subscriptions (
            chat_id TEXT PRIMARY KEY, branch TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS recipients ON subscriptions(branch);
        CREATE TABLE IF NOT EXISTS processed_actions (event_id TEXT PRIMARY KEY);
    """)


def sync_branches(db: sqlite3.Connection, names: Sequence[str]) -> None:
    """Replace the catalog only after a successful complete repository listing."""
    with db:
        db.execute("DELETE FROM branches")
        db.executemany(
            "INSERT INTO branches VALUES (?, ?)",
            [(branch_key(name), name) for name in names],
        )


def select_branch(db: sqlite3.Connection, header: dict, event: dict) -> dict:
    action = event["action"]
    chat_id = event["context"]["open_chat_id"]
    if action.get("value", {}).get("action") != "subscribe_branch":
        return {}
    with db:
        row = db.execute(
            "SELECT name FROM branches WHERE key = ?", (action.get("option"),)
        ).fetchone()
        if row is None:
            return {"toast": {"type": "error", "content": "该分支已删除，请重新选择"}}
        claimed = db.execute(
            "INSERT OR IGNORE INTO processed_actions VALUES (?)", (header["event_id"],)
        )
        if claimed.rowcount:
            db.execute(
                "INSERT INTO subscriptions VALUES (?, ?) ON CONFLICT(chat_id) "
                "DO UPDATE SET branch = excluded.branch",
                (chat_id, row[0]),
            )
    return {"toast": {"type": "success", "content": f"本会话已监听 {row[0]}"}}


def recipients(db: sqlite3.Connection, push: dict) -> list[str]:
    ref = push["ref"]
    if (
        push["repository"]["full_name"] != REPOSITORY
        or push.get("deleted")
        or not ref.startswith("refs/heads/")
    ):
        return []
    return [
        row[0]
        for row in db.execute(
            "SELECT chat_id FROM subscriptions WHERE branch = ?",
            (ref.removeprefix("refs/heads/"),),
        )
    ]


def text(value: str) -> dict:
    return {"tag": "plain_text", "content": value}


def make_card(db: sqlite3.Connection, chat_id: str, push: dict | None = None) -> dict:
    branches = [row[0] for row in db.execute("SELECT name FROM branches ORDER BY name")]
    selected = db.execute(
        "SELECT branch FROM subscriptions WHERE chat_id = ?", (chat_id,)
    ).fetchone()
    title = "选择要监听的 GitHub 分支"
    lines = [REPOSITORY]
    elements = []
    if push:
        branch = push["ref"].removeprefix("refs/heads/")
        title = f"{push['sender']['login']} 向 {branch} 推送了代码"
        for commit in push.get("commits", [])[:10]:
            subject = commit["message"].partition("\n")[0][:160]
            lines.append(f"• {commit['id'][:7]}  {subject}")
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": text("查看完整变更"),
                        "url": push["compare"],
                    }
                ],
            }
        )
    lines.append(
        f"当前监听：{selected[0]}" if selected else "选择后，本会话将收到该分支的推送。"
    )
    elements.insert(0, {"tag": "div", "text": text("\n".join(lines))})
    for offset in range(0, len(branches), 50):
        names = branches[offset : offset + 50]
        label = (
            "选择监听分支"
            if len(branches) <= 50
            else f"选择监听分支（{offset + 1}–{offset + len(names)}）"
        )
        select = {
            "tag": "select_static",
            "placeholder": text(label),
            "value": {"action": "subscribe_branch"},
            "options": [
                {"text": text(name), "value": branch_key(name)} for name in names
            ],
        }
        if selected and selected[0] in names:
            select["initial_option"] = branch_key(selected[0])
        elements.append({"tag": "action", "actions": [select]})
    return {
        "config": {"enable_forward": False},
        "header": {"template": "green", "title": text(title)},
        "elements": elements,
    }
