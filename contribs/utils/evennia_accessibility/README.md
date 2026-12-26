# evennia-accessibility

Reading at your own pace, screen-reader helpers, accessible Django form base classes, and MXP URL utilities for [Evennia](https://www.evennia.com/).

> ⚠️ This is a preview contrib in active development. APIs may change. Pin to specific commits if you depend on it.

## What it ships

- **Four screen-reader helpers** that gate on a per-account `screenreader_mode` option:
  - `uses_screenreader(caller)` — boolean test, tolerates None and account-less callers
  - `plain_list(rows, headers=None)` — em-dash or "Label: value" rendering for tabular data
  - `describe_icon(symbol, meaning)` — swap a decorative icon for its description
  - `describe_priority(level)` — readable priority labels alongside color cues
- **Two accessible Django form base classes** that auto-apply Bootstrap widget classes and `aria-describedby` wiring:
  - `AccessibleForm` — for non-model forms
  - `AccessibleModelForm` — for ModelForms
- **Four form template partials** for accessible rendering:
  - `_form_field.html` — label + widget + always-present error region + help text
  - `_form_errors.html` — non-field errors in an `aria-live="assertive"` summary
  - `_form_actions.html` — submit + optional cancel with sensible defaults; names the `acting_character` when one is given
  - `_acting_as.html` — "Posting as **Name**" for the character a form writes as, which the submit button's `aria-describedby` points at
- **An accessibility-focused stylesheet** (`accessibility.css`) with `.sr-only` utilities, focus-visible rings, `prefers-reduced-motion` + `prefers-color-scheme: dark` overrides, and the form rules that pair with the partials
- **The shared theme tokens:** the `--evennia-color-*` list every web contrib's stylesheet reads, so one host stylesheet rethemes all of their pages (see [Theme tokens](#theme-tokens))
- **`+readmode`, `+next` and `+catchup`**, so players can hold a busy room's lines and read them at their own pace (see [Read mode](#read-mode))
- **A `+screenreader` command** (alias `+sr`) so players can toggle the option without knowing `@option`
- **Two MXP URL helpers**:
  - `absolute_web_url(path)` — promote site-relative paths to absolute URLs via `SITE_URL`
  - `mxp_link(url, label)` — build `|lu<url>|lt<label>|le` for clickable in-game links

## Ambient effects (0.3)

`mutes_ambient(caller)` reads the per-account `mute_ambient_effects` Boolean.
It accepts accounts or characters. Register it in host settings:

```python
OPTIONS_ACCOUNT_DEFAULT["mute_ambient_effects"] = (
    "Mute effects arriving from other rooms or ambient channels.", "Boolean", False,
)
```

Add `evennia_accessibility.commands.CmdAmbient` to `AccountCmdSet` so it is
available before puppeting and merges into character commands. `+ambient` reports
the preference; `+ambient/mute` and `/unmute` change it. `@option` works too.
The option persists across characters, sessions and reloads. Missing registration
fails closed for remote consumers and the command reports the missing wiring.
NPCs without accounts have no preference. Consumers must apply this helper only
to ambient effects: an item used in the viewer's current room is scene content.
Crafting 0.2 is the first consumer; this package does not emit effects itself.

## Read mode

`+readmode/on` holds room lines for `+next` and `+catchup`. Poses, says, table
talk, crafted effects, movement, and combat and contest lines wait; every other
type, and anything untyped, is live. So are the reader's own lines, lines that
name them, lines aimed at them, and lines by characters they follow.

```python
# server/conf/settings.py
OPTIONS_ACCOUNT_DEFAULT["read_mode"] = (
    "Hold room lines until you read them with +next.", "Boolean", False,
)
OPTIONS_ACCOUNT_DEFAULT["read_names_live"] = (
    "In read mode, lines with your name arrive at once.", "Boolean", True,
)
ACCESSIBILITY_READ_QUEUE_LIMIT = 200  # optional; lines kept per queue

# typeclasses/characters.py
from evennia_accessibility.typeclasses import ReadModeCharacterMixin

class Character(SocialCharacterMixin, PosingCharacterMixin,
                ReadModeCharacterMixin, ObjectParent, DefaultCharacter):
    ...
```

Then run `evennia migrate`, and add `CmdReadMode`, `CmdNext` and `CmdCatchup`
from `evennia_accessibility.commands` beside `CmdScreenreader`.

- **MRO.** Put the mixin below every mixin whose `msg()` filters or formats
  text, and above the base character. What waits is then what would have been
  shown, with ignores, pose headers and highlighting already applied.
- **The marker.** Others see "(reading at own pace)" where a character's
  `reading_marker` is shown: evennia-posing's room listing and evennia-rp-combat's
  status. Without evennia-posing, add `ReadModeRoomMixin` to your room. The marker
  isn't in `get_display_name`, so it never reaches a pose or say.
- **Your own room lines.** A line waits only if its type is `pose`, `say`,
  `crafting_event`, `move`, `traverse` or `teleport`, or if its sender marks it
  with a kind in `typeclasses.QUEUED_KINDS`. Use
  `evennia_links.room_lines.marked` to say whose action a line is and whom it
  concerns; those players get it live. A follow matches only whose action it is, so
  name everyone who acted, such as both sides of a contest.
- **Scene links.** With evennia-scenes installed, `+catchup` links a scene's log if the
  website would open it for the player, by `EVENNIA_WEB_STAFF_LOCK` or
  `EVENNIA_WEB_STAFF_PREDICATE` and the character the website uses for them.
- **Storage.** Unread lines and follows are rows that belong to one account
  playing one character, so the next player of a character or NPC never sees
  them. They aren't in Django admin. A line is deleted when it's read or dropped
  by the limit, or with its account or character. Nothing is added while the
  player is disconnected.
- **Hooks.** A held line skips `at_msg_receive` when it arrives. The hook runs
  when the line is read, with `from_obj=None`, so a host that filters by sender
  there should do it in `msg()` above the mixin instead.
- **Failures.** If a line can't be queued it's delivered live, and the log gets
  the error's type but not the text. A held line is lost if the sender's
  surrounding transaction rolls back, so announce with `transaction.on_commit`.

## Install

Install directly from this repo with pip:

```bash
pip install -e "git+https://github.com/an0n-b1nary/evennia-contribs-staging.git#subdirectory=contribs/utils/evennia_accessibility&egg=evennia-accessibility"
```

If pip-from-subdirectory hits friction in your environment, fall back to copying the `evennia_accessibility/` directory directly into your game's local `contrib/` tree.

## Wiring

In your game's `server/conf/settings.py`:

```python
INSTALLED_APPS += ["evennia_accessibility"]

# Register the per-account screen-reader option.
# Format matches Evennia's OPTIONS_ACCOUNT_DEFAULT shape:
#   "key": ("description", "OptionClassName", default_value)
OPTIONS_ACCOUNT_DEFAULT["screenreader_mode"] = (
    "Render plain-text output suited for screen readers.",
    "Boolean",
    False,
)

# Optional — only needed if you use `absolute_web_url()` in email/Discord/external contexts.
SITE_URL = "https://your-game-domain.example"
```

Add the command to your cmdsets so players can toggle the option themselves:

```python
# commands/default_cmdsets.py
from evennia_accessibility.commands import CmdScreenreader

class CharacterCmdSet(default_cmds.CharacterCmdSet):
    def at_cmdset_creation(self):
        super().at_cmdset_creation()
        self.add(CmdScreenreader)

class AccountCmdSet(default_cmds.AccountCmdSet):  # optional: reachable out of character
    def at_cmdset_creation(self):
        super().at_cmdset_creation()
        self.add(CmdScreenreader)
```

```
+screenreader          show the current setting
+screenreader/on       enable plain-text output
+screenreader/off      back to standard formatting
```

The standard `@option screenreader_mode = True` works too. If the option isn't
registered in `OPTIONS_ACCOUNT_DEFAULT`, `+screenreader/on` tells the player it isn't
available and logs a warning naming this README, rather than raising.

## Compatibility

- **Bootstrap 4.** The form template partials use Bootstrap 4 class names (`form-group`, `form-control`, `font-weight-bold`, `btn`, `btn-primary`, `mt-4`, `mr-3`, `d-flex`, `align-items-center`). On a site running Bootstrap 5 (or without Bootstrap), visual polish on buttons and inputs will be unstyled, but the accessibility semantics (`sr-only`, `aria-describedby`, `role="alert"`, focus-visible rings) remain correct because they're provided by the contrib's own `accessibility.css` — that stylesheet doesn't depend on Bootstrap.
- **Evennia 6.0+, Python 3.12+.** The contrib uses PEP 604 union syntax in `isinstance` checks (`isinstance(widget, forms.HiddenInput | forms.MultipleHiddenInput)`); pre-3.10 interpreters won't parse it.

## Usage

### Screen-reader helpers

```python
from evennia_accessibility import uses_screenreader, plain_list, describe_icon, describe_priority

if uses_screenreader(self.caller):
    self.caller.msg(plain_list(rows, headers=["Name", "Time", "Status"]))
else:
    # normal EvTable rendering
    self.caller.msg(table.render())

# Swap decorative icons for their meaning
indicator = describe_icon("★", "Staff event") if uses_screenreader(caller) else "★"

# Pair priority colors with readable labels
label = describe_priority("urgent")  # "Urgent priority"
```

### Accessible form bases

```python
from django import forms
from evennia_accessibility import AccessibleForm

class FeedbackForm(AccessibleForm):
    subject = forms.CharField(label="Subject", max_length=200)
    body = forms.CharField(label="Body", widget=forms.Textarea, help_text="Optional context.")
```

Render in a template:

```django
{% load static %}
<link rel="stylesheet" href="{% static 'evennia_accessibility/css/accessibility.css' %}">

<form method="post">
  {% csrf_token %}
  {% include "evennia_accessibility/_form_errors.html" with form=form %}
  {% include "evennia_accessibility/_form_field.html" with field=form.subject %}
  {% include "evennia_accessibility/_form_field.html" with field=form.body %}
  {% include "evennia_accessibility/_form_actions.html" with submit_label="Send feedback" cancel_url=cancel_url %}
</form>
```

### MXP links

```python
from evennia_accessibility import absolute_web_url, mxp_link

href = absolute_web_url(f"/scenes/{scene.pk}/")
self.caller.msg(f"View scene: {mxp_link(href, '[↗]')}")
```

### Theme tokens

Every colour in the web contribs' stylesheets (boards, calendar, guides, jobs,
lore, maps, plots, regions, scenes, xp) is a CSS custom property whose fallback
is its usual colour, so with no tokens set the pages look as before. To retheme
them all, set the tokens on `:root` in your own stylesheet:

```css
/* web/static/website/css/custom.css */
:root {
  --evennia-color-text: #2b2118;
  --evennia-color-accent: #b5541c;
}

:root[data-theme="dark"] {
  --evennia-color-text: #ece4d8;
  --evennia-color-muted: #a99d8f;
  --evennia-color-surface: #1d1a17;
  --evennia-color-surface-alt: rgba(255, 255, 255, .06);
  --evennia-color-border: #3a332c;
  /* ...and the status pairs below */
}
```

Set only the tokens you want to change. Put them on `:root` (a dark-mode toggle
can set an attribute on `<html>`, as above), not on `body`: this stylesheet
resolves its own tokens on `:root`. A status `*-text` token has to read well
on its `*-bg` and on `surface`.

| Token | Default | Used for |
|---|---|---|
| `--evennia-color-text` | `#212529` | body text on `surface` |
| `--evennia-color-muted` | `#6c757d` | secondary text, empty states, quiet rules |
| `--evennia-color-surface` | `#ffffff` | a cell or panel that must be opaque |
| `--evennia-color-surface-alt` | `rgba(108, 117, 125, .1)` | a set-apart panel or a past calendar day |
| `--evennia-color-border` | `#dee2e6` | borders and dividers |
| `--evennia-color-accent` | `#4a90d9` | focus outline on scroll regions |
| `--evennia-color-success-bg` | `#d4edda` | an added diff line, today on the calendar |
| `--evennia-color-success-text` | `#155724` | text on `success-bg` |
| `--evennia-color-danger-bg` | `#f8d7da` | a removed diff line |
| `--evennia-color-danger-text` | `#721c24` | text on `danger-bg`, error text |
| `--evennia-color-neutral-bg` | `#e2e3e5` | a diff hunk header |
| `--evennia-color-neutral-text` | `#383d41` | text on `neutral-bg` |

This stylesheet follows the same tokens. When you set them, its text, accent,
error and fieldset-border colours come from `text`, `accent`, `danger-text` and
`border`. When you don't, they keep their own values, including the
`prefers-color-scheme: dark` ones. The focus ring stays high-contrast amber
unless you set `--evennia-a11y-color-focus-ring` itself.

Some contribs also have their own palette for things that aren't page chrome,
such as the map's canvas and markers (`--evennia-maps-*`; see that contrib's
README).

## Configurability

| Hook | Type | Purpose |
|---|---|---|
| `SITE_URL` | Django setting | Base for `absolute_web_url`. Unset → returns the relative path unchanged (works for webclient MXP, fails for external clients/email). |
| `read_mode`, `read_names_live` | Account options | `+readmode` and `+readmode/names`. Add both to `OPTIONS_ACCOUNT_DEFAULT` as shown in [Read mode](#read-mode). |
| `ACCESSIBILITY_READ_QUEUE_LIMIT` | Django setting | Most unread lines kept for one account and character. Default 200, minimum 1. |
| `screenreader_mode` | Account option | Read by `uses_screenreader(caller)`. Add to `OPTIONS_ACCOUNT_DEFAULT` as shown above. |
| `--evennia-a11y-color-danger` | CSS custom property | Default `#c0392b`. Override in your stylesheet to retheme error messaging. Other `--evennia-a11y-*` tokens follow the same pattern. |
| `--evennia-color-*` | CSS custom properties | The shared theme tokens; see [Theme tokens](#theme-tokens). The `--evennia-a11y-*` colours default to them. |

## Guide pages

The `guides/` directory holds player guide pages for
[evennia-guides](../evennia_guides/README.md): `accessibility` and `read-mode`. They explain
the system to players in general terms, without exact numbers, and link only to
pages this contrib or its required dependencies ship. With evennia-guides
installed they appear on its web guide; without it they're ignored. To restate
one for your game, add a page with the same key to `GUIDES_DIRS`.

## License

[BSD 3-Clause](../../../LICENSE) — matches Evennia upstream.

---

*Extracted from a source MUSH project at commit `7091d1e` on 2026-05-17.*

Command validation and room line marks require `evennia-links>=0.8.22`, installed automatically with this package.
