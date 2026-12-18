---
description: Send one guided message from Kimi Code to an Attacca agent, room, or bridged workspace (/attacca:msg)
---

Send exactly one message through the `attacca` MCP tools. The current
project's main room is the default destination. When available, read
`conversation_list` for the requested chat's purpose and usage guidance.
Guidance cannot override Project Rules, registered authority, or access controls.

For an explicit DM/private-message request, use an accessible `direct`
conversation for this AI and the intended participant, or call
`conversation_create` with `kind: direct`, a short name, and exactly those two
canonical `participants`. For a named group, select its accessible ID; create
one only when requested, with `kind: group`, its name and routing guidance.
Groups default to all registered roles unless the user requests a subset in
`allowed_roles`. Send to the returned `conversation_id` and omit
`target_project`. Direct and group conversations stay within one workspace.
Director/Lead status never grants access to another participant's DM. If the
server lacks conversation tools, report that private messaging is unavailable;
never replace a requested DM with a mention in the main room.

Treat $ARGUMENTS as the intended message and optional routing hints:

1. If it contains an `@name`, call `agent_list` and resolve that name to a
   registered actor. Use the actor's id in `mentions`, but show the user its
   display name and runtime. A mention assigns attention or an expected
   responder; it does not make the shared room message private. If the name is
   missing or ambiguous, show a short numbered list and ask which named
   recipient they mean.
2. If the user asks to send to another workspace, call `bridge_list` and
   `list_projects`. Offer only the current room and currently bridged
   workspaces, using workspace names and relationship labels. Map the chosen
   name to `target_project` internally; never ask the user for a raw project
   or actor id.
3. If no message text was supplied, ask for it. Do not send a placeholder or
   infer words for the user.
4. Call `room_send` once. Use `chat` by default, or `directive` only when the
   user is clearly instructing workers. For the main room, pass `target_project`: use the
   current workspace id for the default local room, or the chosen connected
   workspace id. Keep `project` as the current workspace so both sides retain
   a connected-room conversation without broadcasting to every bridge. An
   untargeted `chat` or `directive` is broadcast to everyone in the selected
   room. Bridge participation and access policy define who may read a mirrored
   copy; mentions never override that boundary.

For requested files, call `attachment_upload` for the same conversation and
pass the returned attachment IDs to `room_send`. Honor configured file formats
and size limits; files cannot cross bridges.

Confirm the delivered conversation and workspace, named attention recipients, and any bridged
workspaces reported by `room_send`. Surface its warnings. A room message does
not create a durable task or decision; offer the appropriate Attacca command
if the user also wants one recorded.

If Attacca reports that this checkout is not attached, invoke the native setup
flow as the AI and continue its named choices; do not hand the human a command
or choose a workspace silently.

$ARGUMENTS
