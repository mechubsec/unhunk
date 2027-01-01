<p align="center"><img src="mechub-mark.svg" width="64" alt="mechub mark"></p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="core-axiom.svg">
    <img src="core-axiom-light.svg" width="604" alt="Core axiom: Deterministic decides. The model explains. A human approves.">
  </picture>
</p>

# unhunk

> a mechub project — take a piece out of your change; does any test notice?

A new feature can come with tests that still pass when the code that wires it in is deleted.
unhunk removes each hunk of your git change in turn, runs your test command, and lists the
hunks whose removal nothing noticed.

It works on private clones in a temporary directory. It does not change your files, index,
refs or git config. It runs your suite once per hunk, plus once before and once after.

## Install

Needs Python 3.11 or newer and git. Linux and other POSIX systems.

    uvx --from git+https://github.com/mechubsec/unhunk unhunk -- pytest

## Usage

    unhunk [options] -- COMMAND [ARG...]

| Option | Meaning |
|---|---|
| `--base REV` | compare against REV. Default: merge-base of HEAD and the default branch (origin/HEAD, main or master) |
| `--setup CMD` | shell command run once in each copy, for example `npm ci` |
| `--build CMD` | shell command run before the tests; if it fails the verdict is "did not build" |
| `--exclude GLOB` | skip matching paths from the repository root; `*` also matches `/` (repeatable) |
| `--all` | also test hunks in test files, docs and lock files |
| `--split` | split added blocks at blank lines, so new files are checked piece by piece |
| `-j N` | copies to run in parallel, default 1 |
| `--timeout SEC` | per run; default max(60, 5 x the first run) |
| `--json` | machine-readable report on stdout; progress goes to stderr |

The change is everything from the base to your tracked files as they are now, committed or not.
Untracked files are left out until you `git add` them.

The copies do not contain ignored files such as `node_modules` or `.venv`. Make them with
`--setup`. `UNHUNK_SOURCE` holds the path of your repository:

    unhunk --setup 'ln -s "$UNHUNK_SOURCE/node_modules" .' -- npm test

`--setup`, `--build` and the command run in the same subdirectory you started unhunk in.
The command runs without a shell.

## Example

unhunk run on its own code (progress lines trimmed):

    $ unhunk --base eda882f --split -j 8 --exclude '.github/*' \
        --build 'python3 -c "import unhunk"' -- python3 -m unittest discover -s tests -t .
    checking the unmodified copy
    32 hunks to test, about 30s
    [1/32] did not build unhunk.py:3 (0.1s)
    [2/32] noticed       unhunk.py:31 (7.2s)
    ...
    [5/32] UNNOTICED     unhunk.py:1 (7.5s)
    ...

    UNNOTICED unhunk.py:1
      +"""unhunk: take a piece out of your change; does any test notice?"""
      +

    skipped 6:
      1 excluded: .github/workflows/ci.yml
      5 test file: tests/__init__.py, tests/repo.py, tests/test_hunks.py and 2 more

    1 of 32 hunks went unnoticed (30 noticed, 1 did not build, 0 timed out).

## Reading the result

- **noticed**: the command failed without the hunk.
- **UNNOTICED**: the command still passed. Either a test is missing, or the hunk does nothing.
- **did not build**: `--build` failed without the hunk, so the tests say nothing about it.
- **timed out**: counts as noticed.

Exit code: 0 nothing unnoticed, 1 something unnoticed, 2 it could not run or the result
cannot be trusted.

"noticed" only means that the command failed. It does not mean a test checks the right thing.

## Limits

- Without `--build`, a syntax or compile error counts as noticed. For Python,
  `--build 'python3 -c "import yourpackage"'` catches many of these.
- Flaky tests make a hunk look noticed. unhunk runs the unmodified copy again at the end and
  warns if it now fails, but that does not catch every flaky test.
- `-j` runs copies side by side. Tests that share a port or database disturb each other,
  which also looks like noticed.
- Inline tests (Rust `#[cfg(test)]`) sit in source files, so their hunks show up as unnoticed.
- An editable install, a symlinked workspace package or an absolute path can make the command
  test your checkout instead of the copy. Those hunks show up as UNNOTICED. unhunk moves
  absolute `PYTHONPATH` entries into the copy, and warns when no hunk at all was noticed.
- Ignored files a run leaves in a copy are still there for the next run.
- Test files, docs (including every `*.txt`) and lock files are skipped unless you pass `--all`.
  Binary files, symlinks, submodules, mode changes and blank-only hunks are always skipped.
  Every skip is listed.
- `--base REV` compares with REV itself. For a branch that has moved on, pass
  `--base $(git merge-base HEAD that-branch)`.
- Submodules are not checked out in the copies.

Near neighbours: [cargo-mutants](https://github.com/sourcefrog/cargo-mutants) rewrites Rust
code and checks that tests fail, and Revertgate reverts a whole pull request in GitHub CI.

## Development

    python3 -m unittest discover -s tests -t .

The tool is one file, `unhunk.py`, using the standard library only.

Report vulnerabilities privately through [GitHub's advisory form](https://github.com/mechubsec/unhunk/security/advisories/new),
not a public issue. See the [security policy](https://github.com/mechubsec/.github/blob/main/SECURITY.md).

Licensed under [MIT](LICENSE).
