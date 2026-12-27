# Web UI conventions

This repository keeps each contrib self-contained. A web contrib may not rely on
the host game's CSS, design tokens, template partials, or custom template tags.
It may *read* the shared colour tokens below, always with their default as the
fallback, so it looks the same when the host defines none. Presentation rules
are mirrored in each contrib and checked by `scripts/check_templates.py`. Page
links and the filters in use are the exceptions: a contrib with a list that
spans pages or takes filters gets those from `evennia_links`, and requires it.

## Content and metadata

- Detail metadata uses a labelled definition list (`<dl>`, `<dt>`, `<dd>`). Every
  value has a visible or screen-reader label.
- Use `Not recorded` when a scalar value is absent and `Unattributed` when an
  author or creator is absent. A real system attribution remains `System`.
- Statuses are Bootstrap 4 badges with text. Colour is supplemental and never
  the only status signal. A status badge attached to an action link contributes
  its text to the link name; include the item label and status in `aria-label`
  when the visible link title alone does not say what the item is.
- Unread statuses use a visible `Unread` badge and counts use `N unread` on
  the applicable collection. Omit count badges at zero and use the collection's
  empty state.
- Player actions and staff actions appear in separate action groups. Staff-only
  controls remain protected by the view's existing permission checks.
- Empty states say what belongs in the collection and name the in-game command
  or web action that creates it when one exists.
- Player-facing pages do not print database primary keys or dbrefs. Public
  sequence numbers and revision numbers are descriptive content and may remain.

## Markup and CSS

- Use Bootstrap 4.6 classes for generic layout and controls.
- Contrib-specific classes are namespaced `evennia-<contrib>-*`.
- Put all contrib rules in `static/evennia_<contrib>/css/evennia_<contrib>.css`.
  Do not use inline `style=` attributes or embedded `<style>` blocks.
- Every data table is inside an `evennia-<contrib>-table-scroll` region with a
  useful accessible label and keyboard focus. The region owns horizontal
  overflow so a narrow viewport does not make the page wider.
- Below 640px, data tables use stacked rows with a visible label in every cell.
  Mirror the `evennia-<contrib>-table-stack` rules in each contrib's stylesheet.
  Keep the column headers visually hidden rather than removing them and retain
  explicit table/rowgroup/row/cell roles when CSS changes their display. Mobile
  labels carry `aria-hidden="true"` so assistive technology uses the original
  headers. Full-width empty-state cells do not need a label.
- The calendar's automatic display uses a chronological list on narrow screens
  and a month grid on larger screens. Explicit grid/list controls preserve the
  selected month and work without JavaScript.

## Paging

Every list that spans pages uses the page links in `evennia_links`. Copies of
them kept losing the reader's filters on page 2.

- Put `evennia_links.web_paging.PagedListMixin` before `ListView`, set
  `page_noun` to what the list holds ("tickets"), and include
  `evennia_links/_pagination.html`. A view with its own `Paginator` adds
  `paging_context(...)` to its context instead.
- Never write page links in a template. `check_templates.py` rejects `page=` in a
  link and the paginator lookups such links are built from, in contribs and in
  `example_game`.
- `?page=latest` is allowed. It opens a live scene's newest entries.
- The Notices inbox keeps its `?cursor=` link instead of page numbers.
- Set `paginate_by = SITE_PAGE_SIZE` to use the game's page size
  (`LINKS_WEB_PAGE_SIZE`, 20). Set a number only when a list needs its own size,
  as XP history does with 50. Scene logs show 25 entries.
- Filter a list by what the viewer may see before it is paged. The links show the
  total, so an unfiltered count would give away hidden rows.
- A game must have `evennia_links` in `INSTALLED_APPS` to use web pages with such
  lists. Say so in the contrib's README.

## Filters

A list declares its filters once, with `ListFilters` from
`evennia_links.list_filters`. The web page, the API and the game command read
that declaration.

- Put `evennia_links.web_filters.FilteredListMixin` before `PagedListMixin`.
  Build the form from `filter_fields`, so a partner's filter shows only when the
  partner is installed, and include `evennia_links/_filter_chips.html` after it.
- Filters combine, and the address is the query. Link a name or a tag to its
  filter with `{% querystring tag=tag.name page=None %}`, which keeps the other
  filters and goes back to the first page.
- Every filter in use has a chip that removes it. `other_filters()` adds chips
  for parameters the view reads itself.
- A value that can't be used shows no rows and says why. Never show the whole
  list instead.
- The empty state says whether the list is empty, nothing matches the filters, or
  a filter needs fixing.

## Colours and theming

Every colour in a web contrib's stylesheet is a CSS custom property with a
fallback, so one host stylesheet can retheme every contrib page (a dark mode, a
game's palette) without overriding individual rules. `check_templates.py`
rejects a bare colour.

- **Page colours** use the shared tokens, each with exactly this default:
  `color: var(--evennia-color-muted, #6c757d);`.
- **A contrib's own palette** (the map canvas and its markers, say) uses
  `--evennia-<contrib>-*` properties with any default.
- **A contrib never sets** a shared token. The host does, on `:root`.
- **Status colours are pairs.** A `*-text` token must read well on its `*-bg`
  and on `surface`.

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

`evennia-accessibility`'s own tokens default to these too, so it follows the
same host stylesheet. Adding a token means adding it to `SHARED_COLOR_TOKENS`
in `check_templates.py`, here, and in `evennia-accessibility`'s README; a test
keeps the three in step.

## Templates and tests

- Use `{% comment %}...{% endcomment %}` for multi-line template comments.
- A content loop has an `{% empty %}` branch or includes the contrib's empty
  state in that branch. An enclosing `{% if collection %}` with an `{% else %}`
  empty state also qualifies. The sweep checks all collections, including related
  managers and filtered or reversed lists. Structural collections (pagination,
  form fields, SVG geometry, and similar markup scaffolding) are explicitly
  excluded in `STRUCTURAL_LOOP_CONTEXTS`; iterator variable names are not exemptions.
- Web tests use `RequestFactory`, a module-level URLconf, and `response.render()`.
  They assert rendered text for both populated and empty states.
- New templates and CSS must be included by the package-data globs and verified
  in a built wheel; editable installs do not catch missing package data.
