# Brief: read-only simplification survey

Repo: /home/florian/Desktop/merchant-of-record-2 (Python merchant of record). Run everything from there.
You are READ-ONLY: do not edit, create or delete any file in the repo, commit, stash, run tests,
migrate, touch a database, reach a server or the network, or start other agents. Your report is the
only output; the parent verifies it and makes all changes later.

Goal: changes that leave NET LESS code that is at least as clear. Read all of your area, whole files
(`git ls-files` for the lists), and AGENTS.md first. Open the matching docs/design-*.md where you need
the reason for a behaviour. Follow callers and callees outside the area as far as a proof needs, but do
not review them. Constraints are in every file of migrations/, not only the 0039 baseline.

## Look for
1. Over-defensive validation: already guaranteed (msgspec decoding, a type, a CHECK/foreign key/unique,
   a lock, the caller), or whose absence gives an acceptable error downstream.
2. Functions more general than their callers need: a parameter always given the same value, dead branches.
3. Helpers used once that read better inline. One that names a real concept stays.
4. Repetition inside the area, or of something that exists elsewhere in the repo, where merging saves
   lines AND reads better.
5. Tests that are redundant or of too little value.
6. Dead code, fields nobody reads, needless intermediate records. The pilot found much here: a private
   `_XRow` copied field by field into an identical public record (use the public record as `row_type`);
   a review.py with its own record and query beside a store function reading the same rows; two
   functions reading the same row by the same key; mirrored functions differing in one word.
Shared packages: /home/florian/Desktop/conventions (read only). Say when something already exists there,
or is generic enough to move there, with evidence of a similar piece in another project under ~/Desktop
from a targeted rg. Never open .env, data/ or secrets, and do not read other projects broadly.

## Bar
- file:line for every site, the change, and an estimated net saving after shared code, imports, calls.
- A validation: what guarantees it (file:line), or the exact error without it and why it is acceptable.
  On money, idempotency, concurrency and vendor input, a cheap guard STAYS unless a constraint or
  decoder gives the same protection; a few lines there are not worth it. Unsure = uncertain list.
- A test: the test that still covers it (file:line), and the one-line production change that must make
  that surviving test fail. Fuzzers that sometimes reach a case are weak cover. In the pilot two of
  three proposed deletions were wrong: a rule's only direct test stays, and a test that cannot fail is
  to be FIXED, so list it separately, not as a deletion.
- `drain` in tests/payments/support.py ignores Failed deliveries: do not count on it to catch a crash.
- A merge: a sketch of the signature and why it is clearer. No flags or callbacks to force a fit.
- "Unused": rg src, tests, tests_browser and scripts before you say so.
- Repetition the rules require is no finding: no inheritance or service classes, no import aliases,
  reflection or partial, exhaustive match with every case, typed ids, Locked... types, literal SQL,
  straight-line code. Registries with one function per operation are deliberate.
- "Nothing here" is valid. Do not pad. Likely bugs go in their own short list.

## Already found (do not report again; name further sites in a line)
Test harness: shared run/replay code of tests/concurrent, tails of flow machines, catch_up/run_only
loops, fault counts, advisory-lock checks, duplicate `_party`/`_facts`/`stranger_auth`/`pay_again`,
`script` in tests/payments/psp_calls.py, try/finally aclose. Refunds, disputes and returns are done.
`_grid` is six copies in src/mor/web, `_post` three in the entries.py files, `_new_id` in dev_vendors.
`read_psp_account` followed by `assert ... is not None`: about a dozen sites.

Clone hints: `python3 -I /tmp/claude-1000/s/624291951454/scratchpad/clones.py /home/florian/Desktop/merchant-of-record-2`
(identical and same-shape functions; same shape is only a hint).

## Report
Write the full report (at most about 1,300 words) to the file your task names, under
/tmp/claude-1000/s/624291951454/scratchpad/reports/ (the one file you may write). Hand back at most 200 words: totals, the
five largest findings, likely bugs, tests proposed for deletion.

Full report:
A. Findings by net lines times confidence, each high or medium, `src` and tests apart.
B. Uncertain: worth a decision, with what is unknown.
C. Notes on patterns that probably repeat in other areas; candidates for the shared packages.
D. Rightly left alone, a few lines.
E. Totals: lines read in full, what in the area you did NOT read, high-confidence net sum for src and
   for tests; likely bugs and tests that cannot fail.
