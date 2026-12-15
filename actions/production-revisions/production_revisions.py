#!/usr/bin/env python3
"""Reads and checks the release file, .mkmba/production-revisions.yaml.

The release file maps each service promoted by it to the full hash of the commit production runs,
one `<service>: "<hash>"` line per service. A merge to the production branch that changes a service's
entry deploys that service to production. Nothing here is specific to one repository: the caller
names the services, their staging deploy workflows and the production branch.

Commands:

  changed SERVICE BEFORE AFTER
      Prints `true` when a commit in BEFORE..AFTER changed SERVICE's entry, otherwise `false`. An
      entry a commit adds or removes is not a change: creating the file, or adding a service to it,
      deploys nothing.

  entry SERVICE
      Prints SERVICE's entry in the release file in the working tree.

  check --staging-workflow SERVICE=WORKFLOW... [--branch BRANCH]
      Fails unless each service named by --staging-workflow has exactly one entry, the full hash
      of a commit on origin/BRANCH (default main) on which WORKFLOW, the service's staging deploy,
      succeeded, and no other service has one. Needs `gh`.
"""

import argparse
import json
import re
import subprocess
import sys

PATH = ".mkmba/production-revisions.yaml"

# Values are quoted so that YAML always reads them as strings: an unquoted hash made only of
# digits would be read as a number.
LINE = re.compile(r'^([a-z0-9_]+): "([^"]*)"$')
FULL_HASH = re.compile(r"^[0-9a-f]{40}$")


class ReleaseFileError(Exception):
    pass


def parse(text):
    """Returns the file's entries as a dict, rejecting anything but entries, comments and blanks."""
    entries = {}
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip() or line.startswith("#"):
            continue
        match = LINE.match(line)
        if not match:
            raise ReleaseFileError(f'{PATH}:{number}: expected `<service>: "<commit>"`, got {line!r}')
        service, revision = match.groups()
        if service in entries:
            raise ReleaseFileError(f"{PATH}:{number}: {service} has a second entry")
        entries[service] = revision
    return entries


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def entries_at(commit):
    """The file's entries at a commit, or none where the file does not exist there."""
    exists = subprocess.run(["git", "cat-file", "-e", f"{commit}:{PATH}"], capture_output=True)
    if exists.returncode != 0:
        return {}
    return parse(git("show", f"{commit}:{PATH}"))


def changed(service, before, after):
    # Every commit of the push, not only its last: a rebase merge pushes all of a pull request's
    # commits at once, and an earlier one may be the one that changed the entry.
    for commit in git("rev-list", "--first-parent", f"{before}..{after}").split():
        old = entries_at(f"{commit}^").get(service)
        new = entries_at(commit).get(service)
        if old is not None and new is not None and old != new:
            return True
    return False


def read_entries():
    try:
        with open(PATH) as f:
            return parse(f.read())
    except FileNotFoundError:
        raise ReleaseFileError(f"{PATH}: file not found")


def entry(service):
    entries = read_entries()
    revision = entries.get(service)
    if revision is None:
        raise ReleaseFileError(f"{PATH} has no entry for {service}")
    if not FULL_HASH.match(revision):
        raise ReleaseFileError(f"{PATH}: {service}'s entry {revision!r} is not a full commit hash")
    return revision


def staging_deploy_succeeded(workflow, revision):
    out = subprocess.run(
        ["gh", "run", "list", "--workflow", workflow, "--commit", revision, "--status", "success",
         "--limit", "1", "--json", "databaseId"],
        check=True, capture_output=True, text=True).stdout
    return len(json.loads(out)) > 0


def problems(entries, staging_workflows, branch_ref):
    """Every reason the entries cannot be promoted, one per line. staging_workflows maps each
    service promoted by the file to the workflow that builds its image and deploys it to staging:
    only a commit that workflow deployed has an image to promote."""
    found = [f"{service} has no entry" for service in staging_workflows if service not in entries]
    for service, revision in entries.items():
        if service not in staging_workflows:
            found.append(f"{service} is not promoted by the release file")
        elif not FULL_HASH.match(revision):
            found.append(f"{service}: {revision!r} is not a full commit hash")
        elif subprocess.run(["git", "cat-file", "-e", f"{revision}^{{commit}}"],
                            capture_output=True).returncode != 0:
            found.append(f"{service}: {revision} is not a commit in this repository")
        elif subprocess.run(["git", "merge-base", "--is-ancestor", revision, branch_ref],
                            capture_output=True).returncode != 0:
            found.append(f"{service}: {revision} is not on {branch_ref}")
        elif not staging_deploy_succeeded(staging_workflows[service], revision):
            found.append(f"{service}: {revision} has no successful {staging_workflows[service]} run, "
                         "so there is no image of it to deploy")
    return found


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    changed_parser = commands.add_parser("changed")
    changed_parser.add_argument("service")
    changed_parser.add_argument("before")
    changed_parser.add_argument("after")
    entry_parser = commands.add_parser("entry")
    entry_parser.add_argument("service")
    check_parser = commands.add_parser("check")
    check_parser.add_argument("--staging-workflow", action="append", required=True,
                              metavar="SERVICE=WORKFLOW")
    check_parser.add_argument("--branch", default="main")
    args = parser.parse_args(argv)

    try:
        if args.command == "changed":
            print("true" if changed(args.service, args.before, args.after) else "false")
        elif args.command == "entry":
            print(entry(args.service))
        else:
            staging_workflows = dict(w.split("=", 1) for w in args.staging_workflow)
            found = problems(read_entries(), staging_workflows,
                             f"origin/{args.branch}")
            for problem in found:
                print(f"::error file={PATH}::{problem}")
            return 1 if found else 0
    except ReleaseFileError as e:
        print(f"::error file={PATH}::{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
