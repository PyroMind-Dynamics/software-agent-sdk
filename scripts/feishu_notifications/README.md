# Feishu branch subscriptions

Run from the repository root on Python 3.11+ behind an HTTPS reverse proxy. Use a persistent disk and one application worker. Limit incoming webhook requests to GitHub's maximum payload size at the proxy.

```sh
python -m pip install -r scripts/feishu_notifications/requirements.txt
python -m uvicorn scripts.feishu_notifications.service:app --host 127.0.0.1 --port 8765 --workers 1
```

Configure the service's secrets through the deployment environment.

| Variable | Purpose |
| --- | --- |
| ECHOMIND_FEISHU_APP_SECRET | Credential for the existing Github分支监听 application |
| FEISHU_VERIFICATION_TOKEN | Verification Token from that application's event configuration |
| GITHUB_BRANCH_READ_TOKEN | Repository-scoped token with Contents read access for the branch catalog |
| GITHUB_WEBHOOK_SECRET | Shared random signing secret for the repository push webhook |
| SUBSCRIPTIONS_DB | Absolute path on a persistent volume for the SQLite database |

1. In the app's event and callback settings, use HTTPS request URL mode. Set both URLs to `/feishu` on the chosen host. This implementation uses Feishu's Verification Token mode over HTTPS. Set up the incoming bot-added and bot-deleted events, the bot P2P chat entered event and the card action callback. Their keys are `im.chat.member.bot.added_v1`, `im.chat.member.bot.deleted_v1`, `im.chat.access_event.bot_p2p_chat_entered_v1` and `card.action.trigger`. Publish the app update and keep availability scoped to intended users.
2. In GitHub repository settings, create a JSON webhook for push events at `/github` on the same host, with the shared signing secret. This covers branches even when they have no Actions workflow.
3. Add the app to an internal group via its chat settings, or open the bot's direct chat. Choose the branch on the welcome card. Each chat has its own stored choice. Branch names refresh every two minutes; each notification carries the selector.
4. The existing Actions workflow continues the original private notifications during setup. Once the owner's private chat is subscribed in the new service and delivery has been checked, disable the original workflow when switching ownership to the new service. This prevents duplicate private notifications.

GitHub deliveries are authenticated and queued before acknowledgment. Temporary failures retry with backoff. Repeated deliveries use a stable per-chat message UUID. Removing the bot clears the group's subscription and pending deliveries.
