#!/usr/bin/env python3
"""The steps of .github/workflows/storekeeper-android.yml.

One command per step, taking everything it is given from the environment, so
that no value from a caller's storekeeper file is ever part of a script.
"""

import base64
import contextlib
import glob
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

AUDIENCE = "storekeeper"
MOBILE_BUILD_BUCKET = "mkmba-storekeeper-mobile-builds-use2"
MOBILE_BUILD_REGION = "us-east-2"
STOREKEEPER_FILE = ".mkmba/storekeeper.yaml"

# A version code is run number * ATTEMPTS + run attempt + the file's offset.
ATTEMPTS = 100
VERSION_CODE_CEILING = 2_100_000_000

# Seconds to wait before each further try of a call the service did not take.
RETRY_DELAYS = (10, 20, 40, 60, 90)

# What the declare job looks up about changes to the storekeeper file: at most
# this many commits, the newest ones, in about this many seconds of GitHub calls.
MAX_COMMITS = 20
LOOKUP_SECONDS = 60
LOOKUP_TIMEOUT = 10
# Characters of an author's name or a commit's first line: no size of either fails the call.
MAX_TEXT = 500

# The emulator for instrumented tests, from the one system image on the runner.
SYSTEM_IMAGE = "system-images;android-36;default;x86_64"
AVD = "storekeeper"
EMULATOR_PORT = 5554
# Seconds: how long it may take to boot, how often that is asked, and how long it has to stop.
BOOT_TIMEOUT = 300
BOOT_POLL = 5
STOP_TIMEOUT = 30

NAME = r"[a-z0-9][a-z0-9-]{0,62}"
APPLICATION_ID = r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+"
TASK = r"[A-Za-z0-9:_-]{1,200}"
PATH = r"[A-Za-z0-9._/-]{1,300}"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
STORE_ACCOUNT = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
PROPERTY_KEY = r"[A-Za-z][A-Za-z0-9_.]{0,99}"
REPOSITORY = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
SERVICE_ACCOUNT = r"[a-z0-9-]+@[a-z0-9-]+\.iam\.gserviceaccount\.com"
IDENTITY_PROVIDER = (r"projects/[0-9]+/locations/global/workloadIdentityPools/[a-z0-9-]+"
                     r"/providers/[a-z0-9-]+")
MAX_STORE_ACCOUNTS = 10


class Failure(Exception):
    """A step failed for a reason its message gives in full."""


def one_line(text):
    """Text that cannot start a workflow command: an error can quote the file."""
    return str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


# The storekeeper file


def load_yaml(text):
    """One YAML document, refusing duplicate keys, with YAML 1.2's core types.

    PyYAML's own rules are YAML 1.1's, under which `on` is a boolean and a
    repeated key silently replaces the first one.
    """
    import yaml

    class Loader(yaml.SafeLoader):
        yaml_implicit_resolvers = {}

        def construct_mapping(self, node, deep=False):
            seen = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=True)
                if not isinstance(key, str):
                    raise Failure(f"a key is not a string: {key!r}")
                if key in seen:
                    raise Failure(f"duplicate key: {key}")
                seen.add(key)
            return super().construct_mapping(node, deep=deep)

    for tag, pattern, first in (
        ("null", r"^(?:~|null|Null|NULL|)$", ["~", "n", "N", ""]),
        ("bool", r"^(?:true|True|TRUE|false|False|FALSE)$", list("tTfF")),
        ("int", r"^[-+]?(?:0|[1-9][0-9]*)$", list("-+0123456789")),
        ("float", r"^[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?$",
         list("-+.0123456789")),
    ):
        Loader.add_implicit_resolver(f"tag:yaml.org,2002:{tag}", re.compile(pattern), first)

    try:
        return yaml.load(text, Loader=Loader)
    except Failure:
        raise
    # PyYAML also fails on a bad tagged value or deep nesting with other errors.
    except Exception as error:
        raise Failure(f"not YAML: {error}") from error


def mapping(value, where, required, optional=()):
    if not isinstance(value, dict):
        raise Failure(f"{where}: must be a mapping")
    for key in value:
        if key not in required and key not in optional:
            raise Failure(f"{where}: unknown key {key}")
    for key in required:
        if value.get(key) in (None, "", [], {}):
            raise Failure(f"{where}: {key} is required")
    return value


def string(value, where, pattern, limit=None):
    if not isinstance(value, str) or not re.fullmatch(pattern, value) or (limit and len(value) > limit):
        raise Failure(f"{where}: does not match its pattern")
    return value


def relative_path(value, where):
    string(value, where, PATH)
    if any(segment in ("", "..") for segment in value.split("/")):
        raise Failure(f"{where}: must be relative, with no '..' or empty segment")
    return value


def whole_number(value, where):
    if type(value) is not int or not 0 <= value <= VERSION_CODE_CEILING:
        raise Failure(f"{where}: must be a whole number from 0 to {VERSION_CODE_CEILING}")
    return value


def items(value, where):
    """A list's elements. As in the service, a key with no value counts as absent."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise Failure(f"{where}: must be a list")
    return value


def check_store_accounts(accounts):
    """Refuse what the service refuses. Registering a store account is the service's alone."""
    if len(accounts) > MAX_STORE_ACCOUNTS:
        raise Failure(f"store_accounts: at most {MAX_STORE_ACCOUNTS} store accounts")
    names, service_accounts = set(), set()
    for index, account in enumerate(accounts):
        where = f"store_accounts[{index}]"
        mapping(account, where,
                ("name", "store", "service_account", "workload_identity_provider"), ("repositories",))
        name = string(account["name"], f"{where}.name", STORE_ACCOUNT)
        if name in names:
            raise Failure(f"two store accounts are named {name}")
        names.add(name)
        if account["store"] != "google-play":
            raise Failure(f"{where}.store: must be google-play")
        service_account = string(account["service_account"], f"{where}.service_account", SERVICE_ACCOUNT)
        if service_account in service_accounts:
            raise Failure(f"two store accounts have the service account {service_account}")
        service_accounts.add(service_account)
        string(account["workload_identity_provider"], f"{where}.workload_identity_provider",
               IDENTITY_PROVIDER)

        repositories, allowed = set(), set()
        for position, entry in enumerate(items(account.get("repositories"), f"{where}.repositories")):
            entry_where = f"{where}.repositories[{position}]"
            mapping(entry, entry_where, ("repository",), ("application_ids",))
            repository = string(entry["repository"], f"{entry_where}.repository", REPOSITORY).lower()
            if repository in repositories:
                raise Failure(f"{entry_where}: {repository} is listed twice")
            repositories.add(repository)
            for application_id in items(entry.get("application_ids"), f"{entry_where}.application_ids"):
                string(application_id, f"{entry_where}.application_ids", APPLICATION_ID)
                if application_id in allowed:
                    raise Failure(f"{entry_where}: {application_id} is listed twice in the store account")
                allowed.add(application_id)


def parse(text):
    """The mobile apps to build, or Failure when the whole file is refused."""
    document = load_yaml(text)
    # A repository may own store accounts and have no app source. An empty list of
    # them counts, so that the last one can be withdrawn.
    accounts_only = (
        isinstance(document, dict) and document.get("store_accounts") is not None
        and document.get("app_source") is None and document.get("mobile_apps") in (None, []))
    mapping(document, "the file",
            () if accounts_only else ("app_source", "mobile_apps"),
            ("app_source", "mobile_apps", "store_accounts"))
    check_store_accounts(items(document.get("store_accounts"), "store_accounts"))
    if accounts_only:
        return []
    source = mapping(document["app_source"], "app_source", ("path",))
    source_path = relative_path(source["path"], "app_source.path")
    if not isinstance(document["mobile_apps"], list):
        raise Failure("mobile_apps: must be a list")

    names = set()
    apps = []
    for index, entry in enumerate(document["mobile_apps"]):
        where = f"mobile_apps[{index}]"
        mapping(entry, where, ("name",), ("android",))
        name = string(entry["name"], f"{where}.name", NAME)
        if name in names:
            raise Failure(f"two mobile apps are named {name}")
        names.add(name)
        if "android" not in entry:
            continue
        where = f"{where}.android"
        android = mapping(
            entry["android"],
            where,
            ("application_id", "unit_test_task", "bundle_task", "bundle_path"),
            ("instrumented_test_task", "upload_key_version", "store_account",
             "gradle_properties", "version_code_offset", "production"),
        )
        app = {
            "name": name,
            "path": source_path,
            "application_id": string(android["application_id"], f"{where}.application_id",
                                     APPLICATION_ID, 150),
            "unit_test_task": string(android["unit_test_task"], f"{where}.unit_test_task", TASK),
            "bundle_task": string(android["bundle_task"], f"{where}.bundle_task", TASK),
            "bundle_path": relative_path(android["bundle_path"], f"{where}.bundle_path"),
            "instrumented_test_task": "",
            "upload_key_version": "",
            "gradle_properties": {},
            "version_code_offset": 0,
        }
        # As the service does, a key with no value counts as absent.
        if android.get("instrumented_test_task") is not None:
            app["instrumented_test_task"] = string(
                android["instrumented_test_task"], f"{where}.instrumented_test_task", TASK)
        if "upload_key_version" in android:
            app["upload_key_version"] = string(
                android["upload_key_version"], f"{where}.upload_key_version", UUID)
        if "store_account" in android:
            string(android["store_account"], f"{where}.store_account", STORE_ACCOUNT)
        if "gradle_properties" in android:
            properties = android["gradle_properties"]
            if not isinstance(properties, dict):
                raise Failure(f"{where}.gradle_properties: must be a mapping")
            for key, value in properties.items():
                string(key, f"{where}.gradle_properties key {key!r}", PROPERTY_KEY)
                if not isinstance(value, str):
                    raise Failure(f"{where}.gradle_properties.{key}: must be a string (quote it)")
            app["gradle_properties"] = properties
        if "version_code_offset" in android:
            app["version_code_offset"] = whole_number(
                android["version_code_offset"], f"{where}.version_code_offset")
        if "production" in android:
            entry_where = f"{where}.production"
            production = mapping(android["production"], entry_where,
                                 ("version_code",), ("rollout_fraction",))
            whole_number(production["version_code"], f"{entry_where}.version_code")
            if "rollout_fraction" in production:
                fraction = production["rollout_fraction"]
                if type(fraction) not in (int, float) or not 0 < fraction <= 1:
                    raise Failure(f"{entry_where}.rollout_fraction: must be above 0 and at most 1")
        apps.append(app)
    return apps


# GitHub


def env(name):
    value = os.environ.get(name)
    if not value:
        raise Failure(f"{name} is not set")
    return value


def append(variable, text):
    with open(env(variable), "a", encoding="utf-8") as handle:
        handle.write(text + "\n")


def summary(text):
    print(text)
    append("GITHUB_STEP_SUMMARY", text)


def github_request(path, accept):
    """A request to GitHub's API for a path of the run's repository."""
    return urllib.request.Request(
        f"{env('GITHUB_API_URL')}/repos/{env('GITHUB_REPOSITORY')}/{path}", headers={
            "Accept": accept,
            "Authorization": f"Bearer {env('GH_TOKEN')}",
        })


def read_storekeeper_file():
    """The file's text at the run's commit, read as data through the API."""
    request = github_request(f"contents/{STOREKEEPER_FILE}?ref={env('GITHUB_SHA')}",
                             "application/vnd.github.raw+json")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read().decode("utf-8")
    except (urllib.error.URLError, UnicodeDecodeError) as error:
        raise Failure(f"cannot read {STOREKEEPER_FILE} at {env('GITHUB_SHA')}: {error}") from error


def warning(text):
    print(f"::warning::{one_line(text)}")


def github(path, deadline):
    """GitHub's JSON answer for a path of the run's repository, asked before the deadline."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Failure(f"looking up commits took over {LOOKUP_SECONDS} seconds")
    request = github_request(path, "application/vnd.github+json")
    with urllib.request.urlopen(request, timeout=min(LOOKUP_TIMEOUT, remaining)) as response:
        return json.load(response)


def file_history(sha, deadline):
    """The newest commits up to `sha` that changed the storekeeper file, newest first."""
    query = urllib.parse.urlencode({"sha": sha, "path": STOREKEEPER_FILE, "per_page": 100})
    return github(f"commits?{query}", deadline)


def pull_request(sha, deadline):
    """The number of the merged pull request a commit arrived through, or None."""
    merged = [pull for pull in github(f"commits/{sha}/pulls?per_page=100", deadline)
              if pull["merged_at"] and pull["base"]["ref"] == env("GITHUB_REF_NAME")]
    return min(merged, key=lambda pull: pull["merged_at"])["number"] if merged else None


def approvers(number, deadline):
    """The logins whose approving review a pull request has."""
    states = {}
    # Oldest first: a reviewer's later verdict replaces an earlier one.
    for page in range(1, 6):
        reviews = github(f"pulls/{number}/reviews?per_page=100&page={page}", deadline)
        for review in reviews:
            if review["user"] and review["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                states[review["user"]["login"]] = review["state"]
        if len(reviews) < 100:
            return [login for login, state in states.items() if state == "APPROVED"]
    raise Failure(f"pull request {number} has too many reviews to read")


def oidc_token(audience):
    """A new GitHub OIDC token for this job, masked in the log."""
    url = f"{env('ACTIONS_ID_TOKEN_REQUEST_URL')}&audience={urllib.parse.quote(audience)}"
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {env('ACTIONS_ID_TOKEN_REQUEST_TOKEN')}",
    })
    with urllib.request.urlopen(request, timeout=60) as response:
        token = json.load(response)["value"]
    print(f"::add-mask::{token}")
    return token


def instance_id():
    """This runner instance's ID, from the instance metadata service."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = "http://169.254.169.254/latest"
    try:
        token = opener.open(urllib.request.Request(
            f"{base}/api/token", method="PUT",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"}), timeout=10).read().decode()
        return opener.open(urllib.request.Request(
            f"{base}/meta-data/instance-id",
            headers={"X-aws-ec2-metadata-token": token}), timeout=10).read().decode()
    except (urllib.error.URLError, OSError):
        return "unknown"


def work(*parts):
    path = os.path.join(env("RUNNER_TEMP"), "storekeeper", *parts)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


# A mobile app's state crosses jobs, and re-run attempts, as an artifact.


def write_state(state):
    with open(work("state", f"{state['name']}.json"), "w", encoding="utf-8") as handle:
        json.dump(state, handle)


def read_states():
    states = {}
    for path in glob.glob(work("state", "*.json")):
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
        states[state["name"]] = state
    return states


def sha256(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def version_code(run_number, run_attempt, offset):
    if not 1 <= run_attempt < ATTEMPTS:
        raise Failure(f"run attempt {run_attempt} does not fit the version code")
    code = run_number * ATTEMPTS + run_attempt + offset
    if code >= VERSION_CODE_CEILING:
        raise Failure(f"version code {code} is not under {VERSION_CODE_CEILING}")
    return code


# The bundle's own manifest


def varint(data, at):
    value = shift = 0
    while True:
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, at
        shift += 7
        if shift > 63:
            raise Failure("the bundle's manifest is malformed")


def message(data):
    """A protobuf message as {field number: [values]}."""
    fields = {}
    at = 0
    try:
        while at < len(data):
            tag, at = varint(data, at)
            kind = tag & 7
            if kind == 0:
                value, at = varint(data, at)
            else:
                if kind == 2:
                    length, at = varint(data, at)
                elif kind in (1, 5):
                    length = 8 if kind == 1 else 4
                else:
                    raise Failure("the bundle's manifest is malformed")
                value, at = data[at:at + length], at + length
                if len(value) != length:
                    raise Failure("the bundle's manifest is truncated")
            fields.setdefault(tag >> 3, []).append(value)
    except IndexError as error:
        raise Failure("the bundle's manifest is truncated") from error
    return fields


def one(fields, number, default=b""):
    values = fields.get(number, [default])
    if len(values) != 1:
        raise Failure("the bundle's manifest repeats a field")
    return values[0]


ANDROID_NAMESPACE = "http://schemas.android.com/apk/res/android"
VERSION_CODE_ID = 0x0101021B
VERSION_CODE_MAJOR_ID = 0x01010576


def manifest_identity(data):
    """(application ID, version code) of an aapt2 protobuf manifest.

    Field numbers are those of aapt's Resources.proto (XmlNode, XmlElement,
    XmlAttribute, Item and Primitive).
    """
    element = message(one(message(data), 1))
    if one(element, 3) != b"manifest":
        raise Failure("the bundle's manifest has no manifest element")

    packages = []
    codes = []
    for raw in element.get(4, []):
        attribute = message(raw)
        namespace = one(attribute, 1).decode()
        name = one(attribute, 2).decode()
        value = one(attribute, 3).decode()
        resource = one(attribute, 5, 0)
        if name == "package" and not namespace:
            packages.append(value)
        # Android and bundletool identify these by resource ID, not by name.
        is_code = resource == VERSION_CODE_ID
        named = namespace == ANDROID_NAMESPACE and name == "versionCode"
        if is_code != named:
            raise Failure("the bundle's manifest has an inconsistent versionCode attribute")
        if is_code:
            # The compiled integer is what Android reads.
            primitive = message(one(message(one(attribute, 6)), 7))
            if str(one(primitive, 6, one(primitive, 7, None))) != value:
                raise Failure("the bundle's manifest gives two version codes")
            codes.append(value)
        if resource == VERSION_CODE_MAJOR_ID or name == "versionCodeMajor":
            if value != "0":
                raise Failure("the bundle's manifest sets versionCodeMajor")

    if len(packages) != 1 or len(codes) != 1 or not re.fullmatch(r"[0-9]+", codes[0]):
        raise Failure("the bundle's manifest does not name one application ID and version code")
    return packages[0], int(codes[0])


def bundle_identity(path):
    try:
        with zipfile.ZipFile(path) as bundle:
            names = bundle.namelist()
            if len(names) != len(set(names)):
                raise Failure("the bundle holds two entries of one name")
            if any(re.fullmatch(r"META-INF/[^/]*\.(SF|RSA|DSA|EC)", n, re.IGNORECASE) for n in names):
                raise Failure("the bundle is already signed: the bundle task must not sign it")
            data = bundle.read("base/manifest/AndroidManifest.xml")
    except (zipfile.BadZipFile, KeyError) as error:
        raise Failure(f"not an Android App Bundle: {error}") from error
    return manifest_identity(data)


# Commands


def plan():
    apps = parse(read_storekeeper_file())
    pushing = [{key: app[key] for key in
                ("name", "application_id", "upload_key_version", "version_code_offset")}
               for app in apps if app["upload_key_version"]]
    append("GITHUB_OUTPUT", f"apps={json.dumps(apps)}")
    append("GITHUB_OUTPUT", f"push={json.dumps(pushing)}")
    summary(f"`{STOREKEEPER_FILE}` accepted: {len(apps)} Android mobile app(s), "
            f"{len(pushing)} with an upload key.")


def start():
    append("GITHUB_ENV", f"SK_STARTED={int(time.time())}")
    if os.environ.get("RUNNER_ENVIRONMENT") == "self-hosted":
        summary(f"Runner instance: `{instance_id()}`")


def start_build():
    start()
    # Written before anything can go wrong, to replace an earlier attempt's.
    write_state({"name": json.loads(env("SK_APP"))["name"], "result": "failed"})


def finish():
    summary(f"Duration: {int(time.time()) - int(env('SK_STARTED'))} seconds")


# The emulator


def wait_for_boot(process):
    deadline = time.monotonic() + BOOT_TIMEOUT
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise Failure(f"it exited with status {process.returncode}")
        try:
            booted = subprocess.run(
                ["adb", "-s", f"emulator-{EMULATOR_PORT}", "shell", "getprop",
                 "sys.boot_completed"], capture_output=True, timeout=30).stdout.strip() == b"1"
        except subprocess.TimeoutExpired:
            booted = False
        if booted:
            return
        time.sleep(BOOT_POLL)
    raise Failure(f"it had not booted after {BOOT_TIMEOUT} seconds")


def stop(process):
    """Ends the emulator and every process it started."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=STOP_TIMEOUT)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


@contextlib.contextmanager
def emulator(name):
    """A booted Android emulator, stopped on the way out."""
    # work() makes the parent directory: the virtual device's home, outside the checkout.
    home = os.path.dirname(work("avd", AVD))
    environment = {**os.environ, "ANDROID_AVD_HOME": home}
    log_path = work("emulator.log")
    process = None
    try:
        with open(log_path, "wb") as log:
            # A file, not the step's output, which a process left behind would hold open.
            output = {"stdout": log, "stderr": subprocess.STDOUT}
            try:
                # "no": the default hardware profile.
                subprocess.run(
                    ["avdmanager", "create", "avd", "--force", "--name", AVD,
                     "--package", SYSTEM_IMAGE],
                    env=environment, input=b"no\n", check=True, timeout=120, **output)
                subprocess.run(["adb", "start-server"], check=True, timeout=60, **output)
                # -accel on: without KVM it fails instead of booting very slowly.
                process = subprocess.Popen(
                    ["emulator", "-avd", AVD, "-port", str(EMULATOR_PORT), "-accel", "on",
                     "-no-window", "-gpu", "swiftshader_indirect", "-no-audio",
                     "-no-boot-anim", "-no-snapshot"],
                    env=environment, stdin=subprocess.DEVNULL, start_new_session=True, **output)
                wait_for_boot(process)
                # Unlocks the screen, so that UI tests are not behind the lock screen.
                subprocess.run(["adb", "-s", f"emulator-{EMULATOR_PORT}", "shell", "input",
                                "keyevent", "82"], timeout=30, **output)
            except (OSError, subprocess.SubprocessError, Failure) as error:
                with open(log_path, encoding="utf-8", errors="replace") as handle:
                    print(f"The emulator's log:\n{handle.read()}")
                raise Failure(f"the emulator for {name} did not boot: {error}") from error
        yield
    finally:
        if process:
            stop(process)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["adb", "kill-server"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)


def generate_wrapper(app, project):
    """Runs the app source's bootstrap.sh when it does not commit the Gradle wrapper."""
    gradlew = os.path.join(project, "gradlew")
    if os.path.isfile(gradlew):
        return
    where = f"{app['path']} of {app['name']}"
    if not os.path.isfile(os.path.join(project, "bootstrap.sh")):
        raise Failure(f"{where} has neither gradlew nor bootstrap.sh")
    if subprocess.run(["bash", "./bootstrap.sh"], cwd=project).returncode:
        raise Failure(f"bootstrap.sh in {where} failed")
    if not os.path.isfile(gradlew):
        raise Failure(f"bootstrap.sh in {where} left no gradlew")


def build():
    app = json.loads(env("SK_APP"))
    attempt = int(env("GITHUB_RUN_ATTEMPT"))
    code = version_code(int(env("GITHUB_RUN_NUMBER")), attempt, app["version_code_offset"])

    project = os.path.join(env("GITHUB_WORKSPACE"), app["path"])
    bundle = os.path.join(project, app["bundle_path"])
    if os.path.lexists(bundle):
        os.remove(bundle)
    # Ours last, so that the file's properties cannot replace them.
    properties = [f"-P{key}={value}" for key, value in app["gradle_properties"].items()]
    properties += [f"-Pstorekeeper.versionCode={code}",
                   f"-Pstorekeeper.applicationId={app['application_id']}"]

    def gradle(task, what="Gradle task"):
        if subprocess.run(["bash", "./gradlew", task, *properties],
                          cwd=project).returncode:
            raise Failure(f"{what} {task} of {app['name']} failed")

    generate_wrapper(app, project)
    gradle(app["unit_test_task"])
    if app.get("instrumented_test_task"):
        with emulator(app["name"]):
            gradle(app["instrumented_test_task"], "instrumented tests: Gradle task")
    gradle(app["bundle_task"])
    if not os.path.isfile(bundle):
        raise Failure(f"the bundle task left no file at {app['path']}/{app['bundle_path']}")

    copy = work("bundle", f"{app['name']}.aab")
    shutil.copyfile(bundle, copy)
    digest = sha256(copy)
    write_state({"name": app["name"], "result": "built", "build_attempt": attempt,
                 "version_code": code, "unsigned_sha256": digest})
    summary(f"`{app['name']}`: built, version code {code}, unsigned bundle SHA-256 `{digest}`")


def built_state(app):
    """The build job's report of this mobile app, checked against this run."""
    state = read_states().get(app["name"], {})
    if state.get("result") not in ("built", "pushed"):
        raise Failure(f"the build of {app['name']} did not produce a bundle")
    # The job that wrote this ran the app source's code: nothing in it is used unchecked.
    attempt = state.get("build_attempt")
    if type(attempt) is not int or attempt > int(env("GITHUB_RUN_ATTEMPT")):
        raise Failure(f"the build of {app['name']} reports an attempt this run has not had")
    code = version_code(int(env("GITHUB_RUN_NUMBER")), attempt, app["version_code_offset"])
    if state.get("version_code") != code:
        raise Failure(f"the build of {app['name']} reports a version code this run did not give it")
    string(state.get("unsigned_sha256"), f"the build of {app['name']}: unsigned_sha256",
           r"[0-9a-f]{64}")
    return {**state, "version_code": code}


def aws(*arguments, region, what):
    result = subprocess.run(["aws", "s3api", *arguments, "--region", region],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if result.returncode:
        raise Failure(f"{what}: {result.stderr.strip()}")


def push():
    app = json.loads(env("SK_APP"))
    name = string(app["name"], "name", NAME)
    application_id = string(app["application_id"], "application_id", APPLICATION_ID, 150)
    key_version = string(app["upload_key_version"], "upload_key_version", UUID)
    state = built_state(app)
    code = state["version_code"]

    bundle = work("bundle", f"{name}.aab")
    digest = sha256(bundle)
    if digest != state["unsigned_sha256"]:
        raise Failure("the bundle's SHA-256 is not the one the build job reported")
    identity = bundle_identity(bundle)
    if identity != (application_id, code):
        raise Failure(f"the bundle holds application ID {identity[0]} and version code "
                      f"{identity[1]}; the build was given {application_id} and {code}")

    # A repeat must write the same bytes: the service refuses a version code that
    # comes back with another SHA-256. So nothing here may vary between attempts.
    record = work("push", "record.json")
    with open(record, "w", encoding="utf-8") as handle:
        json.dump({
            "mobile_app": name,
            "platform": "android",
            "application_id": application_id,
            "version_code": code,
            "commit": env("GITHUB_SHA"),
            "run_id": int(env("GITHUB_RUN_ID")),
            "run_attempt": state["build_attempt"],
            "upload_key_version": key_version,
            "bundle_sha256": digest,
        }, handle)
    # The area is this job's own OIDC subject, which the pusher role is held to.
    try:
        claims = oidc_token("sts.amazonaws.com").split(".")[1]
        area = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["sub"]
    except (urllib.error.URLError, http.client.HTTPException, OSError,
            ValueError, KeyError, IndexError) as error:
        raise Failure(f"cannot read this job's OIDC subject: {error}") from None

    # The record second: it says that the bundle is there.
    for path, file in ((bundle, "bundle.aab"), (record, "record.json")):
        target = f"unsigned/{area}/{name}/{code}/{file}"
        aws("put-object", "--bucket", MOBILE_BUILD_BUCKET, "--key", target, "--body", path,
            region=MOBILE_BUILD_REGION,
            what=f"cannot write s3://{MOBILE_BUILD_BUCKET}/{target}")

    write_state({**state, "result": "pushed"})
    summary(f"`{name}`: pushed, version code {code}, unsigned bundle SHA-256 `{digest}`")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def call(route, body=None, delays=None, timeout=60):
    """The service's answer to one call, retried while it cannot be reached.

    A call with a body is a POST, and one without is a GET.
    """
    # From an organisation variable, which a repository's own can override: a
    # token is only ever sent to a tailnet node of the service's name.
    url = env("SK_SERVICE_URL").rstrip("/")
    if not re.fullmatch(r"https://storekeeper\.[a-z0-9-]+\.ts\.net", url):
        raise Failure("the STOREKEEPER_URL variable is not the service's tailnet URL")
    opener = urllib.request.build_opener(NoRedirect)
    delays = list(RETRY_DELAYS if delays is None else delays)
    while True:
        try:
            try:
                token = oidc_token(AUDIENCE)
            except (urllib.error.URLError, http.client.HTTPException, OSError,
                    ValueError, KeyError) as error:
                raise OSError(f"no OIDC token from GitHub: {error}") from None
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            data = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(body).encode()
            request = urllib.request.Request(f"{url}/api/workflow/{route}", data=data,
                                             headers=headers)
            with opener.open(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            reason = f"HTTP {error.code}: {error.read(2000).decode(errors='replace')!r}"
            if error.code < 500 and error.code != 429:
                raise Failure(f"the service refused the call: {reason}") from None
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as error:
            reason = str(error)
        if not delays:
            raise Failure(f"the service could not be reached: {reason}")
        print(f"The service did not take the call ({reason}); trying again")
        time.sleep(delays.pop(0))


def deliver(route, body):
    answer = call(route, body)
    if not isinstance(answer, dict) or type(answer.get("failed")) is not bool \
            or not isinstance(answer.get("summary"), str):
        raise Failure("the service's answer has no 'failed' and 'summary'")
    # The summary is text to print, not workflow commands to run.
    stop = os.urandom(16).hex()
    print(f"::stop-commands::{stop}\n{answer['summary']}\n::{stop}::")
    append("GITHUB_STEP_SUMMARY", answer["summary"])
    if answer["failed"]:
        raise Failure("the service answered that this run failed; see the summary")


def accepted_commit():
    """The commit whose storekeeper file the service last accepted, or None."""
    try:
        answer = call("declarations", delays=(5,), timeout=LOOKUP_TIMEOUT)
        if not isinstance(answer, dict) or "commit" not in answer:
            raise Failure("the service's answer has no 'commit'")
        commit = answer["commit"]
        return None if commit is None else string(commit, "commit", r"[0-9a-f]{40}")
    except Exception as error:
        warning(f"cannot ask the service which commit it last accepted: {error}")
        return None


def changes():
    """The commits that changed the storekeeper file since the accepted one, oldest first.

    The service only shows them, so this never raises: it returns what it could find.
    Their text is anyone's, and only ever goes out as JSON.
    """
    found = []
    try:
        accepted = accepted_commit()
        head = env("GITHUB_SHA")
        # Nothing is new. With no accepted commit, None, this does not match.
        if accepted == head:
            return []
        deadline = time.monotonic() + LOOKUP_SECONDS
        history = file_history(head, deadline)
        older = None
        # One page of each history is enough: a commit too old to be on the accepted
        # commit's page is too old to be on the run's.
        if accepted:
            try:
                older = {commit["sha"] for commit in file_history(accepted, deadline)}
            except Exception as error:
                warning(f"cannot read the history of the accepted commit {accepted}: {error}")
        if older is None:
            # With nothing to count from, only the run's own commit, if it changed the file.
            new = [commit for commit in history if commit["sha"] == head]
        else:
            new = [commit for commit in history if commit["sha"] not in older]
        if len(new) > MAX_COMMITS:
            warning(f"sending only the newest {MAX_COMMITS} commits that changed the file")
        # Newest first until the end, so that the time limit costs the oldest their pull requests.
        for commit in new[:MAX_COMMITS]:
            login = (commit["author"] or {}).get("login")
            lines = commit["commit"]["message"].splitlines()
            found.append({
                "sha": commit["sha"],
                "author": (login or commit["commit"]["author"]["name"])[:MAX_TEXT],
                "message": lines[0][:MAX_TEXT] if lines else "",
                "pull_request": None,
                "approvers": [],
            })
        approved = {}
        for entry in found:
            try:
                number = entry["pull_request"] = pull_request(entry["sha"], deadline)
                if number is not None:
                    if number not in approved:
                        # Stays empty if the read fails: it is not tried again.
                        approved[number] = []
                        approved[number] = approvers(number, deadline)
                    entry["approvers"] = approved[number]
            except Exception as error:
                warning(f"cannot read the pull request of {entry['sha']} or its reviews: {error}")
                # A refusal, a rate limit or the time limit would meet every other commit too.
                refused = isinstance(error, urllib.error.HTTPError) and error.code in (403, 429)
                if refused:
                    warning("the calling job may not grant pull-requests: read, "
                            "or GitHub's rate limit is reached")
                if refused or time.monotonic() >= deadline:
                    break
    except Exception as error:
        warning(f"cannot find the commits that changed {STOREKEEPER_FILE}: {error}")
    return found[::-1]


def declare():
    text = read_storekeeper_file()
    deliver("declarations", {"storekeeper_file": text, "commits": changes()})


def results(apps, states):
    """Each Android mobile app's result, as the results route takes it."""
    entries = []
    for app in apps:
        state = states.get(app["name"], {})
        success = "pushed" if app["upload_key_version"] else "built"
        entry = {"name": app["name"], "result": "failed"}
        if state.get("result") == success:
            entry["result"] = success
            if success == "pushed":
                entry["version_code"] = state["version_code"]
        entries.append(entry)
    return entries


def report():
    text = read_storekeeper_file()
    try:
        apps = parse(text)
    except Failure as error:
        # The service refuses the file too, and says so in its answer.
        print(f"{STOREKEEPER_FILE} is refused: {one_line(error)}")
        apps = []
    deliver("results", {"storekeeper_file": text, "mobile_apps": results(apps, read_states())})


COMMANDS = {"plan": plan, "start": start, "start-build": start_build, "finish": finish, "build": build,
            "push": push, "declare": declare, "report": report}


if __name__ == "__main__":
    try:
        COMMANDS[sys.argv[1]]()
    except Failure as failure:
        print(f"::error::{one_line(failure)}")
        sys.exit(1)
