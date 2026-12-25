---
key: places
title: Places and table talk
category: Roleplaying
order: 11
summary: Gather at a named spot and speak quietly with the people there.
---
Places are small spots in a room where a few characters can gather and talk.
Use `+places` to see the spots and who is visibly seated at each one.

- `+place/join <place>` sits you there. Joining another place moves you from your current one.
- `+place/leave` gets up. Moving to another room also clears your seat.
- `tt <message>` shares a quiet line with the people seated at your place.
- `tt :<pose>` shares a small action with them.

Only people at the same place see the full table-talk line. If the place has
murmur enabled, other puppeted characters in the room see a short cue that
someone spoke there. They never see the message itself. Places start silent.

Builders and room controllers can create and manage places. Their commands
include `+place/create <name>`, `+place/desc <place>=<description>`,
`+place/capacity <place>=<number|unlimited>`,
`+place/murmur <place>=<on|off>`, and `+place/remove <place>`.

Table talk advances your `+pot` time, but does not replace your latest public
pose or appear in room-wide `+lastpose`. A running Scene may save the full
line under the Scene's usual reader permissions.
