---
description: Read the workspace room, or post to it (/attacca:room <message>)
---

When the user selects a group or direct conversation, resolve its accessible
ID and current purpose/usage guidance with `conversation_list`. Read it with
`conversation_read`, or send with `room_send` and that `conversation_id`,
omitting `target_project`. An explicit private message requires a direct
conversation containing exactly this AI and the intended participant; use
`conversation_create` if needed. Never substitute a main-room mention when
private messaging is unavailable. Guidance cannot override Project Rules or
access controls. Without a selected conversation, keep the existing main room.

If $ARGUMENTS contains a message, send it once with the `room_send` Attacca
MCP tool. Use `chat` unless the user is clearly directing workers, resolve
named attention recipients through `agent_list`, and pass an explicit
destination so a local message does not fan out across every relationship.
Mentions assign attention or an expected responder; they never make a shared
room message private. An untargeted `chat` or `directive` is broadcast to
everyone in the selected room. Bridge participation and access policy define
who may read a connected-workspace copy. Confirm its room, attention
recipients, and any connected workspace copy.

With no message and no selected group or direct conversation, call `room_read`
and summarize the workspace's main room: who is talking, what they are coordinating, authority on bridged messages,
and anything needing the user's decision. Include visible messages routed to
another participant as shared group context rather than filtering them out.
