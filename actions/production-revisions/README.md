# Production revisions

Reads and checks a repository's release file, `.mkmba/production-revisions.yaml`, which says which commit
production runs for each service the file promotes. The
[`deploy-release-file-to-ecs.yml`](../../.github/workflows/README.md#deploy-release-file-to-ecsyml) workflow
uses it, and a caller can use it directly to validate the file on a pull request.

The release file has one `<service>: "<full commit hash>"` line per service, with comments and blank lines
allowed. Values are quoted so that YAML always reads them as strings.

The action runs `production_revisions.py`, which sits beside `action.yml`, in the checked-out repository, so the
caller must run `actions/checkout` first.

## Inputs

| Input | Required | Default | Used by | Description |
|-------|----------|---------|---------|-------------|
| `command` | yes | | all | `changed`, `entry` or `check`. |
| `service` | for `changed`, `entry` | `""` | `changed`, `entry` | The service's key in the release file. |
| `before` | for `changed` | `""` | `changed` | The commit before the push (`github.event.before`). |
| `after` | for `changed` | `""` | `changed` | The commit the push left the production branch at (`github.sha`). |
| `branch` | no | `main` | `check` | The production branch. Every entry must be a commit on `origin/<branch>`. |
| `staging-workflows` | for `check` | `""` | `check` | One `<service>=<workflow file>` line per service the file promotes, naming the workflow that deploys the service to staging. |

## Outputs

| Output | Description |
|--------|-------------|
| `result` | `changed`: `true` or `false`. `entry`: the service's entry. `check` sets none and fails the step instead. |

## Commands

### `changed`

`true` when a commit in `before..after` changed the service's entry, otherwise `false`. An entry that a commit adds
or removes is not a change, so creating the file or adding a service to it deploys nothing. The checkout needs
history for the range: use `fetch-depth: 0`.

### `entry`

The service's entry in the release file in the working tree. Fails if the service has no entry or the entry is not
a full commit hash. Check out the production branch to read what production should run.

### `check`

Fails unless each service named in `staging-workflows` has exactly one entry, the entry is the full hash of a
commit on `origin/<branch>`, the named staging workflow succeeded on that commit, and the file has no other
service. Needs `gh`, authenticated through `GH_TOKEN`, and the checkout needs `fetch-depth: 0` so that
`origin/<branch>` is present. Problems are reported as `::error` annotations.

## Usage

```yaml
jobs:
  check-release-file:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      actions: read
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: mkmba-nz/github-infra/actions/production-revisions@main
        env:
          GH_TOKEN: ${{ github.token }}
        with:
          command: check
          branch: mkmba/production   # omit when the production branch is main
          staging-workflows: |
            web=deploy-staging-web.yml
            worker=deploy-staging-worker.yml

  changed:
    runs-on: ubuntu-latest
    outputs:
      deploy: ${{ steps.changed.outputs.result }}
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - id: changed
        uses: mkmba-nz/github-infra/actions/production-revisions@main
        with:
          command: changed
          service: web
          before: ${{ github.event.before }}
          after: ${{ github.sha }}
```

## Tests

```bash
python3 -m unittest discover -s actions/production-revisions
```

They run in CI on pull requests that touch this directory
([`test-production-revisions.yml`](../../.github/workflows/test-production-revisions.yml)).
