---
key: plots
title: Plots and arcs
category: The world
order: 20
summary: Starting a plot, running it with threads, tying scenes and events to it, and the bonus for concluding one.
---
A **plot** is a storyline that players run, anything from a feud between two families to a smuggling ring. A plot ties together the scenes, events and posts that tell its story, so anyone can follow it from start to finish. Staff group plots into larger [[glossary-arc|arcs]].

- `+plot` lists active public plots, and `+plot <number>` shows one.
- `+plot/follow #12` follows an entire plot privately. Use `+plot/follow #12.3` for one thread, and append `=your note` to keep a private note about the follow.
- `+plot/mine` lists your follows and their notes, saved thread mutes, owned plots, leads and interests. It marks a mute as active or overridden by an explicit thread follow.
- `+plot/unfollow #12` or `+plot/unfollow #12.3` removes a follow. You follow plots automatically while you own them.
- `+plot/mute #12.3` mutes future inherited routine activity for one thread. `+plot/unmute #12.3` removes the saved mute.
- `+plot/create <name>=<tagline>` proposes a plot, and `+plot/activate <number>` starts it.
- `+plot/story <number>` writes the plot's **Story so far**, a short summary shown first on the plot.
- `+plot/update <number>` adds an in-character update to the plot's story, and `+plot/note` adds an OOC note that only the plot's participants and staff can read.
- `+plot/scene <number>=<scene>` ties a scene to the plot. `/event` and `/post` do the same for calendar events and board posts.
- `+plot/conclude <number>` ends it.

## Quiet plots

A plot that hasn't moved in a while goes **quiet**: it drops out of the main plot lists so they show what people are playing now. Nobody is told, and nothing else changes. `+plot/list quiet` shows quiet plots, as does "Quiet plots only" on the website. You can still open one by number or name, or find it by tag.

Anything that moves the story brings a plot back: an update or note, a change to Story so far, a linked scene, event, post or lore entry, or a thread opened, resolved or carried in. An upcoming event keeps a plot listed. Downtime doesn't count against it, so take the break.

## Owners

Whoever starts a plot is its first **owner**. Owners run the plot: its tagline, privacy, invitations and threads. `+plot/owner <number>=<name>` adds another owner, so a plot can be run by a group. Owning a plot doesn't earn anything by itself.

## Story so far

**Story so far** says where a plot stands, so someone new can catch up in a minute. It comes first when you open the plot, in game and on the website, and anyone who can see the plot can read it. It holds up to 2,000 characters. Longer text is refused rather than cut.

- `+plot/story <number>` opens an editor on it, and `+plot/story <number>=<text>` replaces it. On the website, use **Edit Story** on the plot's page.
- Save an empty editor or web form to clear it.
- The plot's owners can always edit it, until the plot is archived. While the plot is active and its contributions are **Open**, so can the characters invited to it and those taking part. Otherwise, suggest a change with `+plot/note`.

Old versions are kept. The plot's owners, invited characters, participants and staff can read them under **Story History** on the website. Private plots aren't on the website, so their old versions can't be read there or in game.

If someone else changes the story while you're writing, your save is refused and your text stays where it is. You're shown their version, so you can merge the two and save again.

## Threads

A [[glossary-thread|thread]] is an open question, problem or lead inside a plot: "Investigate the drowned bell", "Venture to the salt flats", "Why do the wells run red?". Threads are numbered within their plot, so the third thread of plot 12 is `#12.3`.

- `+thread/new <number>=<title>` adds a thread.
- `+thread/lead #12.3` says you're chasing it, and `+thread/interest` marks your interest. Neither gives you any special powers. They show who's working on what.
- `+thread/resolve #12.3=<what happened>` closes it with a short summary.

A thread mute applies to inherited activity for that thread from a plot you own or explicitly follow as a whole. An explicit follow of the exact thread stays active and overrides a saved mute. Remove the thread follow with `+plot/unfollow #12.3` to make the mute effective. Sibling threads, plot-wide activity and direct request or decision notices keep their existing behavior. Unmuting affects later activity. Skipped activity is not replayed.

Each plot's owners decide who may contribute. The setting covers threads and Story so far:

| Setting | Who adds threads | Who edits Story so far |
|---|---|---|
| **Open** | Anyone who can link things to the plot | The owners, invited characters and participants |
| **By request** | Anyone may ask; the owners accept or decline | The owners |
| **Owners only** | The owners | The owners |

`+plot/contribute <number>=<setting>` changes it, where the setting is `open`, `request` or `owners`. Under **By request**, `+thread/new` sends your thread to the owners instead, and `+thread/withdraw` takes the request back if you change your mind.

### Plot notices

If your game has an Inbox, use `+notices` while playing the character involved.
Plot owners get a notice when someone asks to open a thread. The requester
gets a notice when an owner or staff member accepts or declines, and a new
owner gets a notice when they are added. Use the commands in the notice to
open the plot or thread. You can read or clear it and decide the request
separately. Change delivery with `+notices/set plots=immediate`, `=summary` or
`=off`. Games without the Inbox show the notice only while you're playing that
character.

### Held threads

Owners can mark a thread **[[glossary-held|held]]**: they already know the answer, and play is heading towards it. A plot with an open held thread shows **Owner-led**, so you can tell at a glance that someone is steering it, rather than it being left open to wherever players take it.

Owners can also write the answer down as a **sealed answer**. Only the owners and staff can read it. When the thread resolves, the owners can reveal it, along with every earlier wording, which shows the answer was decided in advance. They can also keep it sealed, if the answer should stay a secret in the story.

### Loose ends

When a plot ends, any threads still open become **loose ends**. That's fine: not every question needs an answer. If the story carries on in a sequel plot, its owners can pick a loose end up there with `+thread/carry`.

:::insight[Threads are a tool, not a scoreboard]
Threads never earn or cost anything. A plot isn't worth more for having many threads, or for resolving them all. They're there to help people run a story together.
:::

## Privacy

| Privacy | Who can read it | Who can link things to it |
|---|---|---|
| **Public** | Anyone | Anyone, while it's active |
| **Invite-only** | Anyone | Its owners, invited characters and staff |
| **Private** | Its owners and staff | Its owners and staff |

`+plot/privacy` sets it, and `+plot/invite` invites someone.

## Related plots

Owners can mark their plot as a sequel to an earlier one with `+plot/sequel <number>=<earlier>`. `+plot/relate <number>=<other>` proposes a link to another plot, and it shows once that plot's owners accept it with `+plot/accept`, so nobody's story is tied to yours without their say.

## Concluding a plot

When a plot concludes, everyone who took part gets a small XP bonus, if your game uses XP. The bonus grows with how the story was run:

- **Scheduling ahead** counts the most: an event on the calendar, linked to the plot, with good notice.
- **More than one scene** linked to the plot adds a little.
- **An in-character board post** linked to it adds a little more.

A plot concluded very soon after it was started earns no bonus.

Only a plot's owners and staff can conclude it. If a plot has stalled and its owners have moved on, `+plot/request-conclude <number>` asks staff to conclude or archive it. If your game doesn't take requests that way, the command tells you to contact staff.

:::insight[Rewarding the habits that include people]
The bonus doesn't reward winning, or even finishing quickly. It rewards things that let other people join in: notice, more than one session, and a written account anyone can read.
:::

## Arcs

Staff group plots into **arcs**, the larger stories of the game. One arc at a time can be the **current** arc. Some arcs are **downtime** arcs, a breather between stories, and your game may pay less XP or none while one is current. Play carries on as usual during downtime.

In some games a new plot joins the current arc when you activate it, and the message tells you which arc that is. If it doesn't belong there, ask staff to move it. Plots started during downtime don't join an arc by themselves.

Staff may give an arc a planned end date, shown on the arc and on each of its plots. It's a guide for planning, and nothing happens on the day itself. Staff end the arc when the story is ready.

In some games the arc's plots end with it. Active plots conclude as usual, with their bonus, and any open threads become loose ends. Plots that never started are archived. Think of it as a chapter break. To carry a story on, start a new plot, mark it as a sequel with `+plot/sequel <number>=<earlier>`, and bring over the loose ends that still matter with `+thread/carry`.
