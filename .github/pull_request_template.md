<!-- GitHub puts the pull request's title above this, so its sections start at the second level.
The rules for title and text are in CONTRIBUTING.md under "Wording" and "Pull requests". Each
paragraph and each bullet is a single line, since GitHub shows every line break here. -->
## Summary

<!-- Two or three sentences: the problem with its effect, and the change, for somebody who reads
nothing else. -->

## Reason

<!-- The defect, the gap or the decision behind the change, and its cost. If this reverses something
that was settled, state that plainly, with the new evidence that reopened it. -->

## Changes

<!-- One bullet per change worth a reviewer's attention, each starting with its subject in bold,
then the reason for its shape. Leave out what the diff already shows. -->

-

## Verification

<!-- The checks that ran, and the machine. The local checks are
`uv run --locked ruff check src tests testbed`,
`uv run --locked ruff format --check src tests testbed`, `uv run --locked mypy`,
`uv run --locked suppression-review lint`, `bash .github/scripts/check-commit-messages.sh` and
`uv run --locked pytest -n 8`; CI's `gate passed` runs them all plus the testbed and the build.
Name the test that fails without the change, and separate measurements from assumptions. -->

## Review notes

<!-- The places a reviewer should read closely, and the compromises they should know about. -->

-

## Credits

<!-- Optional. The authors whose work this adopts from another fork: their name and fork as plain
text (e.g. "Graeme Foster, GraemeF/grocy-mcp"), their commits (the full id, on its own), and the
changes against them. The commits here name them as co-author and are written as "Work from other
forks" in CONTRIBUTING.md describes; a fork that is new here is added to the README's
"Origin and credits" list.

Never write an @mention or an `owner/repo#123` reference here or in a commit message: either
notifies people who did not ask to be part of this fork's work. Contacting another fork's author
is a deliberate decision, made once, not a side effect of a pull request.

Delete this section if all of the work is new. -->

## AI involvement

<!-- Optional, and welcome. If an AI assistant wrote any of this, name the assistant, the parts it
wrote and the checks a person made. Delete this section if none was involved. -->
