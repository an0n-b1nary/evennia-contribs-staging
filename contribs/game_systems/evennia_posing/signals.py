# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Django signal fired whenever a pose, emit, say, or semipose is recorded.

Lets domain apps (scene loggers, RP trackers, XP collectors) react to posing
activity without this contrib importing from them. See README "Integration
recipe" for the recommended single-listener wiring pattern — connect exactly
one receiver in your game and have it call your downstream consumers in the
order you choose, rather than relying on multi-receiver signal ordering
(which Django does not guarantee).

Signal:
- pose_recorded: fired by PosingCharacterMixin.record_pose() every time a
  pose, emit, say, or semipose is recorded. Kwargs:
    character (ObjectDB)  — the posing character
    pose_text (str)       — the full text of the pose
    pose_type (str)       — one of "pose", "emit", "say" (semipose fires
                             with pose_type="pose" — see CmdSemipose)
    location (ObjectDB or None) — the character's room at the time of posing
"""

from django.dispatch import Signal

pose_recorded = Signal()

# Private table lines are delivered directly by Places. This event feeds only
# durable scene and RP activity consumers; it is intentionally separate from
# pose_recorded so Combat and public recall keep their existing semantics.
table_talk_recorded = Signal()
# Sent after one accepted private action. Receivers get ``character``, the
# immutable attributed ``text`` and ``place_name`` snapshot, captured
# ``location``, ``controller`` (or None), and explicit ``scene_id`` /
# ``scene_revision`` values (both None without an accepted scene run).
# ``npc_context`` is a separate server-side binding snapshot, never message
# metadata. Connect one ordered listener that isolates downstream consumers.
# An earlier throwing receiver can stop Django's normal dispatch; Posing catches
# that failure with a transcript-free diagnostic and does not retry a line
# already delivered to its audience.
