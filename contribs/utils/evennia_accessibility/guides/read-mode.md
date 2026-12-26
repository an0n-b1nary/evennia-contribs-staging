---
key: read-mode
title: Reading at your own pace
category: Comfort & access
order: 20
summary: Hold a busy room's lines and read them one at a time, without missing what's meant for you.
---
A busy scene can scroll faster than you can read, or faster than a screen reader can speak. `+readmode/on` holds the room's lines until you ask for them. `+readmode/off` shows whatever is still waiting and goes back to normal.

- `+next` shows the oldest waiting line, and `+next 5` shows five.
- `+catchup` shows everything that's waiting, in order. If the scene is being logged and you can open its log, you get a link too.
- `+readmode` shows your settings and how many lines are unread.

## What waits, and what doesn't

Poses, says, talk at a table, people coming and going, crafted effects, and combat and contest lines wait. These always arrive at once:

- your own lines, and replies to your commands
- pages, whispers, offers, out-of-character room chat, and messages from staff or the game
- combat and contest lines about something you do, or something aimed at you

News for the whole fight, such as someone pausing it, waits like the rest.

Lines with your name or one of your aliases also arrive at once. If your name is a common word, `+readmode/names off` lets those wait too.

## Following someone

`+readmode/follow <character>` makes everything that character does arrive at once, which is handy for the person you're playing opposite. That includes the result when they answer an attack or a contest. Something merely aimed at them, such as the attack itself, still waits. `+readmode/unfollow <character>` undoes it. They aren't told, and nobody else can see whom you follow.

## Leaving and coming back

Unread lines stay with your character when you walk away, log out or the game restarts, and a line from another room says where it came from. Only so many are kept: when the queue is full the oldest go first, and you're told how many. While you're logged out nothing is added.

If someone else plays the same character, they don't see your unread lines or whom you follow.

:::insight[Why others can see it]
People in the room see "(reading at own pace)" beside your name. It tells them a slow answer is just reading time, so you don't have to explain or hurry.
:::

Screen-reader mode, in [[accessibility]], also makes these lines plain text as you read them.
