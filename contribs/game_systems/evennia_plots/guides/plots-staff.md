---
key: plots-staff
title: "Staff: plots and arcs"
audience: staff
category: Staff
summary: Arcs, hooks, major tags, conclusions, archives and plot review requests.
---
## What it's for

Staff connect stories, invite people into them, and help owners bring them to a close. The player side is on [[plots]]. Staff tools use `PLOTS_STAFF_LOCK`, Builder by default. Plot owners can manage their own plots; `+arc`, `+hook`, major tags and archiving need staff permission.

## Tasks and commands

- **Arcs:** `+arc/create <name>[=<tagline>]` groups a larger story; `+arc/link <arc>=<plot>` adds a plot. `/type <arc>=story|downtime` chooses its type, and `/current <arc>` makes it the global current arc. `/uncurrent` clears that choice; `/conclude <arc>` ends it and clears current if needed.
- **Planned end:** `+arc/ends <arc>=<YYYY-MM-DD>` sets a date players can see on the arc and its plots, and `=none` clears it. The web arc form has the same field. It's information only: nothing ends by itself and nobody is reminded. The date disappears once the arc concludes.
- **New plots joining the arc:** your game can turn on `PLOTS_JOIN_CURRENT_ARC`. A plot activated with no arc then joins the current arc, if that is a story arc. It never joins a downtime arc or replaces an arc you chose, and existing plots stay where they are. Move a plot with `/unlink` and `/link`; owners can't.
- **Ending an arc's plots with it:** your game can turn on `PLOTS_ARC_END_CONCLUDES_PLOTS`. `+arc/conclude <arc>` then lists the plots it will conclude and the proposed ones it will archive, and goes ahead only if you type yes. This applies to downtime arcs too. If the arc's plot bonus multiplier is 0x, you're told those plots will earn no bonus; cancel and unlink any you want to keep. If a plot can't be ended, or changes status after you say yes, the arc still ends and you see which ones to finish with `+plot/conclude` or `+plot/archive`. Each ended plot's staff log records the arc.
- **Django admin:** changing a plot's or an arc's status there skips both settings. Use the commands.
- **XP pacing:** `+arc/xp <arc>` shows per-source multipliers; `+arc/xp <arc>/<source>=<value>` overrides one, and `+arc/xp <arc>/<source>=default` clears the override. Downtime defaults to pausing the supported XP sources. Check the displayed sources before changing the pace. `+arc/award <arc>=<amount> # <reason>` makes a manual award to its participants; concluding an arc does not automatically make that award.
- **Hooks:** `+hook <plot>=<character>` privately suggests a public or invite-only plot to a player. It refuses private plots and keeps a staff-visible record. A hook does not make someone a participant.
- **Major tags:** `+plot/major <plot>=<tag>` creates a major theme or promotes an existing tag. Ordinary owners can add tags, but only staff choose which are major.
- **Concluding or archiving:** `+plot/conclude <plot>` intentionally wraps up a plot and computes its bonus from advance calendar notice, linked scenes and an IC board post. With the XP integration registered, participants receive it through the weekly batch, subject to arc pacing. Ownership alone earns nothing, and the smaller story threads never add XP. `+plot/archive <plot>` retires a stale plot without a conclusion bonus.
- **Story so far:** `+plot/story <plot>` edits any plot's summary, whatever its contribution setting. An edit to a plot you don't own is recorded in its staff log, and the old text is kept. An archived plot's story is locked for staff too.
- **Quiet plots:** `+plot` shows active plots that have moved recently, for staff as for players. `+plot/list quiet` lists the ones that haven't, and `/list proposed`, `/list concluded` and `/list archived` show the rest. Nobody is told when a plot goes quiet, so look through the list when you want to tidy up. Leaving a plot quiet is fine. `+arc <arc>` marks an arc's quiet plots, and concluding an arc lists its plots that are still active, or asks to end them if your game has that turned on.
- **Loose ends:** inspect threads before concluding. Resolution and dropping leave sealed answers sealed unless explicitly revealed; use `+thread/answer <plot.thread>` to inspect one and `+thread/reveal` only when it should be shared.

## What's safe to change

Use commands to edit arc prose, tags, ownership and pacing. Keep plot numbers, participant credits and version history intact; never edit award flags or credit rows to force a payment. An arc's manual award is a separate decision: repeating the command can pay again.

## Privacy

Staff can inspect private plots, participant OOC notes, sealed answers and hook records. Keep those details with their intended audience. Concluding a thread is not permission to publish its answer; revealing it is an explicit action.

## Review jobs

With Jobs installed, `+plot/request-conclude <plot>` files a request ticket. Review the plot, conclude or archive it through the plot command, and answer the ticket. Changing the ticket's status alone does not conclude the plot. Without Jobs the command asks the player to contact staff.
