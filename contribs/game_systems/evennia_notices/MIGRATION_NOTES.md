# Migration notes

This is a new standalone contribution. No existing source tables, migrations,
read markers or pending queues change. `tests/` separates transactional,
concurrency and rendered-page contracts as the suite grows.

The initial migration was extracted from `makemigrations evennia_notices
--dry-run --verbosity 3`. Only the contrib migration was saved; the generated
Evennia proxy migration was discarded. Its ObjectDB dependency is `__first__`
and its account dependency uses Django's established swappable model dependency.

## Board post alert arbitration (0.1.7)

`0004_boardpostactivity_boardpostdelivery_and_more` adds account-scoped
canonical Board post claims, candidate paths, source grants and scoped Topics
group occupancy. Board and post identities are stored as soft integer/timestamp
references, so Notices remains installable without Boards. Existing Notices
tables are unchanged for older wheels.

`0005_backfill_board_post_activity` reconstructs history only from retained
Boards receipts with matching event payloads and retained Topics receipts with
their exact original outbox, canonical post subject and positively witnessed
account paths. Existing read, clear, inactive, suppression and delivery clocks
are copied where available. The migration creates no new Inbox notices. An old
Board alert without a usable retained event is not guessed or replayed.
