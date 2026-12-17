# LibreBooking Docker - Agent Instructions

Guidance for AI coding agents that work on this repository.

## Project overview

This repository builds and publishes the container image of
[LibreBooking](https://github.com/LibreBooking/librebooking), a resource
scheduling application written in PHP.

- The image contains the Apache web server, PHP and the LibreBooking
  application files. It needs a separate MariaDB or MySQL database.
- The application source code is **not** in this repository. The
  `Dockerfile` clones it from the librebooking repository at build time.
  Changes to the application itself belong in
  `LibreBooking/librebooking`, not here.
- Images are published on Docker Hub as `librebooking/librebooking`.
- Default branch: `master`
- License: GPL-3.0

## Checks by task

These are the checks of `build_pull_request.yml`. Run the ones that
match the files you changed.

| Change | Run |
| --- | --- |
| `Dockerfile` | `hadolint Dockerfile`, then `docker build --tag librebooking-pr:local .` |
| Shell scripts in `bin/` | `shellcheck --severity style bin/*.sh` and `shfmt -d -i 2 -ci bin/*.sh`, then build the image |
| `bin/entrypoint.sh` | The checks for shell scripts, then start the built image against a database |
| Python code in `ci/` | `tox -c ci`. To format the code, run `tox -c ci -e fix`. |
| A workflow file | Read the "Things to know" list under [GitHub Actions workflows](#github-actions-workflows). The publishing workflows cannot be run as a test. |
| `.examples/` or `quadlets/` | Start the example and check that the application answers |
| Any file | `git diff --check` for whitespace errors |

- The smoke test in `build_pull_request.yml` shows how to start the
  built image against a database and check that it answers on `/Web/`.

## Repository structure

```text
Dockerfile               Multi-stage build of the image
bin/
  build_sys.sh             Build time: system packages, Apache and PHP setup
  build_app.sh             Build time: application setup (composer install)
  entrypoint.sh            Run time: writes config.php from LB_* variables
ci/
  prune_hub_images.py      Deletes the unused images from Docker Hub
  tests/                   Its tests
  pyproject.toml           Its package: dependencies and command
  tox.ini                  Its test, lint and run environments
lb-jobs-cron             Cron table of the LibreBooking background jobs
.github/workflows/       CI and image publication (see below)
.examples/               Example deployments: docker, podman, kubernetes
quadlets/                Podman Quadlet units for a production setup
scripts/                 start, stop and restart helpers for the Quadlets
README.md                Entry point of the user documentation
BUILD.md                 How to get or build the image
RUN.md                   Environment variables, mounts, background jobs
SETUP.md                 First install and upgrade of the application
```

## How the image is built

The `Dockerfile` takes these build arguments:

| Argument           | Default | Meaning                                         |
| ------------------ | ------- | ----------------------------------------------- |
| `APP_GH_REF`       | empty   | LibreBooking tag, branch or commit to build. Empty builds the default branch. |
| `APP_GH_ADD_SHA`   | `false` | `true` writes the output of `git describe --tags --long` to `config/custom-version.txt`: the nearest tag, the number of commits since that tag and the short commit SHA, in the form `v4.1.0-12-g1a2b3c4`. The web UI shows it in its footer. |
| `VERSION_PHP`      | `8.5`   | Tag of the `php:<version>-apache` base image    |
| `VERSION_COMPOSER` | `lts`   | Tag of the `composer` image                     |
| `VERSION_GIT`      | `latest` | Tag of the `alpine/git` image                  |

Build locally:

```sh
docker build \
  --build-arg APP_GH_ADD_SHA=true \
  --tag librebooking/librebooking:local \
  .
```

Things to know before changing the image:

- The container runs as `www-data:root` and Apache listens on port `8080`,
  not `80`.
- `/config` is a volume. It holds `config.php` and the plugin
  configuration files, which are linked into `/var/www/html`.
- `entrypoint.sh` runs on every container start, so it must be safe to
  run again on an existing `/config` volume.

## Image tags

| Tag                          | Built from                    | When                         |
| ---------------------------- | ----------------------------- | ---------------------------- |
| `<app version>`, `latest`    | A LibreBooking release        | When the release is published |
| `<app version>-<image version>` | Same, pinned to a release of this repository | Same |
| `nightly`                    | LibreBooking default branch   | Once a day                   |
| `develop`                    | LibreBooking default branch   | On every LibreBooking commit |

- `<image version>` is the latest release tag of this repository.
- Tags of this repository are plain `X.Y.Z`, with no `v` prefix.
  LibreBooking release tags are `vX.Y.Z`; the `v` is removed for the
  image tag.

## GitHub Actions workflows

| File                      | Purpose                                         |
| ------------------------- | ----------------------------------------------- |
| `build_pull_request.yml`  | PR checks: hadolint, shellcheck, shfmt, tox for `ci/`, image build and smoke test |
| `build_and_publish.yml`   | Reusable builder. Every publishing workflow calls it. |
| `build_image_nightly.yml` | Daily build of the `nightly` tag                |
| `build_image_develop.yml` | Build of the `develop` tag, on the `app-commit` event |
| `build_image_release.yml` | Build of a release, on the `app-release` event or by hand |
| `build_on_request.yml`    | Manual build of any version                     |
| `prune_images.yml`        | Deletes the images on Docker Hub that no tag uses. Started by hand, and only reports unless `delete` is set. |

Things to know before changing a workflow:

- `app-commit` and `app-release` are `repository_dispatch` events sent
  by the librebooking repository. GitHub runs `repository_dispatch`
  workflows only from the default branch, so they cannot be tested from
  a pull request.
- The publishing workflows push to the real Docker Hub repository. Do
  not start one to test a change.
- Change `build_and_publish.yml` with care: it is shared by all the
  publishing workflows.
- Call it with `uses: $/.github/workflows/build_and_publish.yml`. `$/`
  is the syntax GitHub recommends for calling a reusable workflow in the
  same repository. Do not change it to `./`, even when a review tool
  reports it as invalid. See
  <https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_iduses>.
- After a development build (`nightly` or `develop`), the builder
  deletes the image that the build replaced, by digest. Released images
  are never deleted. The `REGISTRY_TOKEN` secret needs the delete
  permission for this.
- `prune_images.yml` installs `ci/` and runs `prune-hub-images`. What it
  deletes cannot be restored. `minAgeHours` protects the images of a
  build that is still running, so it must be longer than a build takes.
- In new or changed code, pass inputs, event data and secrets to a
  `run` script through `env`. Do not write a `${{ ... }}` expression
  for such a value inside the script. A few existing scripts still
  contain expressions for values that GitHub sets, such as
  `github.repository`. They are safe, but do not copy the pattern.
- Validate any value that comes from an event before it is used.
- The pull request check builds the newest LibreBooking code. It can
  fail because of a change in LibreBooking, not because of the pull
  request. Read the log before changing anything here.

## Conventions

### Files

- LF line endings for all text files (`.gitattributes` enforces this).
- No trailing whitespace. End every file with a newline.
- 2-space indentation in shell scripts and YAML files.

### Shell scripts

- Start with `#!/bin/bash`.
- The build scripts (`bin/build_sys.sh` and `bin/build_app.sh`) and any
  new script fail early: `set -e`, `set -u` and `set -o pipefail`.
- `bin/entrypoint.sh` uses `set -ex`, without `set -u` or
  `set -o pipefail`. It reads `LB_*` variables that may be unset, so do
  not add `set -u` to it without handling them first.
- Quote variable expansions.
- The scripts must pass `shellcheck --severity style` and `shfmt -i 2 -ci`.

### Python

- The code in `ci/` must pass `tox -c ci`: `pytest`, `black`, `isort`,
  `flake8`, `pylint` and `mypy` in strict mode.
- Turn off a `pylint` rule only where it applies, and only with a reason.
- Add a test only for behavior whose failure would do harm, such as
  deleting an image that is in use.

### Dockerfile

- Must pass hadolint. Silence a rule only with a
  `# hadolint ignore=<rule>` comment on the line above, and only with a
  reason.
- Keep the build arguments in step with `BUILD.md`.

### Workflows

- Follow the layout of the existing files: each step starts with `-` on
  its own line.
- Add a comment when the reason for a setting is not obvious.

### Documentation

- User documentation is Markdown: `README.md`, `BUILD.md`, `RUN.md`,
  `SETUP.md` and the `README.md` files of the examples.
- Update it in the same change when you add or change an environment
  variable, a build argument, an image tag, a mount or a port.
- Keep the examples in `.examples/` and `quadlets/` in step with the
  documentation.

## Git workflow

### Commit messages

Use the conventional commits format:

```text
<type>(<scope>): <subject>

<body>
```

- Types: `feat`, `fix`, `docs`, `style`, `refactor`, `test`, `build`,
  `ci`, `chore`
- Scope is optional. Use the affected area, for example `ci`,
  `dockerfile`, `entrypoint` or `examples`.
- Header, body and footer lines of 72 characters at most.
- Use the imperative present tense ("add", not "added").
- Explain in the body why the change is needed.
- Put back-ticks around literal code text, in the subject and the body:
  file paths, variables, build arguments, image tags, literal values and
  shell commands. For example, write `bin/entrypoint.sh` and
  `APP_GH_REF`, not bin/entrypoint.sh or APP_GH_REF. Do not put
  back-ticks around ordinary words.

Example:

```text
feat(ci): build images when librebooking sends a dispatch event

The librebooking repository now sends an event on every push and on
every published release. Build the matching image when the event
arrives instead of waiting for a manual run.
```

### Automated AI contributions

The project does not accept automated AI contributions: pull requests, issues
or comments that are generated and submitted by AI tools or agents without
meaningful human involvement. Such contributions can be closed without
comment, and accounts that violate this policy may be banned from interacting
with the repository.

Using AI tools to assist a contribution is welcome. As an agent:

- Do not open a pull request or an issue, or post a comment, unless the person
  you are working for asked you to
- Before anything is submitted, make sure that person has read and understood
  every change, and that the change has been tested and confirmed to work
- Leave that person able to explain the change and to respond to review
  feedback themselves; they are responsible for everything submitted
- The same applies to code reviews: the reviewer remains responsible for the
  feedback an AI tool helped to write

### AI attribution

When an AI coding assistant contributed meaningfully to a commit (writing or
significantly modifying code, suggesting the fix, generating tests, etc.),
add an `Assisted-by` trailer to the commit message footer:

```text
Assisted-by: <AgentName>:<ModelVersion>
```

Rules:

- Place `Assisted-by` in the commit footer, alongside any `Closes:` or
  `BREAKING CHANGE:` lines
- Use the agent name and model version that did the work (e.g.
  `Claude:claude-sonnet-4-6`)
- `Assisted-by` is the only AI attribution trailer. Do **not** add
  `Co-Authored-By` or any other AI attribution line, even if your tool
  adds one by default
- Omit the tag when the AI contribution was trivial (e.g. a one-word
  suggestion accepted unchanged, or only autocomplete)
- Do **not** add `Assisted-by` for purely mechanical operations (running
  linters, reformatting with `shfmt`)

Example:

```text
fix(entrypoint): keep the plugin configuration on restart

The plugin configuration files were copied again on every container
start, which replaced the changes made by the administrator.

Closes: #1234
Assisted-by: Claude:claude-sonnet-4-6
```

### Pull requests

- Target the `master` branch.
- Commit history: keep the branch linear, with one commit per logical
  change and no merge commits. Use separate commits for concerns that
  can be reviewed independently. Before pushing a correction or
  addressing review feedback, amend the commit that introduced the
  change. Use an interactive rebase to amend an earlier commit.
- When reviewing a pull request, inspect the individual commits. If a
  commit only corrects a change introduced earlier in the same pull
  request, identify both commits and ask the author to fold the
  correction into the earlier commit.
- The title follows the commit message header format. The back-tick
  rule for literal code text also applies to the title and the
  description.
- The pull request checks must pass.
- State in the description what was tested and what could not be.

## Security

- Never commit secrets. The `*.env` files in `.examples/` hold sample
  values only.
- Do not print secrets in workflow logs.
- Passwords can be given to the container as files, through
  `LB_DATABASE_PASSWORD_FILE` and `LB_INSTALL_PASSWORD_FILE`. Keep this
  working.

## Known issues

### The pull request check fails because of LibreBooking

The pull request check builds the newest LibreBooking code. When
LibreBooking moves or removes a file that the image or the smoke test
uses, the check fails on every pull request, whatever the pull request
changes.

Read the log of the failed step. If the cause is a change in
LibreBooking, fix it in its own pull request, not in the one that
happened to hit it.

### Patches of LibreBooking files can stop matching

Some scripts edit LibreBooking files with `sed`:

- `bin/build_app.sh` changes a dependency in `composer.json` and edits
  `database_schema/create-user.sql`.
- `bin/entrypoint.sh` writes the `LB_*` values into `config.php`.

`sed` does not fail when its pattern matches nothing. If LibreBooking
changes one of these files, the edit can stop working with no error.
After changing one of these patches, check the result in the built
image.

## When to ask first

- The requirement is unclear.
- A check fails. Find the cause first. Do not weaken the smoke test or
  disable a lint rule only to make the check pass.
- A change to which image tags are published, or to what they mean.
- A change that deletes anything from the registry.
- A change that breaks existing deployments: environment variables, the
  `/config` volume, the port or the user of the container.
- A new dependency, base image or third-party GitHub Action.

## Resources

- Application repository: <https://github.com/LibreBooking/librebooking>
- This repository: <https://github.com/LibreBooking/docker>
- Docker Hub: <https://hub.docker.com/r/librebooking/librebooking>
- Discord community: <https://discord.gg/4TGThPtmX8>

## Quick reference commands

```sh
# Lint
hadolint Dockerfile
shellcheck --severity style bin/*.sh
shfmt -d -i 2 -ci bin/*.sh
tox -c ci
git diff --check

# Report the unused images on Docker Hub. Add --delete to delete them.
tox -c ci -e run -- librebooking/librebooking \
  --username <account> --token-env-var HUB_TOKEN

# Build the image from the LibreBooking default branch
docker build --build-arg APP_GH_ADD_SHA=true --tag librebooking/librebooking:local .

# Build the image of a LibreBooking release
docker build --build-arg APP_GH_REF=v7.2.0 --tag librebooking/librebooking:7.2.0 .

# Start the example deployment (from the repository root)
docker compose --file .examples/docker/docker-compose-local.yml up -d

# Stop the example deployment
docker compose --file .examples/docker/docker-compose-local.yml down --remove-orphans
```
