# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Plain text and links for lists shown in the game.

Names, titles and tags are shown as plain text: put them through ``plain``. To
make one clickable, give it to ``command_link`` as typed, not through ``plain``.
"""

import re

_CONTROL = r"\x00-\x1f\x7f-\x9f\u2028\u2029"
_CONTROLS = re.compile(f"[{_CONTROL}]")
_LINK_MARKS = re.compile(r"\|+(?=l[cteu])")
# A command is linked only when it reads the same in every client. The webclient
# makes its own link of a web address, so a command holding one isn't linked.
_NOT_LINKED = re.compile(rf'[|{{<>&"\\;{_CONTROL}]|\b(?:ftp|www|https?)\W')
_NOT_IN_ADDRESS = re.compile(rf'[|{{<>"\\\s{_CONTROL}]')


def plain(value):
    """Return `value` as text to show exactly as written, on one line."""
    text = _LINK_MARKS.sub("", _CONTROLS.sub(" ", str(value)))
    return text.replace("|", "||").replace("{", "{{")


def command_link(command, label):
    """Return `label` as a link that types `command`.

    A command with characters that don't belong in a link gives only the label.
    """
    if _NOT_LINKED.search(command):
        return plain(label)
    return f"|lc{command}|lt{plain(label)}|le"


def web_link(url, label):
    """Return `label` as a link to a web page. Clients without links show `url`."""
    if _NOT_IN_ADDRESS.search(url):
        return plain(label)
    return f"|lu{url}|lt{plain(label)}|le"
