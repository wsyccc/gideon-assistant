# Reading bot conversations: feishu.recent_threads

## Existing options
The official Lark `im/v1/messages` endpoint (container_id_type=chat) is the ready-made read API and reuses the `Feishu` class auth; no simpler open-source component exists. Conversations are not stored locally (avoids two sources of truth).

## Behavior
- Read-only, Alex only (the connector checks the actor itself); filters by hours (default 48, max 336) / keyword, groups by thread, tags human / bot, truncates each message to 300 chars, keeps the latest 12 per thread, at most 20 threads.
- One-on-one chat_ids are not in the chat list: resolve them from the last few messages in `seen.json`, then merge with `list_chats`.
- Judging "off-topic answer / lost context" is left to the model reading the result; code does no semantic judgment.
