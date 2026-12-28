# `review-agent.yml`

Reusable workflow that runs Claude Code over a pull request and posts a
review (approve / request-changes).

A consumer repo needs **one** caller workflow, listening to pull request,
review, review-thread-comment and conversation-comment events. The shared
workflow decides per event whether a review could still change the outcome,
and skips before any checkout when it could not.

| Mode (input)     | What it does |
|------------------|--------------|
| `auto` (default) | Decides from new info (see "Decision rule" below). Also handles an @-mention by a member as a forced review with the comment as instructions. |
| `requested`      | Legacy, obsolete. The old second-file path (`review-agent-rereview.yml`): always runs (except as the [base branch check](#decision-rule) says), embeds the triggering comment body as reviewer special instructions. Existing callers keep working until removed. |

The concurrency group is `pr-review-<number>`. A new commit (`pull_request`
event) cancels an in-flight review. Comment events never cancel one: they
queue behind it, and a newer queued run replaces an older queued one. So a
developer who pushes and then replies to N threads gets one review of the
push, and the queued comment run is decided afresh once it finishes (and is
normally skipped, because the review postdates the replies).

## Required variables

These are provisioned as org vars in mkmba-nz, so no action is required when used within that org, 
but if this is being reused outside the org, then you must supply as `vars`:

| Variable                     | Purpose                                                  |
|------------------------------|----------------------------------------------------------|
| `TS_OAUTH_CLIENT_ID`         | Tailscale OAuth client - used to reach the llmux gateway |
| `TS_AUDIENCE`                | Tailscale OIDC audience                                  |
| `REVIEW_AGENT_APP_ID`        | GitHub App ID for the bot that posts the review          |
| `MKMBA_ANTHROPIC_BASE_URL`   | URL of the claude proxy to use                           |

## Required secrets

Pass via `secrets: inherit` if the names match in the consumer repo,
otherwise enumerate.

| Secret                       | Purpose                                                  |
|------------------------------|----------------------------------------------------------|
| `REVIEW_AGENT_PRIVATE_KEY`   | GitHub App private key matching REVIEW_AGENT_APP_ID      |

## Conventions

- **Bot login.** The review bot is the org-wide `mkmba-review-agent` App,
  hardcoded in the workflow. GraphQL `author.login` omits the `[bot]`
  suffix for App actors, so the workflow finds its own prior comments by
  the bare slug (`BOT_SLUG`) and passes the `[bot]`-suffixed login to the
  review action as `bot_name`. Reviews are matched by state, not by login:
  who approved does not affect the decision.
- **Approval is judged against the head SHA.** An approval counts only
  while GitHub still reports it (not dismissed) *and* it was submitted
  against the commit being reviewed. A new head is therefore never treated
  as approved, whether or not the repo dismisses stale approvals — though
  a push that leaves the diff unchanged can still be skipped by the
  diff-hash dedupe below.
- **A diff-hash marker is not proof of review.** The marker comment is
  written before the verdict, so dedupe pairs each marker with a bot review
  submitted after it and before the next marker.
- **Gateway ready** Sets up a Tailscale connection and sets environment
  variables in anticipation of the caller overriding the base URL to route
  reviews through a custom LLM gateway before Anthropic.  

## Inputs

| Input                     | Required | Default                       | Description                                                                                  |
|---------------------------|----------|-------------------------------|----------------------------------------------------------------------------------------------|
| `mode`                    | no       | `auto`                        | `auto` or legacy `requested` - see modes table above                                         |
| `extra-instructions`      | no       | `""`                          | Repo-specific text appended to the end of the prompt                                         |

## Usage

### Consumer workflow

```yaml
# .github/workflows/review-agent.yml in the consumer repo
name: Review Agent
on:
  pull_request:
    types: [opened, synchronize, ready_for_review, reopened]
  pull_request_review:
    types: [submitted]
  pull_request_review_comment:
    types: [created]
  issue_comment:
    types: [created]
permissions:
  pull-requests: write
  id-token: write
  contents: read
jobs:
  review:
    # Drops, before any runner is spent: the bot's own events (so a review
    # in flight is never disturbed by its own output), comments from
    # authors who are not members or Apps, issue comments that are not on
    # a pull request, and PRs labelled skip-workflows.
    if: |
      !contains(github.event.pull_request.labels.*.name, 'skip-workflows') &&
      !contains(github.event.issue.labels.*.name, 'skip-workflows') &&
      (github.event_name == 'pull_request' ||
       (github.event.sender.login != 'mkmba-review-agent[bot]' &&
        (github.event_name != 'issue_comment' || github.event.issue.pull_request) &&
        (github.event_name != 'pull_request_review' || github.event.review.body != '') &&
        (github.event.sender.type == 'Bot' ||
         contains(fromJSON('["OWNER", "MEMBER", "COLLABORATOR"]'),
                  github.event.comment.author_association || github.event.review.author_association))))
    uses: mkmba-nz/github-infra/.github/workflows/review-agent.yml@main
    secrets: inherit

```

That is the entire consumer-side setup; **`review-agent-rereview.yml` is
obsolete and should be deleted**. The job-level `if:` is not decoration: it
drops, before any runner is spent, the review bot's own events (so a review in
flight is never disturbed by its own inline comments, summary or review
submission), comments from authors who are not members or Apps, issue comments
that are not on a pull request, and PRs labelled `skip-workflows`.

The `author_association` check restricts what counts as new info, and what can
trigger a requested review, to repo members and GitHub Apps. **This matters
most for public repos**: any logged-in GitHub user can post a comment on a
public PR, and an @-mention comment body is embedded directly in the prompt.
Only a member's @-mention reaches the prompt. The decide step repeats the check,
so a caller that omits the `if:` is still safe, only less cheap.

### Adding repo-specific guidance

```yaml
    with:
      extra-instructions: |
        Pay extra attention to schema migrations - this repo runs them
        automatically on deploy, so a broken migration ships immediately.
```

The text is appended verbatim to the end of the prompt.

## Review output

The prompt holds the agent to a one-report contract, so the same finding is
never published twice:

- **Findings appear exactly once.** A line-specific problem that needs
  changing goes in an inline comment; everything else goes in the summary
  comment. The summary must not restate anything already raised inline — at
  most it points at those comments or gives a count.
- **The summary comment is a verdict line plus at most five bullets.** No
  compliments, no description of the PR, no area-by-area narration. On a
  re-review it covers only what changed since the previous review, and does
  not restate earlier findings or approvals.
- **The review body is empty on approve, one line on request-changes.**
  `gh pr review --approve` is submitted with no body; `--request-changes`
  carries a single line naming the verdict and deferring to the summary
  comment, because GitHub rejects a request-changes review with an empty
  body.

The summary comment is the tracking comment that `track_progress: true`
publishes on the agent's behalf — the agent is told not to post a second one
of its own, and to end that comment with the `diff-hash` marker described
under [Skip / dedupe behaviour](#skip--dedupe-behaviour-auto-mode-only).

## Resolving review threads

The workflow runs [`actions/review-threads`](../../actions/review-threads),
which publishes two narrow commands the agent can use to list the review
threads on the PR it is reviewing and to resolve one of them. The agent is
asked to close only its own earlier findings that it now judges addressed or
no longer applicable, stating the reason — which the command posts as a reply
on the thread before resolving it, so a closure is always attributable. Those
rules are given to the agent on every review, not only on a re-review, so
whichever route triggers a review the guardrails come with it. This is a
capability consumers get automatically; there is no input to opt in or out.

Three consequences worth knowing:

- **The agent can resolve any thread on the PR, including a human's.**
  GitHub scopes thread resolution by write access, not by authorship, so the
  "only your own findings" rule is prompt guidance rather than a hard limit.
  Where a repo enables *Require conversation resolution before merging*, a
  wrongly closed thread unblocks a merge — the mandatory reason reply is what
  makes that visible and reversible.
- **The step is fail-closed.** If the action cannot publish a usable command
  path it fails the job and no review is posted, because the alternative is a
  run that looks healthy while every command is silently denied.
- **Reply-then-resolve is not atomic.** The concurrency group cancels a running
  review when a newer one starts, so a cancelled run can leave a reason reply
  on a thread that is still open, and the retry posts a second one. A duplicate
  reply is the accepted cost of never resolving a thread silently.

The commands themselves are documented in the action's
[README](../../actions/review-threads/README.md).

## Decision rule

Definitions:

- **new-info** - the diff hash differs from every diff hash already reviewed,
  or an eligible comment was created after the bot's latest submitted review.
- **eligible comment** - a thread comment, conversation comment or non-empty
  review body, not authored by the review bot, whose author is an `OWNER`,
  `MEMBER` or `COLLABORATOR`, or a GitHub App.
- **bot-blocking** - the bot's latest effective review (`APPROVED`,
  `CHANGES_REQUESTED` or `DISMISSED`) is `CHANGES_REQUESTED`, or the bot has
  never reviewed. (GitHub cannot make an App a requested reviewer, so review
  request state cannot express "the bot still owes a verdict".)

**Base branch check.** Before any rule below, and before any checkout, an
`issue_comment` event on a pull request whose base branch is not the
repository's default branch is skipped. There are no exceptions: it applies to
a member's @-mention and to legacy `requested` mode too. GitHub runs such an
event on the default branch, with that branch's OIDC identity and Actions cache
scope. `pull_request`, `pull_request_review` and `pull_request_review_comment`
events are unaffected. If the event names no default branch, the job fails.

Decision, in order (`auto` mode only):

1. **PR is not open** -> skip.
2. **A member @-mentions `@review-agent` or `@mkmba-review-agent` in a
   comment** -> review, always, with the comment as reviewer special
   instructions. Works from a thread comment or a conversation comment.
3. **The head SHA has an undismissed approval from anyone AND the bot is not
   blocking** -> skip. A reviewer's effective state is their latest
   `APPROVED` / `CHANGES_REQUESTED` / `DISMISSED` review; `COMMENTED` never
   revokes an approval. If the bot's own `CHANGES_REQUESTED` stands, a human
   approval does not skip.
4. **No new-info** -> skip. A rebase that leaves the diff unchanged, a re-run,
   and comments from outsiders are all no new info.
5. **Otherwise** -> review. When the only new info is comments, it is a narrow
   re-review: the bot re-evaluates its open threads against the replies and
   resolves what is now addressed. When the diff changed it focuses on what
   changed since the previous review.

Comment events (`issue_comment`, `pull_request_review`,
`pull_request_review_comment`) are decided on comments alone, before any
checkout, since a push has its own `pull_request` event. Only `pull_request`
events compute the diff hash.

Every review summary comment ends with a `diff-hash:<sha256>` marker that the
diff dedupe reads on subsequent runs.

The decision is made from one `gh pr view` fetch plus GraphQL fetches of the
review threads, conversation comments and review bodies (GraphQL because `gh pr
view` cannot tell a GitHub App's comment from a person's), and is deliberately fail-closed: if any fails (e.g. a
GitHub API blip) the job fails with an `::error::` annotation and no review is
posted. Without the data we cannot tell a PR that needs a review from one that
does not, and treating that as "no prior review" is what silently disabled the
dedupe entirely for the workflow's first year. Re-run the job to recover from
a transient failure. Every skip logs a `::notice::` naming the reason.

In legacy `requested` mode only the base branch check and the fetch of the PR
apply - otherwise the workflow always proceeds to the review step.

# `build-and-push.yml`

Reusable workflow that builds a Docker image with Buildx and pushes it to
Amazon ECR, tagged with the triggering commit SHA. Each pushed tag carries a
BuildKit provenance attestation (the action default) and an SPDX SBOM
attestation.

AWS credentials come from an OIDC role assumption (`role-to-assume`), so the
consumer needs no static AWS keys. Whether layers are cached depends on the
runner; see [Layer cache](#layer-cache).

## Runner choice

The job runs on the first of these that applies:

1. the `runs-on` input, when given;
2. the calling repository's Actions variable `mkmba_arm64_runner`, when it is
   set and `platforms` is exactly `linux/arm64`;
3. `ubuntu-26.04-arm` for exactly `linux/arm64` (a native build rather than
   QEMU), `ubuntu-26.04` otherwise.

The variable holds the label of the org's self-hosted arm64 runner pool. Where
it is unset and no `runs-on` is given, jobs run on GitHub-hosted runners.
[`deploy-to-ecs.yml`](#deploy-to-ecsyml),
[`check-terraform.yml`](#check-terraformyml), the
[release-file deploy workflows](#deploy-release-file-to-ecsyml) and
`hugo-deploy-to-s3.yml` follow the same variable. On a self-hosted runner
`hugo-deploy-to-s3.yml` also sets up Node.js, which the runner image does not
have.

## Layer cache

| Runner        | Layer cache |
|---------------|-------------|
| GitHub-hosted | None |
| Self-hosted   | S3 (`type=s3`), named by `repo-name` |

A GitHub-hosted build neither reads nor writes a layer cache, so every step
runs again. Do not give it the GitHub Actions cache (`type=gha`): jobs on the
default branch started by events such as `push` or `schedule` share one writable
cache there, so a build would use layers that any of those jobs, or the code
they run, could have planted.

On a self-hosted runner the workflow only selects the S3 cache. The runner image
supplies its configuration and credentials, and decides whether a build gets a
cache at all; the runner platform's own documentation describes how. A caller
configures nothing for it, but must still grant `id-token: write`.

## Required secrets

This workflow needs no secret. It declares no `workflow_call.secrets`, so a caller
that passes secrets for other reasons must use `secrets: inherit` — naming a
secret explicitly is rejected as an undefined input.

## Inputs

| Input            | Required | Default         | Description                                                                 |
|------------------|----------|-----------------|-----------------------------------------------------------------------------|
| `role-to-assume` | yes      | -               | ARN of the IAM role to assume via OIDC for the ECR push                     |
| `region`         | yes      | -               | AWS region of the target registry                                           |
| `registries`     | no       | (none)          | Registry IDs to log in to; unset means the credentials' own account         |
| `repo-name`      | yes      | -               | ECR repository name; also names the S3 layer cache                          |
| `context`        | yes      | -               | Docker build context path                                                   |
| `file`           | no       | (none)          | Path to the Dockerfile relative to the workspace root; unset builds `<context>/Dockerfile` |
| `target`         | no       | (none)          | Build stage to stop at; unset builds the final stage                        |
| `build-args`     | no       | (none)          | Extra `NAME=value` build arguments, one per line                            |
| `platforms`      | no       | `linux/amd64`   | Target platforms to build                                                   |
| `runs-on`        | no       | see [Runner choice](#runner-choice) | Runner label. A label set here is always used, even when `mkmba_arm64_runner` is set; one that emulates a single-platform build logs a warning |
| `private-modules`| no       | `false`         | Mint a short-lived org-wide read-only token for the build and mount it as the BuildKit secret `github_token`; unset, no credential is mounted — see [Fetching private modules](#fetching-private-modules) |

Only `platforms` and `private-modules` declare a default, and `runs-on` is
chosen as in [Runner choice](#runner-choice) when unset; the rest are simply unset, and the
behaviour listed above is what the underlying actions do with an empty value.

## Usage

The caller must grant `id-token: write` — the reusable workflow cannot hold a
permission the caller does not have, and without it the OIDC role assumption
fails.

```yaml
# .github/workflows/build.yml in the consumer repo
name: Build
permissions:
  id-token: write
  contents: read

on:
  push:
    branches: [main]

jobs:
  build:
    uses: mkmba-nz/github-infra/.github/workflows/build-and-push.yml@main
    secrets: inherit
    with:
      region: ap-southeast-2
      role-to-assume: arn:aws:iam::${{ vars.build_account_id }}:role/push-my-service
      registries: ${{ vars.images_account_id }}
      repo-name: my-service
      context: .
```

`github-infra` carries no tags, so consumers pin `@main`, as the example does.

## Building a Go image

Every image holding a Go binary is built one way, bar the
[exceptions](#exceptions) below: in Docker, with the
[layer cache](#layer-cache), where the runner has one, as its only cache.
Copy this Dockerfile and change the names, the Go version and the runtime
stage:

```dockerfile
# syntax=docker/dockerfile:1
FROM golang:1.27-alpine AS build
RUN apk add --no-cache git
ENV GOPRIVATE=mkmba.nz,oncall-optimizer.com
WORKDIR /src
COPY go.mod go.sum ./
RUN --mount=type=secret,id=github_token,required=true \
    GIT_CONFIG_COUNT=1 \
    GIT_CONFIG_KEY_0="url.https://x-access-token:$(cat /run/secrets/github_token)@github.com/mkmba-nz/.insteadOf" \
    GIT_CONFIG_VALUE_0="https://github.com/mkmba-nz/" \
    go mod download
COPY . .
RUN git config --global --add safe.directory /src
RUN --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go build -buildvcs=true -o /out/my-service .

FROM alpine:3.22
COPY --from=build /out/my-service /usr/local/bin/my-service
ENTRYPOINT ["/usr/local/bin/my-service"]
```

A repository whose `go.mod` names no private module drops the secret mount,
the `GIT_CONFIG_*` assignments and `GOPRIVATE`; everything else stays the same.
The template declares no `ARG` at all. In particular there is no `ARG GITHUB_PAT`,
which would capture any `GITHUB_PAT` value a caller passes via `inputs.build-args`, and no `ARG` for the Go version.

- The `FROM golang:` tag is written literally, at the Go minor version (with a
  variant such as `-alpine` or `-bookworm` if wanted), because
  [`actions/setup-go`](../../actions/setup-go/README.md) reads the version from
  the first `FROM golang:` line, and a build argument there gives it nothing to
  read.
- `git` is installed where the variant ships none (alpine), because both the
  private-module fetch and `-buildvcs` need it.
- `GOPRIVATE` names the module path prefixes (the vanity domains, matching
  `actions/setup-go`'s default), not the `github.com/mkmba-nz` URL the
  modules are fetched from, which a vanity import path never matches.
- Both stages float on version tags (`golang:<major.minor>[-<variant>]` and
  `alpine:3.22` or a `distroless` image), so an ordinary rebuild picks up Go
  patch releases and OS fixes.
- **Modules live in the `go mod download` layer**, so whenever that step is
  served from the layer cache its modules come with it, and `go build` can never
  find them missing the way it does when they sit in a cache mount that starts
  empty.
- **No module cache mount on the build `RUN`** (nor on the download `RUN`):
  a mount at the module cache shadows the layer's modules, so `go build`
  downloads them again, which fails for a private module because the build
  `RUN` has no credential.
- **The build cache mount is cold every CI run and nothing depends on it**: it
  exists only to keep compiled objects out of the builder layer, which on a
  self-hosted runner the workflow's `cache-to` (`mode=max`) exports to the
  [layer cache](#layer-cache).
- The official `golang` image sets `GOTOOLCHAIN=local` — do not unset it — so a
  `go.mod` requiring a newer Go than the `FROM` tag fails at the download step
  (and whoever raises the `go` directive raises the tag in the same change)
  rather than fetching a toolchain that leaves the `FROM` line, which
  `actions/setup-go` reads, naming a version the image no longer builds with.
- `.dockerignore` must keep `.git` and must exclude no tracked file (check it
  against `git ls-files`), because `-buildvcs` stamps the binary `(modified)`
  when a tracked file is missing from the copied tree.
- `safe.directory` carries no credential, and it keeps git working when the
  copied tree's owner differs from the build user.
- Cache mounts for non-Go steps (an `apt` cache, say) are allowed on the same
  terms: cold every run, with nothing depending on them.

A build whose context is a subdirectory of the repository rather than its root
has no `.git` to stamp from, so it sets `-buildvcs=false` explicitly instead.
`-buildvcs=true` is the template's default.

The caller's side:

```yaml
    with:
      # ...the inputs from Usage above, plus:
      private-modules: true      # only when go.mod names a private module
      platforms: linux/arm64     # only for an arm64 image
```

Leave `runs-on` unset so the workflow picks a native runner for a
single-platform build (see the `build-and-push.yml` Inputs table above).

### Exceptions

These do not follow the template:

- **cgo builds** (such as a SQLite-linking stage built inside an image) link
  libc, so they use a Debian-variant `golang` builder and static `-extldflags`.
- **Images of an upstream project with its own complex build** keep building
  on the runner through the upstream Makefile, with the Dockerfile only copying
  the output in.
- **Go builds that are not images** (such as the GitHub token broker Lambda)
  build on the runner with `actions/setup-go` on a native runner, with
  `CGO_ENABLED=0`, `-trimpath` and an explicit `GOARCH`.

### Verifying a build

In a correct run, the build step's log shows no `go: downloading` lines under
`go build` (every module came from the download layer). The run that proves it
is one where the `go mod download` step is reported `CACHED` but `go build`
still runs, which needs a [layer cache](#layer-cache): in CI, only a
self-hosted build that gets one can show it. The clean-checkout check is the
local build from [Outside CI](#outside-ci), run from a fresh clone (without the
`--secret` for a repository that fetches no private module):

```bash
docker build --secret id=github_token,env=GITHUB_PAT -t my-service .
```

### Verifying attestations

Pushed tags are an OCI image index (platform image plus attestation
manifest). Provenance is the action default; this workflow also attaches an
SPDX SBOM. Inspect a pushed tag:

```bash
docker buildx imagetools inspect <registry>/<repo>:<sha> --format '{{ json .SBOM }}'
docker buildx imagetools inspect <registry>/<repo>:<sha> --format '{{ json .Provenance }}'
```

## Fetching private modules

This section covers fetching private modules **inside an image build**. A job
that runs `go build`, `go test` or `govulncheck` directly on the runner gets
this from [`actions/setup-go`](../../actions/setup-go/README.md) instead, which
wires up an `insteadOf` rewrite and `GOPRIVATE` for the rest of the job on every
call — that job needs `id-token: write`. The notes below on
`x-access-token:`, org scoping and `GOPRIVATE` apply to both.

A credential is mounted into the build as the BuildKit secret `github_token`,
readable at BuildKit's default target `/run/secrets/github_token` for the
duration of the single `RUN` that mounts it. Which credential depends on
`private-modules`: set, the workflow mints a short-lived org-wide read-only
token per run through
[`actions/github-org-token`](../../actions/github-org-token/README.md), needing
no secret from the caller and no permission beyond the `id-token: write`
[Usage](#usage) already requires; unset, no credential is mounted.

Keeping it there is the consumer's job: **the token must not be written
anywhere that survives the `RUN`.** Supply the URL rewrite to the module fetch
itself, as shell-local environment on the same `RUN` that mounts the secret,
exactly as the `go mod download` step of the
[Go image template](#building-a-go-image) does.

- **Do not use `git config --global` to install the rewrite.** That writes the
  token in cleartext to `/root/.gitconfig`, which is part of the layer's
  filesystem — and on a self-hosted runner this workflow's `cache-to`
  (`mode=max`) exports that layer to the [layer cache](#layer-cache), where
  anyone who can read the cache can recover it. If the layer is part of the
  final image, anyone who can pull the image can recover it too. Mounting the
  secret and then doing `git config --global` closes nothing.
- **The workspace checkout holds no git credential.** The workflow checks out
  with `persist-credentials: false`, so the
  `http."https://github.com/".extraheader` carrying the job's `GITHUB_TOKEN` is
  removed before the checkout step finishes, not left in `.git/config` for the
  rest of the job. Without that, a build context including `.git` (as a Go build
  needs, to stamp VCS info) copies the token into a layer — exported to the
  layer cache by the route above where there is one, and into the pushed image
  too where the copy lands in the final stage. So a `git` operation inside the
  build inherits no credential from the copied work tree: every authenticated
  fetch must use the `github_token` secret above.
- The `GIT_CONFIG_*` assignments are shell-local, not `ENV`, so they are not
  recorded in the image config either. Settings that carry no credential (say
  `safe.directory`) are still fine as an ordinary `git config --global`.
- **`x-access-token:` is load-bearing.** `https://<token>@github.com/` puts the
  token in the username with no password, which git treats as incomplete
  credentials: it tries to prompt, and `go mod download` sets
  `GIT_TERMINAL_PROMPT=0`, so the fetch fails rather than authenticating.
- The rewrite is scoped to the `mkmba-nz` prefix rather than all of
  `https://github.com/`, so the token is only ever attached to requests for
  this org's repositories.
- `# syntax=docker/dockerfile:1` selects the BuildKit frontend; under the
  classic builder `--mount` is a parse error. `GOPRIVATE` stops go resolving
  these modules through the public proxy and checksum database, which it would
  otherwise do without ever invoking git.
- BuildKit mounts the secret `mode=0400` owned by root. A stage that has
  switched to a non-root `USER` needs `--mount=type=secret,id=github_token,uid=<uid>`
  or it gets a permission denied on the `cat`.

### Outside CI

The same Dockerfile builds locally and on fly; only the way the secret is
supplied changes. Both need `GITHUB_PAT` set to a read-only PAT in the calling
shell, and `docker build` needs BuildKit (the default from Docker 23):

```bash
# local
docker build --secret id=github_token,env=GITHUB_PAT -t my-service .

# fly
fly deploy --build-secret github_token="$GITHUB_PAT"
```

The `id=…,env=…` form is `docker build` syntax; flyctl's `--build-secret`
takes plain `NAME=VALUE` pairs.

Note that the rewritten URL contains the token, so git prints it in full in
authentication error messages and under `GIT_TRACE` / `go mod download -x`.
Actions masks registered secrets in workflow logs; a local or fly build has no
such masking, so do not paste failing build output around.

# `deploy-to-ecs.yml`

Reusable workflow that deploys a previously built image to ECS. Its inputs are
declared in the workflow file. The one that chooses the runner:

| Input     | Required | Default | Description |
|-----------|----------|---------|-------------|
| `runs-on` | no       | (none)  | Runner label for the deploy job. Unset, the job runs on the calling repository's `mkmba_arm64_runner` variable when set, otherwise `ubuntu-latest` |

The [release-file deploy workflows](#deploy-release-file-to-ecsyml) call this
one without `runs-on`, so their deploys follow the variable.

# `check-terraform.yml`

Checks Terraform formatting on pull requests to `main`. It runs on the
repository's `mkmba_arm64_runner` variable when set, otherwise `ubuntu-latest`.

# `self-test-actions.yml`

Not called by a consumer: it exercises the org-token path here rather than in
somebody else's build. It mints against the deployed `github-token-broker`
through [`actions/github-org-token`](../../actions/github-org-token/README.md)
and checks that a second call in the same job reuses that token, that
[`actions/setup-go`](../../actions/setup-go/README.md) wires it into git, and
that a job without `id-token: write` fails rather than degrading. Runs on
pushes to `main` under `actions/`, on a weekday morning schedule, and on
demand; its header comment says why not on a pull request.

# `deploy-release-file-to-ecs.yml`

Reusable workflow that deploys one ECS task family to production when a push changes that service's entry in the
release file, `.mkmba/production-revisions.yaml` (see
[`actions/production-revisions`](../../actions/production-revisions/README.md)). The caller is one small workflow per
service, triggered by a push that touches the file. A push that changes a different service's entry, or only a
comment, deploys nothing.

The deploy reads the entry at the head of the production branch when it runs, not as the push left it, and the
task family's concurrency group is held across both jobs, so a cancelled or re-run older deploy never rolls a
service back. Every job runs on the calling repository's `mkmba_arm64_runner` variable when set, otherwise
`ubuntu-latest`. The deploy itself is a call to [`deploy-to-ecs.yml`](deploy-to-ecs.yml) at `main`, which is the
workflow the production deploy roles trust; do not copy its steps into a caller.

The chain is caller, `deploy-release-file-to-ecs.yml`, `deploy-release-file-entry.yml`, `deploy-to-ecs.yml`, which is
GitHub's limit of four workflow levels: `deploy-to-ecs.yml` cannot call another reusable workflow without breaking
these callers.

## Inputs

| Input | Required | Default | Description |
|-------|----------|---------|-------------|
| `service` | yes | | The service's key in the release file. |
| `role-to-assume` | yes | | Passed to `deploy-to-ecs.yml`. |
| `registry` | yes | | Passed to `deploy-to-ecs.yml`. |
| `region` | yes | | Passed to `deploy-to-ecs.yml`. |
| `cluster-name` | yes | | Passed to `deploy-to-ecs.yml`; also names the concurrency group. |
| `repo-name` | yes | | Passed to `deploy-to-ecs.yml`. |
| `task-family` | yes | | Passed to `deploy-to-ecs.yml`; also names the concurrency group. |
| `branch` | no | `main` | The production branch the release file is read from, for example `mkmba/production`. |
| `service-name` | no | `""` | The ECS service to roll; blank for a scheduled task, which only registers. |
| `put-version` | no | `true` | Deprecated and ignored; still declared so that callers passing it keep working. |

The image deployed is the release file entry's commit, passed as `image-tag`: it must already have been built and
pushed to `repo-name`. The caller needs `secrets: inherit` and must grant `id-token: write` and `contents: read`.

## Usage

```yaml
# .github/workflows/deploy-web-production.yml in the consumer repo
name: deploy-web-production
on:
  push:
    branches: [ "main" ]            # the production branch
    paths: [ ".mkmba/production-revisions.yaml" ]

jobs:
  deploy:
    permissions:
      id-token: write
      contents: read
    uses: mkmba-nz/github-infra/.github/workflows/deploy-release-file-to-ecs.yml@main
    secrets: inherit
    with:
      service: web
      branch: main                  # for example mkmba/production
      role-to-assume: arn:aws:iam::111111111111:role/example-production-deploy
      registry: 111111111111.dkr.ecr.ap-southeast-2.amazonaws.com
      region: ap-southeast-2
      cluster-name: example-production
      repo-name: example/web
      task-family: example-web
      service-name: example-web
```

The caller's `on.push.branches` must list the same branch it passes as `branch`.

# `deploy-release-file-entry.yml`

Called by `deploy-release-file-to-ecs.yml`; consumers do not call it. It checks out only `.mkmba` from the head
of `branch`, reads the service's entry with `actions/production-revisions`, and calls `deploy-to-ecs.yml` with the
entry as `image-tag`. It is a separate workflow so that the caller's concurrency group covers both of its jobs.

Its inputs, permissions and secrets are those of `deploy-release-file-to-ecs.yml`.

# `test-production-revisions.yml`

Runs the unit tests of [`actions/production-revisions`](../../actions/production-revisions/README.md) on pull requests
to `main` that touch that directory or this workflow.

# `storekeeper-android.yml`

Builds and tests every Android mobile app that an app source's storekeeper file,
`.mkmba/storekeeper.yaml`, declares, pushes the unsigned bundles to the `storekeeper` service, and reports
to it. The caller holds no push logic and no secret.

The workflow neither signs nor waits for signing. The service has the signer sign a mobile build after the
run, so a run can pass and its signing still fail.

Renaming or moving this file breaks the pusher role's trust policy, the tailnet identity and the service's
configuration, which all pin `mkmba-nz/github-infra/.github/workflows/storekeeper-android.yml@refs/heads/main`.

## Usage

```yaml
# .github/workflows/storekeeper.yml in the app source's repository
name: storekeeper
on:
  push:
    branches: [main]
    paths: ['.mkmba/storekeeper.yaml', 'path/to/app/**']
  pull_request:
    branches: [main]
    paths: ['.mkmba/storekeeper.yaml', 'path/to/app/**']
  schedule:
    - cron: '17 18 * * *'
  workflow_dispatch:
jobs:
  android:
    permissions:
      contents: read
      id-token: write
      pull-requests: read   # optional
    uses: mkmba-nz/github-infra/.github/workflows/storekeeper-android.yml@main
```

- Call it from **one** workflow file in a repository: version codes come from that workflow's run number.
- The calling job must grant `contents: read` and `id-token: write` on every trigger, pull requests included. Only the push
  and tailnet jobs use `id-token`.
- `pull-requests: read` is optional. With it, `declare` tells the service which pull request each change to
  the storekeeper file arrived through and who approved it. `declare` has every permission the calling job
  grants, so grant no more than these three.
- The calling job must name no `environment`, which would change the OIDC subject.
- The repository must be private.

## Inputs

None, and no secrets. Everything comes from the storekeeper file. The workflow reads these organisation
variables: `TS_STOREKEEPER_OAUTH_CLIENT_ID`, `TS_STOREKEEPER_AUDIENCE`, `STOREKEEPER_URL` (the service's base URL, `https://storekeeper.<tailnet>.ts.net`) and
`mkmba_corp_account_id`.

## Jobs

| Job | Runs on | When | Does |
|---|---|---|---|
| `declare` | `ubuntu-latest` | pusher runs | sends the storekeeper file to the service, with the commits that changed it |
| `plan` | `ubuntu-latest` | always | checks the storekeeper file; a refused file builds nothing |
| `build <name>` | `mkmba-x64` | always | unit tests, then instrumented tests on an emulator for apps that name a task for them, then the bundle task |
| `push <name>` | `mkmba-x64` | pusher runs, apps with an `upload_key_version` | writes the unsigned bundle and its record |
| `report` | `ubuntu-latest` | pusher runs, whatever happened before | sends each app's result to the service |

`declare` asks the service for the commit whose storekeeper file it last accepted, and sends each commit that
changed the file since then, oldest first: at most the newest 20. When the service has accepted none, or that
commit's history cannot be read, it sends only the run's own commit, if that changed the file. The service only shows them, so a commit or
pull request that cannot be read is left out with a warning, and the job carries on.

A **pusher run** is a `push`, `schedule` or `workflow_dispatch` run on `refs/heads/main`. Every other run
builds and tests only. No build or push job depends on the service: if a tailnet job fails because the
service is down, re-run the failed jobs.

## What is pushed

For each mobile app with an `upload_key_version`, the `push` job checks the bundle against what the build
job reported and was given, then writes two objects to the mobile builds bucket, the bundle first:

- `unsigned/<area>/<mobile app>/<version code>/bundle.aab`: the unsigned bundle, unchanged
- `unsigned/<area>/<mobile app>/<version code>/record.json`: what the bundle is, with its SHA-256

`<area>` is the job's OIDC subject. The job reports `pushed` for the app; an app with no upload key reports
`built`, and any failure `failed`.

## What the build is given

The workflow runs `./gradlew` in `app_source.path`. Either commit the Gradle wrapper there, or commit a
`bootstrap.sh` that generates it: `gradlew` and `gradle/wrapper/`, from a pinned Gradle release whose SHA-256 the
script checks. When there is no `gradlew`, the build first runs `bash ./bootstrap.sh` there, and
the app's build fails if the script fails or leaves no `gradlew`, or if there is no `bootstrap.sh` either.
`bootstrap.sh` runs in the build job only, like the rest of the app source's code.

The build runs the unit-test task, then the instrumented-test task if the app names one, then the bundle task,
each with:

| Gradle project property | Value |
|---|---|
| each key of `gradle_properties` | its string value |
| `storekeeper.versionCode` | the version code |
| `storekeeper.applicationId` | the file's `application_id` |

The build **must** use the last two:

```kotlin
android {
    defaultConfig {
        applicationId = providers.gradleProperty("storekeeper.applicationId").get()
        versionCode = providers.gradleProperty("storekeeper.versionCode").get().toInt()
    }
}
```

The bundle is expected at `bundle_path`, relative to `app_source.path`, after the bundle task. It must be
unsigned: do not configure a release signing config. The push job refuses a bundle that is signed, or
whose application ID or version code differs from what the build was given.

No Gradle or SDK cache is used.

### Instrumented tests

For a mobile app with an `instrumented_test_task`, the build starts an Android emulator after the unit tests,
runs the task with it as the connected device, and stops it before the bundle task. It does so on every
trigger, pull requests included. The emulator runs `system-images;android-36;default;x86_64` (Android 16,
no Google APIs) with no window and the default hardware profile.

The app's build fails, and nothing is pushed, if a test fails or if the emulator exits early or has not
booted within 5 minutes. In the second case the log shows the emulator's own output.

So that the task works, the Gradle build must:

- name a task that runs on a connected device, such as `connectedDebugAndroidTest`, not a Gradle managed
  device task, which needs its own system image;
- set `testInstrumentationRunner`, and have the runner's library as an `androidTestImplementation` dependency;
- have a `minSdk` of at most 36, include `x86_64` in any native libraries, and need no Google APIs.

## Version codes

`run number * 100 + run attempt + version_code_offset`, which must be under 2,100,000,000. A later run or
re-run therefore gets a higher one. GitHub restarts run numbers if the calling workflow file is renamed or
replaced; raise `version_code_offset` then.

A re-run of the `push` job for a bundle that an earlier attempt pushed writes the same bytes again.

## The storekeeper file

```yaml
app_source:
  path: apps/example                      # required: the Gradle project, from the repository's root

mobile_apps:
  - name: example-one                     # required, unique
    android:                              # optional: a mobile app without it is not built
      application_id: org.example.one     # required
      unit_test_task: testReleaseUnitTest # required
      instrumented_test_task: connectedDebugAndroidTest # optional: run on an emulator
      bundle_task: bundleRelease          # required
      bundle_path: app/build/outputs/bundle/release/app-release.aab  # required, from app_source.path
      upload_key_version: 00000000-0000-4000-8000-000000000000       # optional: without it, not pushed
      store_account: example-play         # optional: without it, never published
      gradle_properties:                  # optional: string values
        flavour: one
      version_code_offset: 0              # optional: a whole number, 0 or more
      production:                         # optional
        version_code: 41201               # required in a production entry
        rollout_fraction: 0.2             # optional: above 0, at most 1

store_accounts:                           # optional: the store accounts this repository owns, at most 10
  - name: example-play                    # required, unique
    store: google-play                    # required: the only store so far
    service_account: publisher@example-play.iam.gserviceaccount.com   # required, unique
    workload_identity_provider: projects/123456789012/locations/global/workloadIdentityPools/storekeeper/providers/aws   # required
    repositories:                         # optional: who may publish to it
      - repository: example/apps          # required, unique in the store account
        application_ids: [org.example.one] # each unique in the store account
```

A file with a `store_accounts` list, even an empty one, may leave out both `app_source` and `mobile_apps`:
nothing is built, and the service still reads the list.

| Value | Pattern |
|---|---|
| `name` | `^[a-z0-9][a-z0-9-]{0,62}$` |
| `application_id`, `store_accounts[].repositories[].application_ids` | `^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$`; a mobile app's `application_id` at most 150 characters |
| `unit_test_task`, `instrumented_test_task`, `bundle_task` | `^[A-Za-z0-9:_-]{1,200}$` |
| `app_source.path`, `bundle_path` | `^[A-Za-z0-9._/-]{1,300}$`, relative, no `..` or empty segment |
| `upload_key_version` | a UUID, lower case |
| `store_account`, `store_accounts[].name` | `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` |
| `store_accounts[].service_account` | `^[a-z0-9-]+@[a-z0-9-]+\.iam\.gserviceaccount\.com$` |
| `store_accounts[].workload_identity_provider` | `^projects/[0-9]+/locations/global/workloadIdentityPools/[a-z0-9-]+/providers/[a-z0-9-]+$` |
| `store_accounts[].repositories[].repository` | `^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$` |
| a `gradle_properties` key | `^[A-Za-z][A-Za-z0-9_.]{0,99}$` |
| `version_code_offset`, `production.version_code` | a whole number from 0 to 2,100,000,000 |

The file is refused, and nothing is built, for an unknown key, a missing or empty required key, a repeated
key or mobile app name, or a value that does not match its pattern. So it is for more than 10 store accounts,
a `store` other than `google-play`, or a repeated store account name, service account, repository or
application ID, within the scope the comments above give. It is read with YAML 1.2's types, and
`gradle_properties` values must be strings: quote numbers and booleans. An `instrumented_test_task` with no
value counts as absent.

# `test-storekeeper.yml`

Runs the unit tests of `actions/storekeeper`, the steps of `storekeeper-android.yml`, on pull requests to
`main` that touch that directory or this workflow.
