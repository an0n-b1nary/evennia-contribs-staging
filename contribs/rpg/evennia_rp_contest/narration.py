# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Only trusted templates enter msg_contents; player text is mapping data."""

from evennia_links import room_lines
from evennia_rp_contest import conf
from evennia_rp_rules.ruleset import get_ruleset
from evennia_rp_rules.vocabulary import get_vocabulary

MESSAGE_TYPE = {"type": "rp_test"}


def emit(room, template, mapping, *, actor=None, others=(), about=()):
    """Send one public room line.

    *others* are whose action it is besides the actor, and *about* whom else it concerns.
    """
    if room is not None:
        with room_lines.marked(kind="contest", by=(actor, *others), about=about):
            room.msg_contents((template, MESSAGE_TYPE.copy()), mapping=mapping, from_obj=actor)


def tag_name(key):
    tag = get_vocabulary().get(key) if key else None
    return tag.name if tag else key or ""


def test_values(record):
    ruleset = get_ruleset()
    stat = ruleset.stats.get(record.stat)
    return {
        "actor": record.actor_name,
        "stat": stat.name if stat else record.stat,
        "tag": f" ({tag_name(record.tag)})" if record.tag else "",
        "challenge": f" on #{record.challenge.number}" if record.challenge_id else "",
        "alternative": " (alternative approach)" if record.alternative else "",
        "attempt": f" (attempt {record.attempt_no})" if record.attempt_no > 1 else "",
        "outcome": record.detail["outcome"]["label"],
        "comment": f" — {record.comment}" if record.comment else "",
        "ratings": f" [{record.rating_display} vs {record.difficulty}]"
        if conf.get("RP_CONTEST_SHOW_RATINGS_TO_ROOM") and not record.detail.get("binding")
        else "",
    }


TEST_TEMPLATE = (
    "{actor} tests {stat}{tag}{challenge}{alternative}{attempt}: {outcome}.{ratings}{comment}"
)


def public_text(record):
    """Plain public line for a scene log; never includes the hidden breakdown."""
    if record.record_type == record.RecordType.OPPOSED:
        return OPPOSED_TEMPLATE.format_map(opposed_values(record))
    return TEST_TEMPLATE.format_map(test_values(record))


def announce_test(record, *, result=None):
    emit(record.room, TEST_TEMPLATE, test_values(record), actor=record.character)


def opposed_values(record):
    ruleset = get_ruleset()
    actor_stat = ruleset.stats.get(record.stat)
    target_stat = ruleset.stats.get(record.opponent_stat)
    result = {
        "actor": record.actor_name,
        "actor_stat": actor_stat.name if actor_stat else record.stat,
        "actor_tag": f" ({tag_name(record.tag)})" if record.tag else "",
        "actor_comment": f" — {record.comment}" if record.comment else "",
        "opponent": record.opponent_name,
        "opponent_stat": target_stat.name if target_stat else record.opponent_stat,
        "opponent_tag": f" ({tag_name(record.opponent_tag)})" if record.opponent_tag else "",
        "opponent_comment": f" — {record.opponent_comment}" if record.opponent_comment else "",
        "verdict": {
            "win": "wins",
            "loss": "loses to",
            "draw": "draws with",
        }.get(record.outcome_key, "contests"),
        "ratings": "",
    }
    if conf.get("RP_CONTEST_SHOW_RATINGS_TO_ROOM"):
        result["ratings"] = f" [{record.rating_display} vs {record.opponent_rating_display}]"
    return result


OPPOSED_TEMPLATE = (
    "{actor} ({actor_stat}{actor_tag}) {verdict} {opponent} "
    "({opponent_stat}{opponent_tag}){ratings}."
    "{actor_comment}{opponent_comment}"
)


def announce_opposed(record):
    """Emit the one shared, safe room line for an accepted opposed contest."""
    emit(
        record.room,
        OPPOSED_TEMPLATE,
        opposed_values(record),
        actor=record.character,
        others=(record.opponent_id,),
        about=(record.opponent_controller_id, record.actor_controller_id),
    )


def announce_challenge(challenge, *, verb, actor=None):
    ruleset = get_ruleset()
    stat = ruleset.stats.get(challenge.stat_key)
    suggestion = ""
    if stat:
        suggestion = f" Suggested: {stat.name}"
        if challenge.tag:
            suggestion += f"/{tag_name(challenge.tag)}"
        suggestion += "."
    emit(
        challenge.room,
        "{actor} {verb} challenge #{number} ({difficulty}){once}: {prompt}{suggestion}",
        {
            "actor": actor.key if actor else "The system",
            "verb": verb,
            "number": challenge.number,
            "difficulty": challenge.difficulty,
            "once": " (once)" if challenge.once else "",
            "prompt": challenge.description,
            "suggestion": suggestion,
        },
        actor=actor,
    )
