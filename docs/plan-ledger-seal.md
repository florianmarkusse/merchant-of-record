# Plan: a journal entry is sealed once it commits

## Where this stands

Decided, nothing is built or deployed. **Next: step 1.** It depends on nothing and
nothing waits for it, so it fits between other work; it is to be built before
the first prod deploy. No decision is open.

Before starting: `git fetch`, and take the next free migration number from
`origin/main`, as other work adds migrations too. Its full checks run before the
commit, and the migration is applied to `mor_dev` and `mor_sandbox` once pushed.

## The gap

The triggers on `journal_entry` and `journal_line` refuse a change, a delete and an
entry that does not balance. They do not refuse a later transaction that adds lines
to a committed entry, as long as those lines balance. No code does this today:
`mor.ledger.store.record_entry` is the only writer. An invariant no code may
break belongs in the database (`design-architecture.md` §4). Found by reading the
triggers; the step's first test shows it.

## The design

- `journal_entry` gets `line_count integer NOT NULL CHECK (line_count >= 2)`, which
  `record_entry` writes with the entry.
- `ledger_check_entry`, run at commit, requires exactly that many lines, in place of
  at least two. An added line then fails, and the count cannot be raised, as the
  entry cannot be updated.
- The migration fills `line_count` for the entries there are, with
  `journal_entry_append_only` off inside its transaction. It is the only one that
  may do so.

## Steps

### 1. Seal the entries

Tier: standard — the design above names the column, the check and the tests.

Tests in `tests/ledger/test_store.py`: balanced lines added to a committed entry are
refused (seen to fail first), and so is an entry whose count is not its number of
lines. The migration is tried on a database that holds entries.
