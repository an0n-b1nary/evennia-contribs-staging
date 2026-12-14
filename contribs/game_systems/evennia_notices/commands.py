# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""One-switch account command for the same inbox used by the website."""

from evennia.commands.default.muxcommand import MuxCommand

from evennia_links.command_syntax import StrictSwitchMixin
from evennia_links.notices import available_sources

from .context import from_command
from .following import PARTIAL_RESULTS_MESSAGE, list_following, stop_following
from .following import from_command as following_context
from .services import effective_mode, mutate, project, set_preference


class CmdNotices(StrictSwitchMixin, MuxCommand):
    """Read personal alerts and source preferences.

    Usage:
      +notices
      +notices/read <notice>
      +notices/clear <notice>
      +notices/next <notice>
      +notices/history [<notice>]
      +notices/settings
      +notices/set <source>=<immediate|summary|off>

    Reading acknowledges the alert, not its source content or pending decision.
    Clear cannot dismiss an outstanding sought-seat decision. Resolve that at
    the source. Off suppresses new routine alerts; decisions remain in summaries.
    """

    key = "+notices"
    locks = "cmd:all()"
    switch_options = ("read", "clear", "history", "settings", "set", "next")

    def func(self):
        """Authorize explicit session scope and call shared projection services."""
        try:
            context = from_command(self.caller, self.session)
            switch = self.switches[0] if self.switches else ""
            if switch in {"read", "clear"}:
                if not self.args.strip():
                    self.msg(f"Usage: +notices/{switch} <notice>")
                    return
                item = mutate(context, self.args.strip(), switch)
                if switch == "read":
                    instructions = "\n".join(
                        f"{label}: {command or url or 'Follow the source instructions.'}"
                        for label, command, url in item.actions
                    )
                    self.msg("\n".join(value for value in (item.text, instructions) if value))
                else:
                    self.msg("Notice cleared.")
            elif switch == "set":
                set_preference(context, self.lhs.strip(), self.rhs.strip() if self.rhs else "")
                self.msg("Notice preference saved.")
            elif switch == "settings":
                self.msg(
                    "Notice preferences (off keeps decisions in summaries):\n"
                    + "\n".join(
                        f"{slug}: {effective_mode(context.account, slug)}; decisions: {effective_mode(context.account, slug, True)}"
                        for slug in available_sources(context)
                    )
                )
            else:
                cursor = self.args.strip() if switch in {"next", "history"} else None
                page = project(
                    context, "history" if switch == "history" else "unread", cursor=cursor
                )
                if switch == "history":
                    sections = [("Notice history", page)]
                else:
                    sections = [
                        ("Awaiting your decision", [item for item in page if item.outstanding]),
                        ("Routine alerts", [item for item in page if not item.outstanding]),
                    ]
                lines = []
                for title, rows in sections:
                    lines.append(title)
                    lines.extend(
                        f"{r.notice.public_ref} [{r.label}] "
                        f"{'Pending decision' if r.outstanding else 'Read' if not r.unread else 'Unread'}: {r.text}"
                        for r in rows
                    )
                    if not rows:
                        lines.append("No notices. Source activity will appear here.")
                if getattr(page, "next_cursor", None):
                    switch_name = "history" if switch == "history" else "next"
                    lines.append(f"Next page: +notices/{switch_name} {page.next_cursor}")
                self.msg("\n".join(lines))
        except ValueError as exc:
            self.msg(str(exc))


class CmdFollowing(StrictSwitchMixin, MuxCommand):
    """List exact account and selected-character subscriptions."""

    key = "+following"
    locks = "cmd:all()"
    switch_options = ("stop",)

    def func(self):
        """Show the current projection or stop one listed enrollment."""
        try:
            context, _roster = following_context(self.caller, self.session)
            switch = self.switches[0] if self.switches else ""
            if switch == "stop":
                reference = self.args.strip()
                if not reference:
                    self.msg("Usage: +following/stop <reference>")
                    return
                result = stop_following(context, reference)
                if result is True:
                    self.msg("Follow stopped.")
                elif result is None:
                    self.msg("The follow could not be stopped. Please try again.")
                else:
                    self.msg("That follow is no longer available.")
                return
            if self.args.strip():
                self.msg("Usage: +following")
                return
            sections = list_following(context)
            lines = ["Following overview"]
            if sections["partial"]:
                lines.append(PARTIAL_RESULTS_MESSAGE)
            for label, scope in (
                ("Account subscriptions", "account"),
                ("Character subscriptions", "character"),
            ):
                if scope == "character" and context.character is None:
                    continue
                rows = sections[scope]
                lines.append(label)
                lines.extend(
                    f"{row['kind']}: {row['title']}"
                    + (
                        f" — stop with +following/stop {row['reference']}"
                        if row.get("reference")
                        else " (automatic while you own this plot)"
                    )
                    for row in rows
                )
                if not rows and not sections["partial"]:
                    lines.append("No subscriptions here.")
            if context.character is None:
                lines.append(
                    "Select a playable character on the website to view character subscriptions."
                )
            lines.append("Add subscriptions with +bb/subscribe, +plot/follow, and +follow.")
            self.msg("\n".join(line.replace("|", "||") for line in lines))
        except ValueError:
            self.msg("Following is unavailable.")


class CmdFollow(StrictSwitchMixin, MuxCommand):
    """Privately follow public tags and Lore regions for this character.

    Usage:
      +follow <name>
      +follow region/<name>
      +follow/list
      +follow/stop <name>

    A tag beginning with region/ or tag/ can be addressed as tag/<name>.
    New follows apply to future activity. Set delivery with +notices/settings.
    """

    key = "+follow"
    locks = "cmd:all()"
    switch_options = ("list", "stop")

    def func(self):
        from evennia_links.topics import Topic, catalog, parse_topic, topic_address

        from .topics import change_follow, list_follows

        try:
            context = from_command(self.caller, self.session)
            switch = self.switches[0] if self.switches else ""
            if switch == "list":
                if self.args.strip():
                    raise ValueError("Usage: +follow/list")
                follows = list_follows(context)
                known = catalog(context.character._state.db)
                addresses = [
                    topic_address(known.get(key, Topic(key, key.name))).replace("|", "||")
                    for key in follows
                ]
                self.msg(
                    "Topic follows:\n" + "\n".join(addresses) if addresses else "No topic follows."
                )
            elif switch == "stop":
                stopped = change_follow(context, parse_topic(self.args).key, stop=True)
                self.msg("Topic unfollowed." if stopped else "You do not follow that topic.")
            else:
                added = change_follow(context, parse_topic(self.args).key)
                self.msg("Topic followed." if added else "You already follow that topic.")
        except ValueError as exc:
            self.msg(str(exc))
