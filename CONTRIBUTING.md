<!--
SPDX-License-Identifier: GPL-3.0-or-later
SPDX-FileCopyrightText: 2026 Martin J. Gallagher
-->

# Contributing

Thank you for helping. Bug reports and ideas are welcome as
[issues](https://github.com/MartinGallagher-code/matrix_orchestrator/issues).

## The contributor licence agreement

matrix-orchestrator is GPL-3.0-or-later, and may also be offered under
commercial licences. So that a contribution can be offered both ways, every
pull request needs its author's agreement to the
[contributor licence agreement](https://github.com/MartinGallagher-code/matrix_orchestrator/blob/main/CLA.md).
You keep the copyright in your work. Agree by leaving this line in the pull
request's description (the template has it):

> I have read CLA.md and agree to it for this contribution and my later ones.

Once is enough: it covers your later pull requests too. A pull request
without it is not merged. If you contribute for an employer, check first
that they allow it.

## Making a change

`CLAUDE.md` sets out the rules, and CI checks them:

- Every pull request raises the version, however small the change, in
  `VERSION` in `matrix_orchestrator/mx.py` and `version` in
  `pyproject.toml`, and opens `CHANGELOG.md` with that version's own dated
  section. `tests/check_version.sh` checks they agree; `PUBLISHING.md` says
  more.
- A change comes with its tests: `tests/run_tests.sh` runs them all (the
  README's *Testing* section).
- The agent runs on whatever `python3` the fleet has, so the code keeps to
  Python 3.6; CI checks it.
