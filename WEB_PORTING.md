# Porting the sandbox web structure into a host game

The sandbox's navigation, homepage, and viewer policy are game-directory code.
A host game can adapt them independently of installing the contrib packages.
Pin the reference revision: `30cc02b497b9876f5e4dea99a9396dd9d8c124d6` contains
the structural pass through mobile layouts. Installing a contrib alone does
not install this shell.

## Navigation and homepage

Use `example_game/web/website/nav.py` and `context_processors.py` as the starting
point. Register the processor in the host's template settings and adapt the
menu template to the resulting groups and account links. Record every landing
route in the table, including maps and regions. Keep the host's route names:
some contribs use namespaces and some use bare names. Reverse routes in Python
and omit unavailable destinations so one missing feature cannot break the shell.

Keep public, authenticated, and staff gates, and determine staff access with
the same predicate the destination views use. Test anonymous visitors, ordinary
accounts, builders, superusers, and intentionally conflicting Django flags.
Active links need tests on detail pages as well as list pages. Preserve keyboard
navigation, the skip link, landmarks, and the host's visual identity.

Adapt `example_game/web/website/views/index.py`, `website/index.html`, and the
homepage partials for the live-scene, upcoming-event, map, recent-activity, and
current-arc widgets. The installed-package inventory is specific to this demo.
Keep the owning views' visibility rules, documenting each queryset's origin.
An empty widget explains what will fill it. A missing optional app or route
degrades gracefully. Place game activity before engine information.

The map widget chooses a static map for anonymous visitors and a live map for
authenticated accounts when the tile API is mounted. Preserve this choice in
custom landing-page links: a live map needs an authenticated account, though it
does not require a selected character. Game-specific named-plane shortcuts belong
in the host's menu composition. The reference menu labels the plane list **All
Maps** and puts **Happening Now** before **All Scenes** under Events.

## Staff dashboard

`example_game/web/website/staff_dashboard.py`, `views/staff.py` and
`website/staff_dashboard.html` show what is waiting in each staff queue. They are
newer than the revision pinned above, so take them from a later one, along with
`nav.py`'s `DJANGO_STAFF` gate. They need these contrib versions or later: Jobs
0.8.1, Crafting 0.12.2, Moderation 0.2.2, Lore 0.10.9, Building 0.7.2, NPCs 0.3.3,
RP tracker 0.4.1, Economy 0.5.4, Chargen 0.6.2 and Resources 0.3.2. An older
contrib without its count function logs an error on every load and its line is
left out.

To add a line, add an `Entry` to a group in `QUEUE_GROUPS`: a label, the dotted
path of a count function, and either a route name or, for a queue with no page, a
command. The function must count the same queryset the page or command lists, and
must not write. An entry marked `part` is indented and counts a subset of that
list. Return `None` when the queue does not apply in the host game: the line is
left out quietly. An exception also leaves the line out, but logs it. Zero
means the queue is empty and is shown.

The page and its lines use the staff predicate from the navigation, not Django's
`is_staff` flag. That flag separately decides whether the admin links appear, so
test accounts with only one of the two.

## Admin index

The Django admin index and its sidebar are grouped by staff task instead of by
app. Take these files from a revision newer than the one pinned above:

- `example_game/web/admin/apps.py` and `site.py`: the admin app and site;
- `example_game/web/templates/admin/app_list.html` and `base_site.html`;
- `ADMIN_GROUPS`, `ADMIN_HISTORY` and `ADMIN_OTHER` from
  `example_game/web/website/staff_dashboard.py`;
- `example_game/world/sandbox/test_admin_index.py`.

In the settings, replace Evennia's admin entry in `INSTALLED_APPS`, in place:

```python
INSTALLED_APPS[INSTALLED_APPS.index("evennia.web.utils.adminsite.EvenniaAdminApp")] = (
    "web.admin.apps.SandboxAdminApp"
)
```

Do not assign a new list: Evennia's test classes hold the original one, and would
lose the host's apps. The sandbox wraps this in a `find_spec` check for its own
upgrade tests. Leave that out, so that a missing module is an error.

The sandbox sets `EVENNIA_ADMIN = False`. With Evennia's default, `True`,
`/admin/` is Evennia's own front page and the grouped index is at
`/admin/django/`. The sidebar is grouped either way.

Each table entry is `"app_label.ModelName"`, with the model's exact
capitalization, and rows appear in table order. Put a model in:

- `ADMIN_GROUPS`, under the task staff open it for;
- `ADMIN_HISTORY`, for rows that record what already happened and that staff do
  not work on. These are shown after the task groups, in a section that starts
  closed on the index and stays expanded in the sidebar so filtering can find
  its models;
- `ADMIN_OTHER`, to leave it under "Other" on purpose.

An entry whose contrib is not installed is skipped, and a group with nothing to
show is left out. A registered model in none of the tables still appears, under
"Other", but the test fails until it is given a place. Add the host's own models
to the tables and drop the entries it does not register: another test fails on
those, to catch misspellings. Some of the page tests use the sandbox's boards,
plots, maps and regions; change those to apps the host has. With
`EVENNIA_ADMIN = True`, also change `"/admin/"` to `"/admin/django/"` throughout
the test file. The host's model permissions still decide what each viewer sees.
Each app's own page, and every list and form, keeps its address.

The header links to the staff dashboard for viewers who can open it. The link
needs the `site_menu` context processor from the navigation section and a route
named `staff-dashboard`; without either, it is left out.

Both templates are based on Django 6.0's own. Compare them with Django's when
upgrading it.

## Viewer policy and template conventions

The reference web staff policy is mirrored in the sandbox and contrib permission
modules. `EVENNIA_WEB_STAFF_PREDICATE` is an authoritative host hook;
`EVENNIA_WEB_STAFF_LOCK` defaults to `cmd:perm(Builder)`. Import failures and
predicate exceptions fail closed. Apply the policy to navigation and page
interiors together, preserving the destination's access checks.

Adapt [UI_CONVENTIONS.md](UI_CONVENTIONS.md) and `scripts/check_templates.py` to
the host template tree. Keep compilation, multi-line comment and self-inclusion
checks. The markup checks currently select contrib paths and namespaces;
explicitly retarget them for host templates instead of copying the selector
unchanged. Use the host's CSS prefix and existing theme. Preserve labelled
metadata, attribution wording, status text, separate staff controls, helpful
empty states, table overflow regions, and mobile cell labels. List pages take
their page links from `evennia_links/_pagination.html` through
`evennia_links.web_paging`; keep the check that rejects hand-written ones.

Run the sweep in hooks and CI with `--require-django`. Add focused regressions
for rejected markup. Compile-only tests do not resolve includes or reverse URLs:
each affected view also needs `RequestFactory` tests calling `response.render()`
for populated and empty states.

## Readable live scenes

Use `evennia_scenes/views.py`, its reading partial and `live_scene.js`, API views,
and live-scene tests as the behavioral reference. Adapt imports, route names,
and host-specific model relationships rather than replacing files wholesale.

Keep the finished archive and live list separate. Live details default to the
latest log page and show status and participants. Polling rechecks access on
every request, returns safely rendered content, and stops when the scene closes
or access fails. A manual reload works without JavaScript. Keep private
responses out of shared caches.

Retain the existing fail-closed privacy predicate: public and pose-private tiers
are readable; other tiers are readable only by invited characters, the scene's
creator and staff (`permissions.can_view_scene`).
Unknown tiers and archived scenes must stay protected. The authenticated API
keeps its archive default and permits explicit live status filtering and live
detail/log retrieval only for its existing readable privacy tiers.

Link the homepage and active map overlays to the same permitted destinations.
Cover private content, changed privacy, revoked invitations, deleted and OOC
entries, pagination, missing partner routes, and scene closure. Verify desktop
and mobile page widths and the no-JavaScript path with an isolated fixture game.

## Tracking private host work

Keep source-specific paths, findings, and issue links in the host repository.
Use `scripts/file_issue.py --private` on the create/comment subcommand with an
explicit `--repo owner/name` for a verified private target. The wrapper still
reports pattern hits and fails if visibility or patterns cannot be verified.
Public issues and commits retain the normal anonymity checks.
