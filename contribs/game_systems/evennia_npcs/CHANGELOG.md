# Changelog

## [Unreleased]

## [0.3.5] - 2026-12-25

- Type the emit and semipose used without evennia-posing as `pose`, so ignores and read
  mode treat them like any other pose.
- Mark an NPC's lines as concerning the player portraying it.

## [0.3.4] - 2026-12-25

- Fence NPC Place seats and full-puppet handoffs with a persisted control generation and exact session receipt. NPCs can join/leave Places and use table talk through the normal attributed command path.
- Reconcile pending and committed full-puppet bindings after Portal session restoration.

## [0.3.3] - 2026-12-24

- Add `services.pending_requests()` and `services.pending_request_count()`. `+npc/requests` lists oldest first, and says how many requests there are when it shows only the first 50.

## [0.3.2] - 2026-12-23

- NPC poses take a scene seat: the scene capture listener tells Scenes the pose passed the NPC access check (`seated=True`), so an invited controller's NPC is a participant and gets no invite-only warning. The `scenes` extra requires evennia-scenes 0.8.9.
- Reject unknown, ambiguous and stacked switches before command lookups or changes, including stock command replacements.

## [0.3.1] - 2026-12-16

- Register the optional opposed-contest command for virtual and full NPC portrayal.
- Extend the optional Contest dependency range through 0.3.

## 0.3.0

### Breaking

- Combat, Party and Boss Check commands follow current NPC puppet state and identify the portrayal. Full puppet cmdsets include installed combat/Party commands.

## 0.2.1

- Register the standalone `+challenge` command and retain the existing refusal to manage challenges during virtual NPC portrayal.
- Require `evennia-rp-contest>=0.2,<0.3` when installing the `contest` extra.

## [0.2.0] - 2026-10-22

### Breaking

- Replace bulk stats with `+npc/stat name/stat=rating` and JSON combat profiles with `+npc/profile name/field=value`. Mapping entries use qualified fields such as `action_weights.standard`; lists use comma-separated like items. Empty values clear lists or mappings and remove mapping entries. Single-field edits preserve other fields under the blueprint lock. Unknown, ambiguous and stacked switches are refused; unique switch prefixes work. Combat actor resolution and puppet feedback prefixes will ship with the combat command changes.

## 0.1.4 — 2026-10-20

- Add the staff-only `npcs-staff` guide: tasks and command permissions, safe changes, privacy and review queues. Package it for discovery by evennia-guides.

## 0.1.3 — 2026-10-18

- Refreshed the `npcs` guide page: templates and unique NPCs, sharing and
  requests, archiving, full puppeting where a game allows it, and plot links.
- `+npc/plot` help says "plot" where it still said "thread".

## 0.1.2 — 2026-10-13

- Apply shared communication restrictions to NPC portrayal and fallback room
  commands, keeping IC portrayal open while stopping OOC-room mute bypasses.

## 0.1.1 — 2026-10-11

- Say "plot" where messages and the guide said "plot thread" (`+npc/plot Name=#plot`), following evennia-plots 0.7, where a thread is now a question inside a plot.

## 0.1.0 — 2026-10-10

- Add templates, unique identities, sharing, permission requests, ownership transfer and archiving.
- Add attributed virtual portrayal, opt-in full puppeting, NPC stat sources and optional contest commands.
- Preserve scene appearances after despawn; own optional plot links and their creative-content contribution.
- Add reload-safe rollout switches, idle cleanup and durable, separately gated combat profiles.
- Wire a populated reference sandbox and partner-absence validation.
