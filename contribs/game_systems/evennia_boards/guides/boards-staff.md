---
key: boards-staff
title: "Staff: bulletin boards"
audience: staff
category: Staff
summary: Creating, changing and archiving boards, read-only announcements and reviewing XP flags.
---
## What it's for

Staff provide public places to post and keep their records usable. Players' commands are on [[boards]]. In game, managing boards, posting to read-only boards, editing others' posts and archiving use `BOARDS_STAFF_LOCK`, Builder by default. The website uses the game's web staff policy. You don't need a character to manage boards. Deleting a board needs Django admin access.

## Tasks and commands

- **Creating a board:** `+bb/create <name>=<description>` makes an OOC board at the end of the list. On the website, use New board on the boards page. Names are unique whatever their case, and can't be only digits or contain `/`, `=` or `|`.
- **Changing a board:** `+bb/name <board>=<name>`, `+bb/desc <board>=<description>` and `+bb/readonly <board>=<on or off>`, or Edit board on its web page.
- **Moving a board:** `+bb/order <board>=<position>` gives it that number in `+bb` and renumbers the others. Names make clearer references when numbers move.
- **Changing the type:** `+bb/type <board>=<ic or ooc>`. If the board has posts from the past 7 days, you first see how many, with a token to confirm the change. The website asks you to confirm in the same way.
- **Read-only announcements:** `+bb/post <board>=<title>` opens the editor for staff even on a read-only board; `/reply <board>/<post>` works there for staff too. Read-only controls who writes, not who reads.
- **Archiving a board:** `+bb/archive <board>` says what will happen and gives you a token to confirm with. The board leaves the lists, the numbering and all notices, and nobody can post, reply or edit there, staff included. Links to it still open, and its name stays taken. On the website, use Archive board on its page.
- **Restoring a board:** `+bb/restore` lists the archived boards, and `+bb/restore <board>` puts one back at the end of the list with its posts, subscriptions and read marks. On the website, use Archived boards on the boards page.
- **Archiving a post:** `+bb/archive <board>/<post>` removes an old post from ordinary listings without deleting its stored record. Post numbers are per board and gaps are intentional. There is no in-game command to unarchive a post. Unarchiving a post above a reader's read mark makes it unread for them again.
- **Corrections:** `+bb/edit <board>/<post>` allows staff to edit another author's post and preserves a version. Use it for an agreed correction, not to erase the earlier record.
- **XP flags:** with the IC-post XP integration and sweep configured, suspicious bursts of posts are marked `xp_flagged` and excluded from awards. Review the reason and posts in the admin; clear the flag on legitimate posts after review.

## What's safe to change

Names, descriptions, order and read-only can change at any time. Links, subscriptions and read marks follow the board. Choose IC versus OOC deliberately: with the XP integration enabled, the weekly run uses the type a board has at that moment. Changing OOC to IC makes that week's earlier posts eligible, and IC to OOC drops the ones not yet paid. Posts already linked to a plot keep the type they were linked with. Preserve post numbers and version history. Archive posts and boards instead of deleting boards or rewriting post records; deleting a board also deletes its posts, for good. Posts already on an archived IC board still earn XP. Clear an XP flag only after checking why it was set.

## Privacy

Boards are public communication, including read-only boards. They are not a staff notes store. Keep reports about suspected XP abuse in staff channels rather than adding an accusation to the public post.

## Review jobs

`BOARDS_ANTIGAMING_REPORTER` can send sweep findings to a staff-review reporter such as Jobs. With no reporter, findings are logged instead. Answer the review ticket and separately clear any legitimate post's XP flag; closing a ticket alone does not change the post.
