# Release

Publishing a version to PyPI, as a GitHub release, and as the Claude Desktop
extension. Each step below is checked by something in CI, but only after the fact:
skip one and a later check fails, with a tag already pushed to clean up.

## 1. Compute the version

```bash
uvx git-cliff --bumped-version
```

The number is never chosen by hand. This command reads every commit since the last
tag and each one's kind (`feat:`, `fix:`, `feat!:`, …) to decide whether the next
version is a major, minor or patch bump.

## 2. Open and merge a release pull request

Title it `chore(release): X.Y.Z`, with `X.Y.Z` the number from step 1 (no leading
`v`). It changes only:

- `avenir_mcp/__init__.py` — `__version__`
- `server.json` — the top-level `version` and `packages[0].version`
- `mcpb/manifest.json` — `version`
- `mcpb/pyproject.toml` — `project.version` and the `avenir-mcp==X.Y.Z` pin in
  `project.dependencies`
- `CHANGELOG.md` — regenerated, never hand-edited: `just changelog` runs
  `uvx git-cliff --bump -o CHANGELOG.md`

`plugin/pyproject.toml` and `plugin/.claude-plugin/plugin.json` also pin a version of
avenir-mcp, but not necessarily this one: the Claude Code plugin's pin moves in its
own pull request, when the maintainer decides it should (a release has shipped before
with the plugin still pinned to the previous version).

The `release-number` job of `quality.yml` fails the pull request if its title or any
of the four version-bearing files above disagrees with step 1's number; it does not
check `CHANGELOG.md`, which `changelog.yml` verifies separately once the tag is
pushed (step 4). Merge it like any other pull request: CI green, approved, nothing
else changed.

## 3. Confirm CI is green on the merge commit

`quality.yml` runs again once the pull request lands on `main`. Open that run and
wait for **CI passed** before moving on, and note the merge commit's SHA: the next
step must point at that exact commit, because `main` can move again before the
release is created.

## 4. Create the tag and the release together, pinned to that commit

```bash
gh release create vX.Y.Z --title vX.Y.Z --target <merge-commit-sha> --notes-file notes.md
```

Write `notes.md` by hand first: a short paragraph of what changed for someone using
the tools, in plain language, ending with a pointer to `CHANGELOG.md` for the full
list. Do not pass `--generate-notes`, which would just repeat the changelog.

`--target` is what ties the release to the commit confirmed in step 3 rather than
whatever `main` happens to point at when the command runs. This single command
creates the tag and the release at once, which fires the two workflows that check
the result: `changelog.yml` (on the tag) recomputes `CHANGELOG.md` with `git-cliff`
and fails if the committed file differs from it; `publish.yml` (on the release)
rechecks the tag against `__version__` and `mcpb/manifest.json`, builds the wheel and
sdist twice to confirm they are reproducible, publishes to PyPI, packs and attaches
the `.mcpb` extension, and attaches the SBOM. Watch both runs before calling the
release done.

## If a tag was created by mistake

`--target` is ignored once a tag of that name already exists, so re-running step 4
with a different commit silently keeps the old one. Delete the tag and the release
first, then recreate them:

```bash
gh release delete vX.Y.Z --cleanup-tag
gh release create vX.Y.Z --title vX.Y.Z --target <correct-commit-sha> --notes-file notes.md
```

If `publish.yml` had already uploaded the wrong commit's build to PyPI, that upload
cannot be deleted, only yanked, from the project's "Manage" page on PyPI (there is no
command for it in this repository's tooling). Yank it, point its notes at the version
that replaces it, and publish the fix under a new version number rather than reusing
the one that was yanked.
