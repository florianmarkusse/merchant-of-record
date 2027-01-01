# Plan: tools that make sessions shorter

Sessions on this project run out of context, write the same test setup again each time and
hear of simple mistakes late. These steps build what they lack.

## Where this stands

Nothing is built. All steps are agreed with the owner. **Next: step 1**, in the conventions.
Steps 1 to 3 come before 2a of `plan-one-checkout.md`, which changes the payment page and needs
all three. Step 4a depends on no other step, and 4b builds on it.

Waiting on the owner, for step 4b: a mailbox that gets nothing but the sign-in codes, and
enrolling its staff person on the sandbox.

Every `ssh` goes on asking first. A command that could only look at the test servers was
considered and left out for now: 3 of 149 sessions reached a server.

## Why

Measured over the 149 Claude Code sessions of 18-Dec-2026 to 01-Jan-2027:

- The 117 that built a plan step peaked at a median of 307,000 tokens, and 45 ran out and went
  on from a summary. The median session read 340,000 characters before its first edit. Over
  half of what they read was source and tests; the rules were a small part.
- 51 wrote their own commands to copy the tree, 29 turned off Hypothesis's shrinking by hand
  and 38 worked with the fuzzers' reach files.
- Of the 39 failing test files counted in failed full checks, 25 were structural: module
  state, typed checks, row order, the coverage ledger and accessibility. Alone these take 36
  seconds; the whole suite took about 6.5 minutes in the last sessions.
- 24 wrote their own script for screenshots.
- 3 reached a server, in about 24 commands. The browser cost more: sessions stopped for a
  sign-in, and screenshots of a Chrome window that was not visible timed out.

After five plan steps built with these tools, compare the peak and the characters read before
the first edit with the numbers above. What did not help goes.

## Steps

### 1. Structural tests first

Repo: conventions

Tier: heavy — the shared hook, and every project's full checks.

- A project lists its structural test files in `[tool.conventions]`. `agent_hook.py checks`
  runs them after the fast checks and before the other tests, and stops when one fails.
  `run_full_checks` and `tests_pass` in `hooks/agent_hook.py` are where that goes.
- A subcommand of its own runs them alone, for use while building.
- The rest of the suite leaves them out, so nothing runs twice. A pass of both is what the
  commit gate records, and each has its own entry in the cache.
- The list is refused when it names a file that does not exist. A project without one runs as
  today.
- Here the list is `tests/test_module_state.py`, `tests/test_typed_checks.py`,
  `tests/row_order`, `tests/test_coverage_ledger.py`, `tests/test_soak_targets.py`,
  `tests/db/test_schema.py` and `tests/web/test_accessibility.py`.
  `.ai/rules/commands-and-tests.md` then says to run them before the full checks.
- Time the full checks before and after, on an idle machine. Why the suite takes as long as it
  does is not known: a run on a busy machine, without the hook's grouping of tests, took 23
  minutes.

### 2. Side-by-side trials

Repo: conventions

Tier: heavy — a shared package, used to judge fuzzers.

One command in `fuzz-check` for what sessions script by hand
(`.ai/rules/commands-and-tests.md`, Trying a change):

- It copies the tree, uncommitted work included, once per trial, in the folder the hooks give a
  session for large files. File names may have spaces, and a deleted file is left out.
- Each copy has its own test cluster, and the command proves that a trial imports the copy's
  code before it counts the result.
- A trial is a test with a seed and a number of examples, and may plant a bug: a text replaced
  in a file. It fails when the text is not there exactly once. Planted bugs run without
  shrinking.
- Planted bugs are reported as caught or missed. Caught means failing on an assertion: an
  import error, a time limit or a cluster that did not start is neither.
- It compares the reach of each milestone with that of another commit on the same seeds.
- It prints a short verdict, keeps the full logs, and removes its copies and clusters when it
  ends, stopped halfway included. It limits how many run at once by the machine's load.
- Try it on a bug an earlier session planted and caught, one that was missed, a text that
  does not match and a copy that imports the wrong code.

### 3. Screenshots of pages

Tier: standard — joins `tests/web/page_states.py` and Playwright, which both exist.

- One command takes a route, or a route and a state, and writes screenshots at 390 and 1200
  pixels, light and dark, with the stylesheets of this tree, or of another commit beside them.
- It uses made-up data only, and writes to a folder that is given to it.
- The invoice is also written as a PDF, with 1 and 100 lines.
- `.ai/rules/commands-and-tests.md` names the command instead of describing the work.

### 4a. Signed in on the local server

Tier: standard — the sign-in helpers of the browser tests, as a command.

- One command opens the local server in Playwright's browser as a staff person or as somebody
  of a merchant, made for it, as `tests_browser/signing_in.py` does. It goes through the real
  sign-in, adds no way around it, and takes no address: it knows this machine's.
- The signed-in state is kept in the session's own folder and goes with it.
- `.ai/rules/commands-and-tests.md` says what the shop platforms need, whose admin stays in the
  owner's Chrome, as Playwright would need the owner's passwords and passkeys: a step opens
  every site it will use at its start, and asks once for all missing sign-ins and for a visible
  Chrome window.

### 4b. Signed in on the sandbox

Tier: heavy — secrets on the laptop, and who may act on a server.

The same command with `sandbox` in place of the local server, for our own pages there:

- **People of its own, never the owner's.** One staff person and one person of a demo merchant,
  each with an address used for nothing else. What they do is recorded under their own id, and
  `python -m mor.staff revoke` or the merchant's page ends their access at once.
- **The real sign-in, unchanged**: the code from the email and, for staff, the authenticator
  code. The command reads the one from a mailbox that gets nothing else and makes the other from
  the staff person's own secret. No test login is added to the app, as one could reach
  production.
- **The secrets** (the mailbox's password and the authenticator secret) are in a file outside
  the repo that only the command reads. It never prints them or a code, and the saved session
  goes with the session's folder.
- **Never production.** The sandbox's address is fixed in the code and the command takes no
  other. Production has its own database, where these people do not exist, and there
  `mor.staff enroll` and a merchant's page refuse their addresses, with a test for each.
- **What it may do** is what those people may do on the sandbox, where payments, payouts and
  carriers are fake. The demo shops are there to be changed: a session may try things in them
  without asking, and says at its end what it left changed.
- The owner makes the mailbox and enrolls the staff person, once.
