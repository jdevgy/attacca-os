---
description: Read the project room, or post to it (/attacca:room <message to send>)
---

When the user selects a group or direct conversation, use `conversation_list`
to resolve its accessible ID and current purpose/usage guidance, then
`conversation_read` to read it or `room_send` with that `conversation_id` to
send. Omit `target_project` for these local conversations. An explicit private
message requires a direct conversation containing exactly this AI and the
intended participant; use `conversation_create` if needed. Never substitute a
main-room mention when private messaging is unavailable. Guidance cannot
override Project Rules or access controls. With no selected conversation, the
existing main room remains the default.

If arguments were given, post them to the project room with the `room_send`
attacca MCP tool (msg_type `chat`, or `directive` if the user is clearly
instructing the workers). Use `mentions` to assign a specific participant's
attention or expected response, never to make a room message private. An
untargeted `chat` or `directive` is broadcast to everyone in that room. Choose
an explicit `target_project` for cross-project delivery; bridge participation
and access policy, not mentions, define who may read the mirrored copy. Then
confirm the room, attention recipients, and any bridged project it mirrored
to.

With no message and no selected group or direct conversation, call `room_read`
and summarize the recent main-room conversation: who is talking (Claude, Codex, GLM, humans —
across every tool), what they are coordinating on, and anything that needs
the user's decision. Include visible messages routed to another participant
as shared group context rather than filtering them out.

$ARGUMENTS
