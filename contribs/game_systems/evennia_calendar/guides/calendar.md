---
key: calendar
title: Events and RSVPs
category: The world
order: 30
summary: Scheduling an event, the three ways to RSVP, and how lotteries and priority tokens work.
---
The calendar holds upcoming events: a festival, a trial, a hunt. Anyone can schedule one, and the website shows them as a month grid or a list.

- `+calendar` lists upcoming events, and `+calendar/view <id>` shows one with its RSVPs.
- `+calendar/past` lists past events, most recent first.
- `+calendar/create <title>` schedules an event.
- `+rsvp <id>` signs you up, and `+rsvp/cancel <id>` takes you off.
- `+rsvp/confirm <id>` confirms a place you've been offered.

## Finding events

- `+calendar/search <text>` looks in titles and descriptions.
- `+calendar/list by=<name>` shows events that character hosts.
- `+calendar/list with=<name>` shows events that character has a confirmed place at.
- `+calendar/list tag=<name>` shows events with that tag.
- `+calendar/list plot=<number>` shows a plot's events, in a game with plots.

These list upcoming events. For past ones, use `+calendar/past` the same way: `+calendar/past by=<name>`. Type the whole name, or `me` for yourself: `+calendar/list with=me`.

In a list, click a host or a tag to see its other events. The website has the same filters. There you can combine them, and pick dates too.

## Three ways to RSVP

| Kind of event | What `+rsvp` does |
|---|---|
| **Open** | You're in straight away. There's no limit. |
| **Capped** | First come, first served up to the cap. After that you join a waitlist, and the host can offer a place to the next person on it. |
| **Lottery** | Staff events. Everyone who signs up goes into a random draw shortly before the event. If you're drawn, you have a limited time to confirm. |

A host can invite people ahead of time, or offer a place to someone on a
waitlist. Both close 48 hours before the event. A staff event can't be
pre-invited, so nobody gets a place by knowing the right person.

## Being told

You're told when you're drawn in a lottery, when a place opens for you on a waitlist, and when a host invites you or offers you a place, along with how long you have to confirm. Events you're confirmed for send a reminder shortly before they start. If you're not connected, you hear the next time you log in, unless the place has gone or the event was cancelled in the meantime.

## Priority tokens

If you sign up for a lottery event and aren't drawn, you get a **priority token**. `+rsvp/redeem <id>` spends it on a later staff event to be seated before the draw. `+rsvp/tokens` shows the tokens you have.

:::insight[Losing a draw counts for something]
A lottery is fair once, but bad luck can repeat. The token means losing a draw this time puts you first in line next time, so the same people don't miss out week after week.
:::

## Event groups

Sometimes several events run at the same time, such as three parts of one plot night. Staff group them, and you rank them in order of preference with `+cluster/rank <group>=<first>,<second>,...`. The draw gives each person the highest-ranked event that still has room. Anyone left without a place gets a token that seats them by first preference next time that group draws.

## Tags and clashes

Events have an emphasis, such as combat, skill, social or freeform, and can carry thematic tags. An event can be marked as clashing with another, so you can only sign up for one of the two.

## Your events and applications

`+calendar/mine` lists upcoming events you host or have a current RSVP for,
including waitlist position and lottery/invitation status. Past and cancelled
events are omitted. A released RSVP does not count as attendance; a host still
sees their own event. Pending ranked applications have no event RSVP yet:
check them with `+cluster/mine <group>`, or withdraw before the draw with
`+cluster/withdraw <group>`. Once seated, confirm or cancel the assigned event
with `+rsvp/confirm` or `+rsvp/cancel`.

## Personal notices

When the shared inbox is installed, Calendar updates appear in `+notices` and
My Notices on the website. Reading or clearing an alert does not change your
RSVP. A lottery selection or a place offered from a waitlist stays awaiting
your decision after reading; confirm or decline through the Calendar controls
before its deadline. Ordinary invitations can be cleared. Your Calendar source
preference can use immediate messages, login summaries, or off for routine
activity; outstanding seat decisions remain available. Without the inbox you
are told while connected, or next time you play that character.
