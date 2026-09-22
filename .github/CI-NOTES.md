# CI notes

## Nothing runs on a normal push

There is exactly **one** workflow in this repo: `.github/workflows/docker.yml`.
It builds and pushes the container image to GHCR.

```yaml
on:
  push:
    tags: ["v*"]        # ONLY on a version tag
  workflow_dispatch:    # or when you click "Run workflow"
```

There is deliberately **no `on: push` for branches and no `on: pull_request`**.
Pushing commits to `main`, opening PRs, and editing files do **not** start any
GitHub Actions run. `git push origin main` is free.

The two things that *do* start a run:

1. **Pushing a tag matching `v*`** — `git push origin v1.2.0`
2. **Manual dispatch** — the *Run workflow* button, or
   `gh workflow run docker.yml`

Because of (1), **do not push a `v*` tag until you actually mean to publish a
container image.** Tag is the trigger; there is no staging step.

## If you want a change to *not* trigger CI

It already won't — commits don't trigger anything. But for the cases that do:

| Goal | Do this |
|---|---|
| Commit / PR normally | Nothing. No run is created. |
| Push code without publishing an image | Don't push a `v*` tag. Push the branch only. |
| Tag for bookkeeping but skip CI | Use a tag that does **not** start with `v`, e.g. `release-1.2.0`. The glob is `v*`. |
| Skip a *future* workflow on one commit | Put `[skip ci]` (or `[ci skip]`) in the commit message — GitHub honours it for `push`/`pull_request` events. It does **not** work for tag pushes. |
| Stop a run already going | `gh run cancel <run-id>` |

## Before tagging a release

The tag push builds a multi-arch image (`linux/amd64`, `linux/arm64`) and wants
`packages: write`. It is a real publish, not a test.

1. `git push origin main` and confirm the tree is clean
2. Only then `git tag -a vX.Y.Z` and `git push origin vX.Y.Z`

**Moved a tag?** GitHub flips the attached Release back to **draft**. Re-publish
it:

```bash
gh release view vX.Y.Z --json isDraft        # check
gh release edit vX.Y.Z --draft=false         # re-publish
```

## Adding CI later

If you add a test workflow, scope it so it does not fire on every push unless you
want that:

```yaml
on:
  pull_request:          # PRs only, not every branch push
  workflow_dispatch:
```

Or gate the whole repo with a variable, so it is opt-in per environment:

```yaml
on: workflow_dispatch
jobs:
  test:
    if: vars.CI_ENABLED == 'true'
```

Avoid `on: [push, pull_request]` with no filters — that is exactly the "runs on
every change" behaviour this note exists to prevent.
