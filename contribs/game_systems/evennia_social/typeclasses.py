# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Character and Room mixins for the social QoL layer.

Mix ``SocialCharacterMixin`` into your Character typeclass and
``SocialRoomMixin`` into your Room typeclass::

    from evennia_social import SocialCharacterMixin, SocialRoomMixin

    class Character(SocialCharacterMixin, DefaultCharacter):
        ...

    class Room(SocialRoomMixin, DefaultRoom):
        ...

This contrib hard-depends on ``evennia_posing`` (see pyproject.toml) and is
designed to be layered *on top* of it. If you also install
``evennia_posing``, put ``SocialCharacterMixin``/``SocialRoomMixin`` *before*
``PosingCharacterMixin``/``PosingRoomMixin`` in your MRO so ignore-filtering
runs before header/highlight processing::

    class Character(SocialCharacterMixin, PosingCharacterMixin,
                     ObjectParent, DefaultCharacter):
        ...

See README "Integration recipe" for the full wiring guide.

``SocialCharacterMixin`` drives ``+watch`` from ``at_pre_puppet``,
``at_post_puppet`` and ``at_pre_unpuppet``: a host Character that overrides
any of them must call ``super()``.
"""

from evennia.typeclasses.attributes import AttributeProperty

from evennia_links import room_lines

# Predefined hangout types for +hangouts directory.
HANGOUT_TYPES = (
    "bar",
    "eatery",
    "arena",
    "market",
    "park",
    "temple",
    "library",
    "plaza",
    "theater",
    "docks",
)


def _ignore_placeholder(msg_type):
    """Return a partial-visibility placeholder for an ignored player's message.

    Used by SocialCharacterMixin.msg() to replace content from ignored
    players with a muted indicator that preserves conversational context
    without exposing the actual content.
    """
    if msg_type == "say":
        return "|x[An ignored player said something.]|n"
    return "|x[An ignored player posed.]|n"


class SocialCharacterMixin:
    """Character mixin providing profile, page, ignore, summon/join,
    home-room, presence and watch state, plus the ignore-filtering half of
    the cooperative ``msg()`` chain.
    """

    # -- Visited rooms (feeds @tel's "visited" teleport mode) --
    visited_rooms = AttributeProperty(default=None, autocreate=False)

    # -- Short description shown in room listings via get_display_name() --
    short_desc = AttributeProperty(default="", autocreate=False)

    # -- Profile: always-present identity fields --
    profile_gender = AttributeProperty(default="Unspecified", autocreate=False)
    profile_ancestry = AttributeProperty(default="Unspecified", autocreate=False)
    profile_homeland = AttributeProperty(default="Unspecified", autocreate=False)
    profile_role = AttributeProperty(default="Unspecified", autocreate=False)
    profile_pronouns = AttributeProperty(default="Unspecified", autocreate=False)

    # -- Profile: optional fields --
    profile_bio = AttributeProperty(default="", autocreate=False)
    profile_quote = AttributeProperty(default="", autocreate=False)
    profile_rp_prefs = AttributeProperty(default="", autocreate=False)
    profile_custom_fields = AttributeProperty(default=None, autocreate=False)

    # -- Followed themes/tags: {name: {"public": bool, "detail": str}} --
    followed_themes = AttributeProperty(default=None, autocreate=False)

    # -- Page / +msg --
    last_pager = AttributeProperty(default=None, autocreate=False)
    last_pager_account = AttributeProperty(default=None, autocreate=False)
    last_page_seen = AttributeProperty(default=None, autocreate=False)

    # -- Summon / join --
    # {requester_char_id: {"type": "summon"|"join", "room_id": int, "timestamp": str}}
    pending_summon_requests = AttributeProperty(default=None, autocreate=False)

    # -- Home room --
    home_room = AttributeProperty(default=None, autocreate=False)

    # -- Presence: "findable" or "unfindable" --
    # Read and written through evennia_social.presence, never directly.
    presence_visibility = AttributeProperty(default="findable", autocreate=False)

    # -- Watch: list, standing hide, armed one-time hide, current connection --
    # Read and written through evennia_social.watch, never directly.
    watch_list = AttributeProperty(default=None, autocreate=False)
    watch_hide = AttributeProperty(default=None, autocreate=False)
    watch_hide_next = AttributeProperty(default=None, autocreate=False)
    watch_connection = AttributeProperty(default=None, autocreate=False)

    # -----------------------------------------------------------------
    # Visit tracking
    # -----------------------------------------------------------------

    def _record_visit(self):
        """Record current location in visited_rooms for @tel access."""
        if self.location:
            if self.visited_rooms is None:
                self.visited_rooms = set()
            visited = self.visited_rooms
            visited.add(self.location.dbref)
            self.visited_rooms = visited  # trigger Attribute save

    # -----------------------------------------------------------------
    # Hook overrides
    # -----------------------------------------------------------------

    def at_post_move(self, source_location, move_type="move", **kwargs):
        """Called after a successful move. Records the visit for @tel."""
        super().at_post_move(source_location, move_type=move_type, **kwargs)
        self._record_visit()

    def at_pre_puppet(self, account, session=None, **kwargs):
        """Before a puppet. A first session drops watch state a crash left."""
        result = super().at_pre_puppet(account, session=session, **kwargs)
        if not self.sessions.count():
            from evennia_social import watch

            watch.forget_stale_connection(self)
        return result

    def at_post_puppet(self, **kwargs):
        """Called after an Account puppets this Character.

        Records the current room as visited, notifies about unread pages
        received while offline, and alerts watchers of a new connection.
        """
        super().at_post_puppet(**kwargs)
        self._record_visit()
        self._notify_unread_pages()
        from evennia_social import watch

        watch.connection_started(self)

    def at_pre_unpuppet(self, **kwargs):
        """Before an unpuppet. The last session ending alerts watchers.

        Judged before ``super()``, while the account, session and location
        are still in place, so the alert matches what who showed.
        """
        if self.sessions.count() == 1:
            from evennia_social import watch

            watch.connection_ending(self)
        super().at_pre_unpuppet(**kwargs)

    def _notify_unread_pages(self):
        """Run Social's standalone and transient guest reminders."""
        from .notices import puppet_reminder

        puppet_reminder(self)

    def msg(self, text=None, from_obj=None, session=None, options=None, **kwargs):
        """Filter content from ignored players before it reaches the
        pose-header/highlight processing done by PosingCharacterMixin (or
        any other mixin layered below this one).

        Staff (Builder+) senders bypass ignore filters. Whispers and pages
        from ignored players are suppressed entirely; poses/says are
        replaced with a muted placeholder that preserves conversational
        context without exposing the content.
        """
        replaced = ""
        if text and from_obj and self.account and from_obj != self:
            if isinstance(text, tuple) and len(text) >= 2:
                msg_text, msg_opts = text[0], text[1]
            else:
                msg_text, msg_opts = None, {}

            msg_type = msg_opts.get("type", "")

            if msg_text and msg_type in ("pose", "say", "whisper", "page", "ooc", "crafting_event"):
                from evennia_social.ignore import HIDDEN, NONE, ignore_level

                level = ignore_level(self, from_obj)
                if level != NONE and msg_type in ("whisper", "page"):
                    return
                if level == HIDDEN:
                    # Crafting event suppression predates named ignores. Keep
                    # that behaviour for hidden senders; exceptions show it.
                    if msg_type == "crafting_event":
                        return
                    text = (_ignore_placeholder(msg_type), {**msg_opts, "type": "system"})
                    replaced = msg_type

        # Below, a placeholder is still the kind of line it stands in for.
        with room_lines.marked(kind=replaced):
            super().msg(text=text, from_obj=from_obj, session=session, options=options, **kwargs)

    def receive_table_talk(
        self, rendered_text, *, source, responsible, session=None, source_name=None
    ):
        """Apply one combined NPC/player ignore decision before Posing formats it."""
        text, replaced = rendered_text, ""
        if isinstance(text, tuple) and len(text) >= 2 and text[0]:
            msg_opts = text[1]
            msg_type = msg_opts.get("type", "")
            if msg_type in ("pose", "say"):
                from evennia_social.ignore import HIDDEN, responsible_ignore_level

                if responsible_ignore_level(self, source, responsible) == HIDDEN:
                    text = (_ignore_placeholder(msg_type), {**msg_opts, "type": "system"})
                    replaced = msg_type
        receiver = getattr(super(), "receive_table_talk", None)
        with room_lines.marked(kind=replaced):
            if callable(receiver):
                return receiver(
                    text,
                    source=source,
                    responsible=responsible,
                    session=session,
                    source_name=source_name,
                )
            return super().msg(text=text, from_obj=source, session=session)

    def channel_msg(self, message, channel, senders=None, **kwargs):
        filtered = _filter_channel_message(self, message, channel, senders)
        if filtered is None:
            return
        message, senders = filtered
        return super().channel_msg(message, channel, senders=senders, **kwargs)

    def get_display_name(self, looker=None, **kwargs):
        """Returns the character's display name, with short_desc if set.

        Format: "Name - short description"
        e.g., "Korben - a tall man in a red cloak"
        """
        name = super().get_display_name(looker=looker, **kwargs)
        if self.short_desc:
            name = f"{name} - {self.short_desc}"
        return name


class SocialRoomMixin:
    """Room mixin providing hangout-directory designation, per-room teleport
    access control, and the room mood shown under the description.
    """

    # -- Hangout designation: one of HANGOUT_TYPES, or None --
    hangout_type = AttributeProperty(default=None, autocreate=False)

    # -- Teleport access: "public", "private", or "secret" --
    allow_teleport = AttributeProperty(default="public")

    # -- Mood: one line of atmosphere, set with +mood (see mood.py) --
    room_mood = AttributeProperty(default="", autocreate=False)
    # Key of the character who set it, kept for attribution.
    room_mood_setter = AttributeProperty(default=None, autocreate=False)

    def get_display_desc(self, looker, **kwargs):
        """Room description, with the mood (and who set it) underneath when set."""
        desc = super().get_display_desc(looker, **kwargs)
        if self.room_mood:
            byline = f" |x(set by {self.room_mood_setter})|n" if self.room_mood_setter else ""
            desc = f"{desc}\n\n|w[Mood]|n {self.room_mood}{byline}"
        return desc


def _filter_channel_message(viewer, message, channel, senders):
    """Project a whole line without changing the channel's other recipients."""
    from evennia_links.ignoring import ignore_mode

    kind = "ic_channels" if getattr(channel, "is_ic", False) else "channels"
    modes = [ignore_mode(viewer, sender, kind) for sender in senders or ()]
    if "hide" in modes:
        return None
    if "placeholder" in modes:
        # The incoming message already includes names, emotes and a prefix.
        # Rebuild it completely, including safe attribution for later mixins.
        # Muted like room placeholders, so no pose can imitate it exactly.
        return f"{channel.channel_prefix()}|xAn ignored player said something.|n", []
    return message, senders


class SocialAccountMixin:
    """Filter channel delivery to account subscribers, before DefaultAccount.

    Filter at channel_msg rather than at_pre_channel_msg: Evennia 6 aborts
    the whole broadcast if a subscriber's pre-hook returns None.
    """

    def channel_msg(self, message, channel, senders=None, **kwargs):
        filtered = _filter_channel_message(self, message, channel, senders)
        if filtered is None:
            return
        message, senders = filtered
        return super().channel_msg(message, channel, senders=senders, **kwargs)
