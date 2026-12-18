---
key: tests
title: Testing your stats
category: Your character
order: 30
principles: [defaults-with-override]
summary: Rolling a stat with +test, and setting a challenge for the room.
---
`+test` rolls a [[checks|check]] in front of the room: one of your stats, sometimes with a subject such as Performance or an element such as Fire. The room sees who tested what and how it went. Unless your game shows more, your grades and the dice stay between you and staff.

- `+test <stat>` tests a stat, and `+test <stat>/<subject>` adds a subject.
- `+test <stat> # <comment>` adds a short note on what you're trying.
- `+challenge/new <difficulty>=<prompt>` sets a challenge for the room, and `+challenge` shows the open ones.
- `+test #2=<stat>` takes on challenge #2.
- `+challenge/history` shows the room's recent attempts.
- `+contest <character>=<stat>[/<tag>]` privately invites another character to an opposed test.
- `+contest/answer #n=<stat>[/<tag>]` answers with your own approach; only then do both sides roll.
- `+contest` lists invitations; `/refuse #n` declines and `/cancel #n` withdraws one you sent.

Tests give no XP or other reward. They decide what happens in the story.

## Opposed contests

When two characters test against each other, send a private invitation with
`+contest Visitor=Presence/Performance # I try to keep a straight face.` The
other character chooses their own approach with
`+contest/answer #1=Resolve # I do not blink.` The invitation shows no rating,
and there is no roll until the other player answers. You can refuse an
invitation or cancel one you sent. You can have one invitation waiting for the
same character at a time; cancel it to send a different approach. `+contest`
lists invitations still waiting for an answer.

Both characters must still be in the same room when the answer is made. Ignore
is checked in either direction before the invitation and again before rolling.
The room sees one shared result with both approaches and comments. An exact tie
is a draw. By default, the room does not see ratings; if the game enables rating
reveal, both base ratings appear together. Each participant privately sees
their own base rating. The record appears once in room history and staff review,
and the scene log gets the same public result. Contests award no XP and do not
create inbox notices.

Invitations expire after three hours unless the game configures a different
`RP_CONTEST_OPPOSED_TTL`. They also expire when the associated scene or either
participant's room RP session ends. NPCs may participate when their controller
is authorized; one player can portray both subjects by switching to the
challenged character to answer. The two subjects must still be distinct.

## Challenges

By default, anyone can set a challenge for the room: a difficulty and a short prompt saying what's at stake, such as `+challenge/new <difficulty>=The gate is rusted shut.` A difficulty is a grade, or a name your game defines, such as "hard". Add a suggestion separately with `+challenge/suggest #n=Strength` or `+challenge/suggest #n=Strength/Athletics`. Challenges are numbered within the room.

A test without a number uses the game's usual difficulty. Name a challenge with `+test #n=<stat>[/<tag>]` to answer it.

:::insight[Suggestions, not rails]{defaults-with-override}
A challenge can suggest a stat, but you can meet it any way you like. Charm the guard instead of fighting them. The room is told it's an alternative approach, so it's out in the open, and the story gets the version of your character you meant.
:::

## Retries, once-only challenges and mistakes

You can usually try again. Each retry shows its attempt number, so the room knows. A challenge marked once-only (`+challenge/once #n`) allows each character one attempt.

Whoever set a challenge can edit or close it with `+challenge/edit` and `+challenge/close`, and staff can too. If an attempt shouldn't count, they can **void** it with `+challenge/void`. A voided attempt stays in the history, marked, and no longer counts against a once-only challenge. A challenge nobody touches for a while closes on its own.

Use `+challenge/edit #n=<prompt>`, `+challenge/difficulty #n=<difficulty>` or `+challenge/suggest #n=<stat>[/<tag>]` to change one field at a time. To void an attempt, use `+challenge/void #n.<attempt id> # <reason>`, taking the attempt ID from history.
