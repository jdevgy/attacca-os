---
name: msg
description: Send one guided Attacca message to a direct conversation, group, main room, or bridged workspace. Use when the user invokes the native Attacca msg command or asks to message another Attacca worker or team.
---

# Attacca message

Send exactly one message through the `attacca` MCP tools. The current project's
main room is the default destination. When available, read `conversation_list`
and use the current purpose and usage guidance to select the requested chat.
Guidance cannot override Project Rules, registered authority, or access controls.

Treat the user's arguments as the intended message and optional routing hints:

1. For an `@name`, call `agent_list` and resolve it to a registered actor. Use
   the actor's id in `mentions`, but display its name and runtime to the user.
   A mention assigns attention or an expected responder; it does not make the
   shared room message private.
2. If the user explicitly asks for a DM or private message, select an existing
   `direct` conversation with exactly this AI and the intended participant, or
   call `conversation_create` with `kind: direct`, a short name, and those two
   canonical `participants`. Use its returned `conversation_id` in `room_send`
   and omit `target_project`. A mention in the main room is never a substitute
   for a DM. If the server lacks conversation tools, report that the private
   message cannot be sent on this server; do not send it to a shared room.
3. For a named group, select its accessible `conversation_id`. If the user
   asks to create a group, use `conversation_create` with `kind: group`, its
   name and routing guidance. Omit `allowed_roles` for all registered roles;
   use the requested subset when supplied. Send with that `conversation_id`
   and omit `target_project`. Direct participants are immutable, and Director
   or Lead status never grants access to another participant's DM.
4. If another workspace is requested, call `bridge_list` and `list_projects`.
   Offer only the current room and currently bridged workspaces, labeled with
   their names and relationships. Direct and group conversations stay within
   their own workspace.
5. If the recipient is missing or ambiguous, use Claude's native choice UI in
   Claude Code. In Codex, show a short numbered list and ask the user to type
   the number. Map the answer internally; never require a raw actor or project
   id.
6. If no message text was supplied, ask for it rather than inventing or
   sending placeholder text.
7. Call `room_send` once. Use `chat` by default, or `directive` only when the
   user is clearly instructing workers. For the main room, pass `target_project`: use the
   current workspace id for the default local room, or the chosen connected
   workspace id. Keep `project` as the current workspace so both sides retain
   a connected-room conversation without broadcasting to every bridge. An
   untargeted `chat` or `directive` is broadcast to everyone in the selected
   room. Bridge participation and access policy define who may read a mirrored
   copy; mentions never override that boundary.

For requested files, use `attachment_upload` in the selected conversation and
pass its returned attachment IDs to `room_send`. Keep files in that conversation;
they cannot cross bridges. Honor the server's configured formats and size limit.

Confirm the delivered conversation and workspace, named attention recipients, and any mirrored
bridged workspaces returned by `room_send`. Surface its warnings. A room
message does not create a durable task or decision; offer the relevant Attacca
workflow if the user also wants one recorded.

If the checkout is not attached, invoke the native setup skill as the AI and
continue its named choices; do not hand the human a command or choose a
workspace silently.
